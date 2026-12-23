"""Единый слой ввода на ПК: клавиатура, геймпад/джойстик и USB-радиопульт.

Принципы безопасности:
- в каждый момент активен ровно один источник ввода;
- переключение источника запрещено в состоянии ARM (сброс опасных флагов);
- для всех осей работают deadzone, экспонента и инверсия из JSON-профиля;
- для подпружиненного стика газа на геймпаде используется безопасное интегрирование
  от нуля (без внезапного прыжка в 50% газа при старте);
- запрос ARM блокируется при газе > 0.05 и требует явного подтверждения.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from typing import Any, Callable, Mapping

from .protocol import (
    CTRL_FLAG_ARM_REQ,
    CTRL_FLAG_DEADMAN,
    CTRL_FLAG_DISARM_REQ,
    CTRL_FLAG_ESTOP,
    MODE_ALT_HOLD,
    MODE_GUIDED_NOGPS,
    MODE_LAND,
    MODE_STABILIZE,
    SOURCE_GAMEPAD,
    SOURCE_KEYBOARD,
    SOURCE_RC_USB,
    ControlPacket,
)

# Порог «газ в минимуме» для разрешения ARM.
ARM_MAX_THROTTLE = 0.05
# Порог нейтрального положения стика при безопасном переключении источника.
NEUTRAL_AXIS_LIMIT = 0.08


class InputError(ValueError):
    """Ошибка профиля калибровки, устройства ввода или безопасного переключения."""


def _clamp(value: float, minimum: float, maximum: float) -> float:
    """Ограничивает вещественное число заданным отрезком."""
    if not math.isfinite(value):
        raise InputError(f"Некорректное нечисловое значение оси: {value!r}")
    if value < minimum:
        return minimum
    if value > maximum:
        return maximum
    return value


def apply_axis_tuning(
    raw: float,
    deadzone: float = 0.0,
    expo: float = 0.0,
    invert: bool = False,
) -> float:
    """Применяет инверсию, мёртвую зону и экспоненту к оси в [-1.0, +1.0]."""
    val = _clamp(float(raw), -1.0, 1.0)
    dz = _clamp(float(deadzone), 0.0, 0.45)
    ex = _clamp(float(expo), 0.0, 1.0)
    if invert:
        val = -val
    abs_val = abs(val)
    if abs_val <= dz:
        return 0.0
    # Плавный пересчёт после мёртвой зоны, чтобы не было ступеньки.
    scaled = (abs_val - dz) / (1.0 - dz)
    curved = (1.0 - ex) * scaled + ex * (scaled ** 3)
    return math.copysign(_clamp(curved, 0.0, 1.0), val)


def raw_axis_to_throttle(raw: float, invert: bool = False) -> float:
    """Переводит ось [-1.0, +1.0] в газ [0.0, 1.0]."""
    val = _clamp(float(raw), -1.0, 1.0)
    if invert:
        val = -val
    return _clamp((val + 1.0) * 0.5, 0.0, 1.0)


@dataclass
class InputProfile:
    """Калибровочный профиль устройства ввода (загружается из JSON)."""

    name: str = "unnamed"                              # Имя профиля.
    source: str = "keyboard"                           # Тип: keyboard | gamepad | rc_usb.
    description: str = ""                              # Описание на русском.
    axis_map: dict[str, int] = field(default_factory=dict)  # Отображение roll/pitch/yaw/throttle -> индекс оси.
    invert: dict[str, bool] = field(default_factory=dict)   # Инверсия по именам осей.
    buttons: dict[str, int] = field(default_factory=dict)   # Индексы кнопок (arm/disarm/estop/режимы).
    deadzone: float = 0.0                              # Мёртвая зона [0..0.45].
    expo: float = 0.0                                  # Экспонента [0..1.0].
    centered_throttle: bool = False                    # True, если стик газа подпружинен в центр.
    throttle_step: float = 0.05                        # Шаг газа для клавиатуры.
    stick_step: float = 0.6                            # Отклонение стиков для клавиатуры.
    throttle_rate_per_sec: float = 0.5                 # Скорость изменения газа для centered_throttle.
    arm_channel: int | None = None                     # Номер оси тумблера ARM на USB-пульте.
    mode_channel: int | None = None                    # Номер оси тумблера режимов на USB-пульте.

    def validate(self) -> None:
        """Проверяет корректность параметров профиля."""
        if self.source not in ("keyboard", "gamepad", "rc_usb"):
            raise InputError(f"Неизвестный тип источника в профиле: {self.source!r}")
        if not (0.0 <= self.deadzone <= 0.45):
            raise InputError(f"deadzone={self.deadzone} вне диапазона [0.0, 0.45]")
        if not (0.0 <= self.expo <= 1.0):
            raise InputError(f"expo={self.expo} вне диапазона [0.0, 1.0]")
        if not (0.005 <= self.throttle_step <= 0.25):
            raise InputError(f"throttle_step={self.throttle_step} вне диапазона [0.005, 0.25]")
        if not (0.1 <= self.stick_step <= 1.0):
            raise InputError(f"stick_step={self.stick_step} вне диапазона [0.1, 1.0]")
        if not (0.05 <= self.throttle_rate_per_sec <= 2.0):
            raise InputError(f"throttle_rate_per_sec={self.throttle_rate_per_sec} вне диапазона [0.05, 2.0]")
        if self.source in ("gamepad", "rc_usb"):
            for axis_name in ("roll", "pitch", "yaw", "throttle"):
                if axis_name not in self.axis_map:
                    raise InputError(f"В профиле {self.name!r} не задана ось {axis_name}")
                idx = self.axis_map[axis_name]
                if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                    raise InputError(f"Неверный индекс оси {axis_name}={idx!r}")

    @classmethod
    def from_json(cls, path: str | Path) -> "InputProfile":
        """Читает профиль калибровки из JSON-файла."""
        file_path = Path(path)
        if not file_path.is_file():
            raise InputError(f"Файл профиля не найден: {file_path}")
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InputError(f"Не удалось прочитать профиль {file_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise InputError(f"Профиль {file_path} должен быть JSON-объектом")
        profile = cls(
            name=str(data.get("name", file_path.stem)),
            source=str(data.get("source", "keyboard")),
            description=str(data.get("description", "")),
            axis_map=dict(data.get("axis_map", {})),
            invert={k: bool(v) for k, v in dict(data.get("invert", {})).items()},
            buttons={k: int(v) for k, v in dict(data.get("buttons", {})).items()},
            deadzone=float(data.get("deadzone", 0.0)),
            expo=float(data.get("expo", 0.0)),
            centered_throttle=bool(data.get("centered_throttle", False)),
            throttle_step=float(data.get("throttle_step", 0.05)),
            stick_step=float(data.get("stick_step", 0.6)),
            throttle_rate_per_sec=float(data.get("throttle_rate_per_sec", 0.5)),
            arm_channel=None if data.get("arm_channel") is None else int(data["arm_channel"]),
            mode_channel=None if data.get("mode_channel") is None else int(data["mode_channel"]),
        )
        profile.validate()
        return profile

    def to_json(self, path: str | Path) -> None:
        """Сохраняет профиль калибровки в JSON-файл."""
        self.validate()
        file_path = Path(path)
        payload = {
            "name": self.name,
            "source": self.source,
            "description": self.description,
            "axis_map": self.axis_map,
            "invert": self.invert,
            "buttons": self.buttons,
            "deadzone": self.deadzone,
            "expo": self.expo,
            "centered_throttle": self.centered_throttle,
            "throttle_step": self.throttle_step,
            "stick_step": self.stick_step,
            "throttle_rate_per_sec": self.throttle_rate_per_sec,
            "arm_channel": self.arm_channel,
            "mode_channel": self.mode_channel,
        }
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise InputError(f"Не удалось сохранить профиль {file_path}: {exc}") from exc


@dataclass(frozen=True)
class ControlState:
    """Унифицированное состояние команд, не зависящее от типа устройства ввода."""

    roll: float = 0.0             # Крен [-1.0, +1.0].
    pitch: float = 0.0            # Тангаж [-1.0, +1.0].
    yaw: float = 0.0              # Рыскание [-1.0, +1.0].
    throttle: float = 0.0         # Газ [0.0, 1.0].
    mode_id: int = MODE_STABILIZE # Запрошенный режим полётника.
    arm_request: bool = False     # Явный запрос ARM (после проверки безопасности).
    disarm_request: bool = False  # Запрос DISARM.
    estop: bool = False           # Аварийный сброс.
    deadman: bool = True          # Активное присутствие оператора.
    source: str = "keyboard"      # Имя источника (keyboard | gamepad | rc_usb).
    warning: str = ""             # Текстовое предупреждение для HUD (если было).

    def is_neutral(self) -> bool:
        """Возвращает True, если стики в центре, а газ не выше порога."""
        return (
            abs(self.roll) <= NEUTRAL_AXIS_LIMIT
            and abs(self.pitch) <= NEUTRAL_AXIS_LIMIT
            and abs(self.yaw) <= NEUTRAL_AXIS_LIMIT
            and self.throttle <= ARM_MAX_THROTTLE
        )

    def to_packet(self, seq: int, ts_mono_ms: int) -> ControlPacket:
        """Преобразует ControlState в компактный пакет ControlPacket."""
        src_map = {
            "keyboard": SOURCE_KEYBOARD,
            "gamepad": SOURCE_GAMEPAD,
            "rc_usb": SOURCE_RC_USB,
        }
        flags = 0
        if self.deadman:
            flags |= CTRL_FLAG_DEADMAN
        if self.arm_request:
            flags |= CTRL_FLAG_ARM_REQ
        if self.disarm_request:
            flags |= CTRL_FLAG_DISARM_REQ
        if self.estop:
            flags |= CTRL_FLAG_ESTOP
        return ControlPacket(
            seq=seq,
            ts_mono_ms=ts_mono_ms,
            roll=_clamp(self.roll, -1.0, 1.0),
            pitch=_clamp(self.pitch, -1.0, 1.0),
            yaw=_clamp(self.yaw, -1.0, 1.0),
            throttle=_clamp(self.throttle, 0.0, 1.0),
            mode_id=self.mode_id,
            source_id=src_map.get(self.source, SOURCE_KEYBOARD),
            flags=flags,
        )


class BaseInputAdapter:
    """Базовый интерфейс для адаптеров ввода."""

    source_name: str = "unknown"

    def read(self, dt: float) -> ControlState:
        """Считывает и возвращает очередное нормализованное состояние управления."""
        raise NotImplementedError

    def reset(self) -> None:
        """Сбрасывает внутреннее состояние (газ, подтверждение ARM, флаги)."""


class KeyboardAdapter(BaseInputAdapter):
    """Адаптер клавиатуры: шаговый газ, автовозврат стиков, двухшаговый ARM."""

    source_name = "keyboard"

    def __init__(self, profile: InputProfile) -> None:
        """Сохраняет профиль клавиатуры и инициализирует безопасное состояние."""
        if profile.source != "keyboard":
            raise InputError("KeyboardAdapter требует профиль с source='keyboard'")
        profile.validate()
        self.profile = profile
        # Текущий уровень шагового газа [0.0..1.0].
        self.throttle: float = 0.0
        # Запрошенный полётный режим.
        self.mode_id: int = MODE_STABILIZE
        # Взведённый флаг первого шага ARM (требует подтверждения второй клавишей).
        self.arm_armed: bool = False
        # Последний набор удерживаемых клавиш.
        self._held: set[str] = set()
        # Очередь одноразовых нажатий.
        self._events: list[str] = []

    def handle_key(self, key: str) -> None:
        """Обрабатывает одноразовое нажатие клавиши (например из curses)."""
        norm = key.lower().strip()
        if not norm:
            return
        self._events.append(norm)

    def set_held_keys(self, keys: set[str]) -> None:
        """Задаёт множество одновременно удерживаемых клавиш (для тестов и GUI)."""
        self._held = {k.lower().strip() for k in keys if k}

    def reset(self) -> None:
        """Сбрасывает газ, ARM-взвод и очередь клавиш."""
        self.throttle = 0.0
        self.arm_armed = False
        self._held.clear()
        self._events.clear()

    def read(self, dt: float) -> ControlState:
        """Формирует ControlState на основе событий и удерживаемых клавиш."""
        del dt  # Клавиатура использует дискретный шаг газа и автовозврат стиков.
        roll = 0.0
        pitch = 0.0
        yaw = 0.0
        arm_req = False
        disarm_req = False
        estop = False
        warning = ""
        step = self.profile.stick_step

        # Обрабатываем одноразовые нажатия (дискретные команды и шаги газа).
        events = self._events
        self._events = []
        for key in events:
            if key in ("space", " "):
                estop = True
                self.throttle = 0.0
                self.arm_armed = False
                disarm_req = True
                warning = "ESTOP: газ=0, запрос DISARM"
            elif key in ("w", "up"):
                self.throttle = _clamp(self.throttle + self.profile.throttle_step, 0.0, 1.0)
            elif key in ("s", "down"):
                self.throttle = _clamp(self.throttle - self.profile.throttle_step, 0.0, 1.0)
            elif key in ("a",):
                yaw = -step
            elif key in ("d",):
                yaw = step
            elif key in ("left",):
                roll = -step
            elif key in ("right",):
                roll = step
            elif key in ("i",):
                pitch = step
            elif key in ("k",):
                pitch = -step
            elif key in ("1",):
                self.mode_id = MODE_STABILIZE
            elif key in ("2",):
                self.mode_id = MODE_ALT_HOLD
            elif key in ("3",):
                self.mode_id = MODE_GUIDED_NOGPS
            elif key in ("4",):
                self.mode_id = MODE_LAND
            elif key in ("f",):
                # Первый шаг безопасности перед ARM.
                if self.throttle > ARM_MAX_THROTTLE:
                    self.arm_armed = False
                    warning = "ARM заблокирован: опусти газ ниже 5%"
                else:
                    self.arm_armed = True
                    warning = "ARM взведён: нажми G для подтверждения"
            elif key in ("g",):
                if not self.arm_armed:
                    warning = "Сначала нажми F (двухшаговый ARM)"
                elif self.throttle > ARM_MAX_THROTTLE:
                    self.arm_armed = False
                    warning = "ARM заблокирован: газ > 5%"
                else:
                    arm_req = True
                    self.arm_armed = False
            elif key in ("x",):
                disarm_req = True
                self.arm_armed = False
            elif key in ("c",):
                # Быстрое обнуление газа на столе.
                self.throttle = 0.0

        # Удерживаемые клавиши (для плавного руления в GUI/тестах).
        if "left" in self._held:
            roll = -step
        elif "right" in self._held:
            roll = step
        if "i" in self._held:
            pitch = step
        elif "k" in self._held:
            pitch = -step
        if "a" in self._held:
            yaw = -step
        elif "d" in self._held:
            yaw = step
        if "space" in self._held or " " in self._held:
            estop = True
            self.throttle = 0.0
            self.arm_armed = False
            disarm_req = True

        return ControlState(
            roll=roll,
            pitch=pitch,
            yaw=yaw,
            throttle=self.throttle,
            mode_id=self.mode_id,
            arm_request=arm_req,
            disarm_request=disarm_req,
            estop=estop,
            deadman=True,
            source=self.source_name,
            warning=warning,
        )


def make_pygame_backend(device_index: int = 0) -> Callable[[], tuple[list[float], list[bool]]]:
    """Создаёт функцию опроса осей и кнопок HID-устройства через pygame."""
    try:
        import pygame  # type: ignore[import-not-found]
    except ImportError as exc:
        raise InputError("Модуль pygame не установлен — выберите клавиатуру или установите pygame") from exc

    if not pygame.get_init():
        pygame.init()
    if not pygame.joystick.get_init():
        pygame.joystick.init()
    count = pygame.joystick.get_count()
    if count <= device_index:
        raise InputError(f"Устройство HID #{device_index} не найдено (доступно: {count})")
    joy = pygame.joystick.Joystick(device_index)
    joy.init()

    def _poll() -> tuple[list[float], list[bool]]:
        """Читает свежие оси и кнопки контроллера."""
        pygame.event.pump()
        axes = [float(joy.get_axis(i)) for i in range(joy.get_numaxes())]
        buttons = [bool(joy.get_button(i)) for i in range(joy.get_numbuttons())]
        return axes, buttons

    return _poll


class _BaseHidAdapter(BaseInputAdapter):
    """Общая логика для геймпада и USB-радиопульта."""

    def __init__(
        self,
        profile: InputProfile,
        poll_fn: Callable[[], tuple[list[float], list[bool]]],
    ) -> None:
        """Сохраняет профиль и функцию чтения сырых осей/кнопок."""
        profile.validate()
        self.profile = profile
        self._poll_fn = poll_fn
        # Текущее интегрированное значение газа (для centered_throttle).
        self._throttle: float = 0.0
        # Текущий режим полётника.
        self._mode_id: int = MODE_STABILIZE

    def _axis(self, axes: list[float], name: str) -> float:
        """Читает, валидирует и настраивает именованную ось."""
        idx = self.profile.axis_map[name]
        if idx >= len(axes):
            raise InputError(f"Ось {name} (индекс {idx}) отсутствует на устройстве (всего {len(axes)})")
        inv = self.profile.invert.get(name, False)
        return apply_axis_tuning(axes[idx], self.profile.deadzone, self.profile.expo, inv)

    def _button(self, buttons: list[bool], name: str) -> bool:
        """Читает кнопку по имени из профиля; возвращает False, если не задана."""
        idx = self.profile.buttons.get(name)
        if idx is None or idx < 0 or idx >= len(buttons):
            return False
        return bool(buttons[idx])

    def reset(self) -> None:
        """Сбрасывает накопленный газ."""
        self._throttle = 0.0


class JoystickAdapter(_BaseHidAdapter):
    """Адаптер геймпада/джойстика (поддержка подпружиненного центра газа)."""

    source_name = "gamepad"

    def __init__(
        self,
        profile: InputProfile,
        poll_fn: Callable[[], tuple[list[float], list[bool]]],
    ) -> None:
        if profile.source != "gamepad":
            raise InputError("JoystickAdapter требует профиль с source='gamepad'")
        super().__init__(profile, poll_fn)

    def read(self, dt: float) -> ControlState:
        """Читает геймпад и формирует безопасное ControlState."""
        step_dt = _clamp(float(dt), 0.0, 0.25)
        axes, buttons = self._poll_fn()
        roll = self._axis(axes, "roll")
        pitch = self._axis(axes, "pitch")
        yaw = self._axis(axes, "yaw")
        warning = ""

        # Газ: либо безопасное интегрирование от центра (для подпружиненного стика),
        # либо прямое отображение [-1..+1] -> [0..1].
        if self.profile.centered_throttle:
            thr_cmd = self._axis(axes, "throttle")
            self._throttle = _clamp(self._throttle + thr_cmd * self.profile.throttle_rate_per_sec * step_dt, 0.0, 1.0)
            throttle = self._throttle
        else:
            thr_idx = self.profile.axis_map["throttle"]
            if thr_idx >= len(axes):
                raise InputError(f"Ось throttle (индекс {thr_idx}) отсутствует")
            throttle = raw_axis_to_throttle(axes[thr_idx], self.profile.invert.get("throttle", False))
            self._throttle = throttle

        if self._button(buttons, "mode_stabilize"):
            self._mode_id = MODE_STABILIZE
        elif self._button(buttons, "mode_alt_hold"):
            self._mode_id = MODE_ALT_HOLD
        elif self._button(buttons, "mode_guided"):
            self._mode_id = MODE_GUIDED_NOGPS
        elif self._button(buttons, "mode_land"):
            self._mode_id = MODE_LAND

        estop = self._button(buttons, "estop")
        disarm_req = self._button(buttons, "disarm") or estop
        arm_raw = self._button(buttons, "arm") and not disarm_req
        arm_req = False
        if estop:
            self._throttle = 0.0
            throttle = 0.0
            warning = "ESTOP: сброс газа и запрос DISARM"
        elif arm_raw:
            if throttle > ARM_MAX_THROTTLE:
                warning = "ARM заблокирован: газ > 5%"
            else:
                arm_req = True

        return ControlState(
            roll=roll,
            pitch=pitch,
            yaw=yaw,
            throttle=throttle,
            mode_id=self._mode_id,
            arm_request=arm_req,
            disarm_request=disarm_req,
            estop=estop,
            deadman=True,
            source=self.source_name,
            warning=warning,
        )


class RcUsbAdapter(_BaseHidAdapter):
    """Адаптер USB-радиопульта (EdgeTX/OpenTX/RadioMaster/ELRS)."""

    source_name = "rc_usb"

    def __init__(
        self,
        profile: InputProfile,
        poll_fn: Callable[[], tuple[list[float], list[bool]]],
    ) -> None:
        if profile.source != "rc_usb":
            raise InputError("RcUsbAdapter требует профиль с source='rc_usb'")
        super().__init__(profile, poll_fn)

    def read(self, dt: float) -> ControlState:
        """Читает оси AETR/TAER и аппаратные тумблеры USB-пульта."""
        del dt
        axes, buttons = self._poll_fn()
        roll = self._axis(axes, "roll")
        pitch = self._axis(axes, "pitch")
        yaw = self._axis(axes, "yaw")
        thr_idx = self.profile.axis_map["throttle"]
        if thr_idx >= len(axes):
            raise InputError(f"Ось throttle (индекс {thr_idx}) отсутствует на USB-пульте")
        throttle = raw_axis_to_throttle(axes[thr_idx], self.profile.invert.get("throttle", False))
        warning = ""

        # Тумблер режимов (3-позиционный канал).
        if self.profile.mode_channel is not None and self.profile.mode_channel < len(axes):
            mval = _clamp(axes[self.profile.mode_channel], -1.0, 1.0)
            if mval < -0.33:
                self._mode_id = MODE_STABILIZE
            elif mval < 0.33:
                self._mode_id = MODE_ALT_HOLD
            else:
                self._mode_id = MODE_GUIDED_NOGPS

        estop = self._button(buttons, "estop")
        arm_req = False
        disarm_req = estop
        if estop:
            warning = "ESTOP на USB-пульте"
        elif self.profile.arm_channel is not None and self.profile.arm_channel < len(axes):
            aval = _clamp(axes[self.profile.arm_channel], -1.0, 1.0)
            if aval > 0.5:
                if throttle > ARM_MAX_THROTTLE:
                    warning = "ARM заблокирован: опусти стик газа вниз"
                else:
                    arm_req = True
            else:
                disarm_req = True

        return ControlState(
            roll=roll,
            pitch=pitch,
            yaw=yaw,
            throttle=throttle,
            mode_id=self._mode_id,
            arm_request=arm_req,
            disarm_request=disarm_req,
            estop=estop,
            deadman=True,
            source=self.source_name,
            warning=warning,
        )


class InputManager:
    """Менеджер безопасного переключения между адаптерами ввода."""

    def __init__(self, adapters: Mapping[str, BaseInputAdapter], initial_source: str) -> None:
        """Регистрирует доступные адаптеры и выбирает стартовый источник."""
        if not adapters:
            raise InputError("Список адаптеров ввода пуст")
        if initial_source not in adapters:
            raise InputError(f"Стартовый источник {initial_source!r} не зарегистрирован")
        self._adapters: dict[str, BaseInputAdapter] = dict(adapters)
        self._active: str = initial_source
        self._last_state: ControlState = ControlState(source=initial_source)

    @property
    def active_source(self) -> str:
        """Возвращает имя текущего активного источника."""
        return self._active

    @property
    def available_sources(self) -> list[str]:
        """Возвращает список зарегистрированных источников."""
        return sorted(self._adapters.keys())

    def switch_source(self, new_source: str, armed: bool = False, allow_in_flight: bool = False) -> None:
        """Безопасно переключает активный источник с проверкой ARM и нейтрали."""
        if new_source not in self._adapters:
            raise InputError(f"Источник {new_source!r} не найден (доступны: {self.available_sources})")
        if new_source == self._active:
            return
        if armed and not allow_in_flight:
            raise InputError("Переключение источника запрещено в состоянии ARM")
        if armed and not self._last_state.is_neutral():
            raise InputError("Для переключения в полёте сначала верни стики в нейтраль и газ в минимум")
        self._adapters[self._active].reset()
        self._adapters[new_source].reset()
        self._active = new_source
        self._last_state = ControlState(source=new_source, warning=f"Активный ввод: {new_source}")

    def read(self, dt: float) -> ControlState:
        """Читает команду строго с одного активного источника."""
        state = self._adapters[self._active].read(dt)
        self._last_state = state
        return state


def load_default_profile(source: str, profiles_dir: Path | None = None) -> InputProfile:
    """Загружает штатный профиль для указанного типа ввода."""
    base = profiles_dir or (Path(__file__).resolve().parent / "profiles")
    mapping = {
        "keyboard": base / "default_keyboard.json",
        "gamepad": base / "default_gamepad.json",
        "rc_usb": base / "default_rc_usb.json",
    }
    if source not in mapping:
        raise InputError(f"Неизвестный источник ввода: {source!r}")
    return InputProfile.from_json(mapping[source])
