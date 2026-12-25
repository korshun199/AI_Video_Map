"""Асинхронно-потокобезопасный UDP-мост `14600` между веб-пультом `vd` и `drone_agent.py`.

Особенности:
- НЕ подключается автоматически при старте сервиса — соединение открывается только по команде
  оператора (чтобы не конфликтовать с десктопным `./start_pilot.sh`);
- переиспользует бинарный протокол `remote/protocol.py` (либо `vd/protocol.py` при автономном деплое);
- шлёт пакеты управления с заданной частотой (по умолчанию 25 Гц), замеряет RTT и потери;
- обеспечивает двухшаговый ARM (`throttle <= 5%`), немедленный DISARM / E-STOP и автоцентрирование
  стиков при пропадании активности браузера;
- поддерживает сервисные команды окна `ТЕСТ`, видеопрофилей `video_tx` и светофора `ESP32`.
"""

from __future__ import annotations

import math
from pathlib import Path
import select
import socket
import sys
import threading
import time
from typing import Any, Callable

# Корень проекта (для доступа к remote.protocol при запуске из репозитория).
_VD_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _VD_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from remote import protocol as proto  # type: ignore[no-redef]
except ImportError:  # Автономный деплой внутри /home/work/html/vd/ без каталога remote/.
    import protocol as proto  # type: ignore[no-redef]

from vd.db import VdDatabase

# Ограничения протокола и безопасности (повторяем константы для явных проверок).
ARM_MAX_THROTTLE = 0.05
ARM_CONFIRM_WINDOW_S = 3.0
CMD_PULSE_DURATION_S = 0.30
UDP_MAX_BYTES = 2048

MODE_NAME_TO_ID: dict[str, int] = {name: code for code, name in proto.MODE_NAMES.items()}
VIDEO_CYCLE_ORDER = ("off", "ppp", "lte", "hd")
ESP_LED_CYCLE_ORDER = ("green", "yellow", "blue", "red", "test", "off")


def _monotonic_ms() -> int:
    """Возвращает монотонное время в миллисекундах (uint32)."""
    return int(time.monotonic() * 1000.0) & 0xFFFFFFFF


def _clamp(val: float, low: float, high: float) -> float:
    """Ограничивает конечное число в отрезке [low, high]."""
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError("Ожидалось конечное число")
    return max(low, min(high, fval))


class DroneBridge:
    """Потокобезопасный UDP-клиент веб-пульта к бортовому агенту (порт 14600)."""

    def __init__(
        self,
        db: VdDatabase,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        video_stats_fn: Callable[[], dict[str, Any]] | None = None,
        client_idle_timeout_s: float = 1.5,
    ) -> None:
        """Инициализирует состояние моста в отключённом режиме (без автоподключения)."""
        self.db = db
        self._on_update = on_update
        self._video_stats_fn = video_stats_fn
        self._client_idle_timeout_s = max(0.3, float(client_idle_timeout_s))
        self._lock = threading.RLock()

        # Параметры текущей/будущей UDP-сессии.
        self._connected = False
        self._target_host = "10.77.0.2"
        self._target_port = 14600
        self._local_port = 0
        self._rate_hz = 25.0
        self._stale_ms = 1000
        self._auto_start_profile = "ppp"

        self._sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

        # Счётчики протокола и метрики качества канала.
        self._ctrl_seq = 0
        self._ping_seq = 0
        self._svc_seq = 0
        self._tlm_tracker = proto.SequenceTracker()
        self._sent_ctrl = 0
        self._sent_ping = 0
        self._rx_tlm = 0
        self._rx_bad = 0
        self._rtt_ms: float | None = None
        self._last_tlm: proto.TelemetryPacket | None = None
        self._last_tlm_time = 0.0
        self._last_ping_time = 0.0

        # Команды управления (нейтраль по умолчанию).
        self._roll = 0.0
        self._pitch = 0.0
        self._yaw = 0.0
        self._throttle = 0.0
        self._mode_id = proto.MODE_STABILIZE
        self._source_id = proto.SOURCE_KEYBOARD
        self._last_client_ts = 0.0
        self._axes_timed_out = False

        # Безопасные окна и импульсы ARM / DISARM / ESTOP.
        self._arm_confirm_until = 0.0
        self._arm_pulse_until = 0.0
        self._disarm_pulse_until = 0.0
        self._estop_pulse_until = 0.0

        # Состояние бортовых служб и последних ответов окна ТЕСТ.
        self._video_profile = "off"
        self._video_running = False
        self._video_status_queried = False
        self._video_auto_start_pending = False
        self._esp_led_state = "off"
        self._last_diag: dict[str, Any] | None = None
        self._last_motor: dict[str, Any] | None = None

    def _log(self, level: str, message: str) -> None:
        """Записывает событие моста в SQLite-журнал."""
        self.db.add_event(level, "bridge", message)

    def _notify(self) -> None:
        """Уведомляет подписчиков (например WebSocket) об изменении состояния."""
        if self._on_update is not None:
            try:
                self._on_update(self.get_snapshot())
            except Exception:
                pass

    def _reset_session_state(self) -> None:
        """Сбрасывает стики, флаги и метрики в безопасную нейтраль."""
        self._ctrl_seq = 0
        self._ping_seq = 0
        self._svc_seq = 0
        self._tlm_tracker = proto.SequenceTracker()
        self._sent_ctrl = 0
        self._sent_ping = 0
        self._rx_tlm = 0
        self._rx_bad = 0
        self._rtt_ms = None
        self._last_tlm = None
        self._last_tlm_time = 0.0
        self._last_ping_time = 0.0
        self._roll = 0.0
        self._pitch = 0.0
        self._yaw = 0.0
        self._throttle = 0.0
        self._mode_id = proto.MODE_STABILIZE
        self._source_id = proto.SOURCE_KEYBOARD
        self._last_client_ts = time.monotonic()
        self._axes_timed_out = False
        self._arm_confirm_until = 0.0
        self._arm_pulse_until = 0.0
        self._disarm_pulse_until = 0.0
        self._estop_pulse_until = 0.0
        self._video_profile = "off"
        self._video_running = False
        self._video_status_queried = False
        self._video_auto_start_pending = False
        self._esp_led_state = "off"

    def connect(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """Открывает UDP-сессию с бортом по текущим настройкам из SQLite."""
        cfg = self.db.get_settings()
        if overrides:
            cfg.update(overrides)

        host = str(cfg.get("target_host", "10.77.0.2")).strip()
        port = int(cfg.get("target_port", 14600))
        lport = int(cfg.get("local_port", 0))
        rate_hz = float(cfg.get("rate_hz", 25.0))
        stale_ms = int(cfg.get("stale_ms", 1000))
        auto_prof = str(cfg.get("auto_start_profile", "ppp")).strip().lower()

        if not host or any(ch.isspace() for ch in host):
            raise ValueError("Некорректный адрес борта target_host")
        if not (1 <= port <= 65535):
            raise ValueError(f"Некорректный порт target_port={port}")
        if not (0 <= lport <= 65535):
            raise ValueError(f"Некорректный локальный порт local_port={lport}")
        if not (5.0 <= rate_hz <= 50.0):
            raise ValueError(f"Частота rate_hz={rate_hz} вне [5..50]")

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("0.0.0.0", lport))
            sock.setblocking(False)
            bound_port = int(sock.getsockname()[1])
        except Exception:
            sock.close()
            raise

        with self._lock:
            if self._connected:
                sock.close()
                return self.get_snapshot()
            self._reset_session_state()
            self._target_host = host
            self._target_port = port
            self._local_port = bound_port
            self._rate_hz = rate_hz
            self._stale_ms = max(200, min(5000, stale_ms))
            self._auto_start_profile = auto_prof if auto_prof in VIDEO_CYCLE_ORDER else "off"
            self._sock = sock
            self._stop_event.clear()
            self._connected = True
            self._worker = threading.Thread(target=self._run_loop, name="vd-drone-bridge", daemon=True)
            self._worker.start()

        self._log("OK", f"Открыта UDP-сессия → {host}:{port} (лок. порт {bound_port}, {rate_hz:.1f} Гц).")
        snap = self.get_snapshot()
        self._notify()
        return snap

    def disconnect(self, reason: str = "Канал отключён оператором.") -> dict[str, Any]:
        """Останавливает UDP-сессию и сбрасывает стики в нейтраль."""
        worker: threading.Thread | None
        sock: socket.socket | None
        was_connected: bool

        with self._lock:
            was_connected = self._connected
            self._connected = False
            self._stop_event.set()
            worker = self._worker
            self._worker = None
            sock = self._sock
            self._sock = None
            self._reset_session_state()

        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.5)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

        if was_connected:
            self._log("INFO", reason)
        snap = self.get_snapshot()
        self._notify()
        return snap

    def close(self) -> None:
        """Закрывает мост при остановке сервера."""
        self.disconnect("Веб-сервер остановлен.")

    def _is_online_locked(self, now: float | None = None) -> bool:
        """Возвращает True, если свежая телеметрия поступала не старее stale_ms."""
        if not self._connected or self._last_tlm is None:
            return False
        cur = time.monotonic() if now is None else now
        return (cur - self._last_tlm_time) * 1000.0 <= float(self._stale_ms)

    def _is_armed_locked(self) -> bool:
        """Возвращает True, если полётник в последней телеметрии вооружён."""
        return bool(self._last_tlm is not None and (self._last_tlm.flags & proto.TLM_FLAG_ARMED))

    def _is_fc_ok_locked(self) -> bool:
        """Возвращает True, если БК видит полётник TBF81."""
        return bool(self._last_tlm is not None and (self._last_tlm.flags & proto.TLM_FLAG_FC_OK))

    def set_axes(
        self,
        roll: float,
        pitch: float,
        yaw: float,
        throttle: float,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Обновляет целевые значения стиков (с проверкой диапазонов и обновлением heartbeat)."""
        r = _clamp(roll, -1.0, 1.0)
        p = _clamp(pitch, -1.0, 1.0)
        y = _clamp(yaw, -1.0, 1.0)
        t = _clamp(throttle, 0.0, 1.0)
        with self._lock:
            self._roll = r
            self._pitch = p
            self._yaw = y
            self._throttle = t
            if source in proto.SOURCE_IDS:
                self._source_id = proto.SOURCE_IDS[source]
            self._last_client_ts = time.monotonic()
            self._axes_timed_out = False
            return self.get_snapshot()

    def client_heartbeat(self) -> None:
        """Продлевает таймаут присутствия веб-оператора без изменения стиков."""
        with self._lock:
            self._last_client_ts = time.monotonic()

    def reset_trim(self) -> dict[str, Any]:
        """Сбрасывает оси и газ в безопасную нейтраль."""
        with self._lock:
            self._roll = 0.0
            self._pitch = 0.0
            self._yaw = 0.0
            self._throttle = 0.0
            self._arm_confirm_until = 0.0
            self._last_client_ts = time.monotonic()
        self._log("OK", "Ввод сброшен в безопасную нейтраль.")
        snap = self.get_snapshot()
        self._notify()
        return snap

    def set_mode(self, mode: str | int) -> dict[str, Any]:
        """Задаёт целевой полётный режим (STABILIZE / ALT_HOLD / GUIDED_NOGPS / LAND)."""
        if isinstance(mode, int) and not isinstance(mode, bool):
            mid = mode
        else:
            key = str(mode).strip().upper()
            if key not in MODE_NAME_TO_ID:
                raise ValueError(f"Неизвестный режим полёта: {mode!r}")
            mid = MODE_NAME_TO_ID[key]
        if mid not in proto.MODE_NAMES:
            raise ValueError(f"Неподдерживаемый ID режима: {mid}")
        with self._lock:
            self._mode_id = mid
            self._last_client_ts = time.monotonic()
        self._log("INFO", f"Запрошен режим: {proto.MODE_NAMES[mid]} ({mid}).")
        snap = self.get_snapshot()
        self._notify()
        return snap

    def arm_step(self) -> dict[str, Any]:
        """Двухшаговый запрос ARM (окно 3 с при газе <= 5%) или немедленный DISARM."""
        now = time.monotonic()
        with self._lock:
            if not self._connected:
                raise RuntimeError("Сначала подключитесь к борту")
            self._last_client_ts = now
            if self._is_armed_locked():
                self._arm_confirm_until = 0.0
                self._arm_pulse_until = 0.0
                self._disarm_pulse_until = now + CMD_PULSE_DURATION_S
                self._log("WARN", "Отправлен запрос DISARM.")
            elif self._throttle > ARM_MAX_THROTTLE:
                self._arm_confirm_until = 0.0
                self._log("WARN", "ARM заблокирован: опусти газ до 5% или ниже.")
            elif now < self._arm_confirm_until:
                self._arm_confirm_until = 0.0
                self._arm_pulse_until = now + CMD_PULSE_DURATION_S
                self._log("WARN", "Подтверждён запрос ARM (второй шаг выполнен).")
            else:
                self._arm_confirm_until = now + ARM_CONFIRM_WINDOW_S
                self._log("WARN", "ARM взведён: подтвердите повторным нажатием (G) в течение 3 с.")
        snap = self.get_snapshot()
        self._notify()
        return snap

    def disarm(self) -> dict[str, Any]:
        """Немедленно отправляет запрос DISARM."""
        now = time.monotonic()
        with self._lock:
            if not self._connected:
                raise RuntimeError("Сначала подключитесь к борту")
            self._arm_confirm_until = 0.0
            self._arm_pulse_until = 0.0
            self._disarm_pulse_until = now + CMD_PULSE_DURATION_S
            self._last_client_ts = now
        self._log("WARN", "Отправлен запрос DISARM.")
        snap = self.get_snapshot()
        self._notify()
        return snap

    def estop(self) -> dict[str, Any]:
        """Аварийный стоп: мгновенное обнуление тяги/осей + DISARM + флаг ESTOP."""
        now = time.monotonic()
        with self._lock:
            self._roll = 0.0
            self._pitch = 0.0
            self._yaw = 0.0
            self._throttle = 0.0
            self._arm_confirm_until = 0.0
            self._arm_pulse_until = 0.0
            self._estop_pulse_until = now + max(0.5, CMD_PULSE_DURATION_S)
            self._disarm_pulse_until = now + max(0.5, CMD_PULSE_DURATION_S)
            self._last_client_ts = now
        self._log("ERR", "АВАРИЙНЫЙ СТОП (E-STOP) активирован оператором!")
        snap = self.get_snapshot()
        self._notify()
        return snap

    def _send_service_request(self, cmd: int, arg1: int = 0, arg2: int = 0, arg3: int = 0) -> int:
        """Собирает и отправляет ServiceReqPacket по активному UDP-сокету."""
        with self._lock:
            if not self._connected or self._sock is None:
                raise RuntimeError("Нет активного UDP-подключения к борту")
            self._svc_seq = (self._svc_seq + 1) & proto.MAX_UINT32
            seq = self._svc_seq
            pkt = proto.ServiceReqPacket(
                seq=seq,
                ts_mono_ms=_monotonic_ms(),
                cmd=cmd,
                arg1=arg1,
                arg2=arg2,
                arg3=arg3,
            )
            self._sock.sendto(pkt.to_bytes(), (self._target_host, self._target_port))
            return seq

    def request_diag_sensors(self) -> int:
        """Запрашивает диагностику датчиков полётника и камеры БК (без вращения моторов)."""
        seq = self._send_service_request(proto.SVC_CMD_DIAG_SENSORS)
        self._log("INFO", "ТЕСТ: отправлен запрос диагностики датчиков (без моторов).")
        return seq

    def request_motor_test(
        self,
        motor: int,
        pct: int,
        duration_s: float,
        *,
        props_removed: bool = False,
    ) -> int:
        """Запрашивает безопасный ограниченный тест одного мотора (<=15%, <=3.0 с)."""
        if not props_removed:
            raise ValueError("Запуск мотора заблокирован: подтвердите, что пропеллеры сняты!")
        with self._lock:
            if not self._is_online_locked():
                raise RuntimeError("Нет живой телеметрии от БК для теста мотора")
            if not self._is_fc_ok_locked():
                raise RuntimeError("Полётник TBF81 не на связи — тест мотора запрещён")
            if self._is_armed_locked():
                raise RuntimeError("Тест моторов разрешён только в состоянии DISARM")
        dsec = int(round(float(duration_s) * 10.0))
        seq = self._send_service_request(proto.SVC_CMD_MOTOR_TEST, arg1=int(motor), arg2=int(pct), arg3=dsec)
        self._log("WARN", f"ТЕСТ: запуск M{motor} ({pct}%, {duration_s:.1f} с, пропеллеры сняты)...")
        return seq

    def request_motor_stop(self) -> int:
        """Отправляет команду экстренной остановки моторного теста."""
        seq = self._send_service_request(proto.SVC_CMD_MOTOR_STOP)
        self._log("WARN", "ТЕСТ: отправлена команда СТОП моторов.")
        return seq

    def request_video_ctrl(self, profile: str = "cycle", test_pattern: bool = False) -> str:
        """Запускает, переключает или останавливает видеопоток на OPi5."""
        req = str(profile).strip().lower()
        with self._lock:
            if req in ("", "cycle"):
                cur = self._video_profile if self._video_running and self._video_profile in VIDEO_CYCLE_ORDER else "off"
                target = VIDEO_CYCLE_ORDER[(VIDEO_CYCLE_ORDER.index(cur) + 1) % len(VIDEO_CYCLE_ORDER)]
            else:
                target = req
        if target == "status":
            code = proto.SVC_VIDEO_STATUS
        elif target in proto.SVC_VIDEO_NAME_TO_CODE:
            code = proto.SVC_VIDEO_NAME_TO_CODE[target]
        else:
            raise ValueError(f"Неизвестный профиль видео: {profile!r}")

        self._send_service_request(proto.SVC_CMD_VIDEO_CTRL, arg1=code, arg2=1 if test_pattern else 0)
        if target != "status":
            with self._lock:
                self._video_profile = target
                self._video_auto_start_pending = False
            self._log("INFO", f"Видео БК: отправлен запрос «{target}»...")
            self._notify()
        return target

    def request_esp_led(
        self,
        mode: str = "cycle",
        duration_s: int = proto.SVC_LED_DEFAULT_SEC,
        freq_hz: int = proto.SVC_LED_DEFAULT_HZ,
    ) -> str:
        """Переключает или задаёт режим светофора ESP32 на борту."""
        req = str(mode).strip().lower()
        with self._lock:
            if req in ("", "cycle"):
                cur = self._esp_led_state if self._esp_led_state in ESP_LED_CYCLE_ORDER else "off"
                target = ESP_LED_CYCLE_ORDER[(ESP_LED_CYCLE_ORDER.index(cur) + 1) % len(ESP_LED_CYCLE_ORDER)]
            else:
                target = req
        if target not in proto.SVC_LED_NAME_TO_CODE:
            raise ValueError(f"Неизвестный режим светофора ESP32: {mode!r}")
        code = proto.SVC_LED_NAME_TO_CODE[target]
        self._send_service_request(proto.SVC_CMD_ESP_LED, arg1=code, arg2=int(duration_s), arg3=int(freq_hz))
        with self._lock:
            self._esp_led_state = target
        self._log("INFO", f"Светофор ESP32: отправлена команда «{target}»...")
        self._notify()
        return target

    def _step_tx(self, now: float) -> None:
        """Формирует и отправляет ControlPacket и периодический PingPacket."""
        with self._lock:
            if not self._connected or self._sock is None:
                return
            sock = self._sock
            target = (self._target_host, self._target_port)

            # Если веб-клиент давно не выходил на связь, центрируем roll/pitch/yaw.
            if (now - self._last_client_ts) > self._client_idle_timeout_s:
                if abs(self._roll) > 1e-6 or abs(self._pitch) > 1e-6 or abs(self._yaw) > 1e-6:
                    self._roll = 0.0
                    self._pitch = 0.0
                    self._yaw = 0.0
                    if not self._axes_timed_out:
                        self._axes_timed_out = True
                        self._log("WARN", "Таймаут веб-клиента: стики R/P/Y сброшены в нейтраль.")

            # Если полётник уже подтвердил ARM, досрочно гасим импульс ARM_REQ.
            if self._is_armed_locked():
                self._arm_pulse_until = 0.0

            flags = proto.CTRL_FLAG_DEADMAN
            if now < self._arm_pulse_until:
                flags |= proto.CTRL_FLAG_ARM_REQ
            if now < self._disarm_pulse_until:
                flags |= proto.CTRL_FLAG_DISARM_REQ
            if now < self._estop_pulse_until:
                flags |= proto.CTRL_FLAG_ESTOP

            self._ctrl_seq = (self._ctrl_seq + 1) & proto.MAX_UINT32
            ctrl_pkt = proto.ControlPacket(
                seq=self._ctrl_seq,
                ts_mono_ms=_monotonic_ms(),
                roll=self._roll,
                pitch=self._pitch,
                yaw=self._yaw,
                throttle=self._throttle,
                mode_id=self._mode_id,
                source_id=self._source_id,
                flags=flags,
            )

        try:
            sock.sendto(ctrl_pkt.to_bytes(), target)
            with self._lock:
                self._sent_ctrl += 1
        except OSError as exc:
            self._log("WARN", f"Ошибка UDP отправки: {exc}")

        if now - self._last_ping_time >= 1.0:
            with self._lock:
                self._last_ping_time = now
                self._ping_seq = (self._ping_seq + 1) & proto.MAX_UINT32
                pseq = self._ping_seq
            ping_pkt = proto.PingPacket(seq=pseq, ts_mono_ms=_monotonic_ms(), is_pong=False)
            try:
                sock.sendto(ping_pkt.to_bytes(), target)
                with self._lock:
                    self._sent_ping += 1
            except OSError:
                pass

    def _poll_rx(self) -> bool:
        """Читает все доступные UDP-пакеты; возвращает True, если состояние обновилось."""
        with self._lock:
            sock = self._sock
            if not self._connected or sock is None:
                return False

        changed = False
        while True:
            try:
                data, _addr = sock.recvfrom(UDP_MAX_BYTES)
            except BlockingIOError:
                break
            except OSError:
                break
            try:
                pkt = proto.decode_packet(data)
            except proto.ProtocolError:
                with self._lock:
                    self._rx_bad += 1
                continue

            now = time.monotonic()
            now_ms = _monotonic_ms()
            if isinstance(pkt, proto.TelemetryPacket):
                need_video_query = False
                resync_happened = False
                with self._lock:
                    accepted, resync_happened = self._tlm_tracker.update_resync(pkt.seq, allow_restart=True)
                    if accepted:
                        self._rx_tlm += 1
                        self._last_tlm = pkt
                        self._last_tlm_time = now
                        if pkt.mode_id in proto.MODE_NAMES:
                            self._mode_id = pkt.mode_id
                        if pkt.echo_ts_ms > 0:
                            rtt = (now_ms - pkt.echo_ts_ms) & proto.MAX_UINT32
                            if rtt < 10000:
                                self._rtt_ms = float(rtt)
                        if not self._video_status_queried:
                            self._video_status_queried = True
                            self._video_auto_start_pending = True
                            need_video_query = True
                        changed = True
                if resync_happened:
                    self._log("INFO", "Переподключение: телеметрия борта синхронизирована.")
                if need_video_query:
                    try:
                        self.request_video_ctrl("status")
                    except Exception:
                        with self._lock:
                            self._video_auto_start_pending = False
            elif isinstance(pkt, proto.PingPacket) and pkt.is_pong:
                rtt = (now_ms - pkt.ts_mono_ms) & proto.MAX_UINT32
                if rtt < 10000:
                    with self._lock:
                        self._rtt_ms = float(rtt)
                    changed = True
            elif isinstance(pkt, proto.ServiceRespPacket):
                self._handle_service_response(pkt)
                changed = True

        return changed

    def _handle_service_response(self, resp: proto.ServiceRespPacket) -> None:
        """Разбирает ответ окна ТЕСТ / видео / ESP32 и обновляет журнал."""
        lvl = "OK" if resp.status == proto.SVC_STATUS_OK else ("ERR" if resp.status == proto.SVC_STATUS_ERR else "WARN")
        ts_now = time.time()

        if resp.cmd == proto.SVC_CMD_DIAG_SENSORS:
            sens = resp.data.get("sens", {})
            with self._lock:
                self._last_diag = {"ts": ts_now, "status": resp.status, "data": dict(resp.data)}
            self._log(
                lvl,
                f"ТЕСТ датчики: gyro={sens.get('gyro')} acc={sens.get('acc')} baro={sens.get('baro')} prearm={sens.get('prearm')}",
            )
        elif resp.cmd in (proto.SVC_CMD_MOTOR_TEST, proto.SVC_CMD_MOTOR_STOP):
            with self._lock:
                self._last_motor = {"ts": ts_now, "status": resp.status, "data": dict(resp.data)}
            self._log(lvl, f"ТЕСТ моторы: {resp.data.get('msg', resp.data)}")
        elif resp.cmd == proto.SVC_CMD_VIDEO_CTRL:
            auto_target = ""
            with self._lock:
                self._video_profile = str(resp.data.get("profile", self._video_profile))
                self._video_running = bool(resp.data.get("running", False))
                if self._video_auto_start_pending:
                    self._video_auto_start_pending = False
                    if (not self._video_running) and self._auto_start_profile in ("ppp", "lte", "hd"):
                        auto_target = self._auto_start_profile
            self._log(lvl, f"Видео БК: {resp.data.get('msg', resp.data)}")
            if auto_target:
                try:
                    self.request_video_ctrl(auto_target)
                    self._log("INFO", f"Видео БК: автозапуск «{auto_target}» при подключении...")
                except Exception as exc:
                    self._log("ERR", f"Видео БК: ошибка автозапуска ({exc}).")
        elif resp.cmd == proto.SVC_CMD_ESP_LED:
            with self._lock:
                if "mode" in resp.data:
                    self._esp_led_state = str(resp.data["mode"])
            self._log(lvl, f"Светофор ESP32: {resp.data.get('msg', resp.data)}")

    def _run_loop(self) -> None:
        """Фоновый цикл отправки 25 Гц и реактивного чтения входящих UDP-пакетов."""
        with self._lock:
            step_interval = 1.0 / max(1.0, self._rate_hz)
        next_tx = time.monotonic()
        last_push = 0.0

        while not self._stop_event.is_set():
            now = time.monotonic()
            if now >= next_tx:
                self._step_tx(now)
                next_tx = now + step_interval

            with self._lock:
                sock = self._sock
            if sock is not None:
                wait_s = max(0.005, min(0.025, next_tx - time.monotonic()))
                try:
                    readable, _, _ = select.select([sock], [], [], wait_s)
                except (OSError, ValueError):
                    readable = []
                if readable:
                    if self._poll_rx():
                        now2 = time.monotonic()
                        if now2 - last_push >= 0.04:
                            last_push = now2
                            self._notify()
            else:
                self._stop_event.wait(0.02)

            # Периодический пуш состояния даже при потере пакетов (чтобы статус-бар зафиксировал таймаут).
            now3 = time.monotonic()
            if now3 - last_push >= 0.25:
                last_push = now3
                self._notify()

    def get_snapshot(self) -> dict[str, Any]:
        """Возвращает полный снимок состояния пульта и телеметрии для браузера/API."""
        now = time.monotonic()
        with self._lock:
            tlm = self._last_tlm
            online = self._is_online_locked(now)
            age_ms = None if tlm is None else max(0, int((now - self._last_tlm_time) * 1000.0))
            armed = self._is_armed_locked()
            fc_ok = self._is_fc_ok_locked()
            arm_pending = now < self._arm_confirm_until
            video_stats = self._video_stats_fn() if self._video_stats_fn is not None else {}

            tlm_dict: dict[str, Any] | None = None
            if tlm is not None:
                tlm_dict = {
                    "seq": tlm.seq,
                    "batt_v": round(tlm.batt_mv / 1000.0, 2),
                    "batt_a": round(tlm.batt_ca / 100.0, 2),
                    "roll_deg": round(tlm.roll_cd / 100.0, 2),
                    "pitch_deg": round(tlm.pitch_cd / 100.0, 2),
                    "yaw_deg": round(tlm.yaw_cd / 100.0, 1),
                    "alt_m": round(tlm.alt_cm / 100.0, 2),
                    "mode_id": tlm.mode_id,
                    "mode_name": proto.MODE_NAMES.get(tlm.mode_id, str(tlm.mode_id)),
                    "armed": armed,
                    "watchdog": bool(tlm.flags & proto.TLM_FLAG_WATCHDOG),
                    "fc_ok": fc_ok,
                    "video_ok": bool(tlm.flags & proto.TLM_FLAG_VIDEO_OK),
                    "opi_temp_c": round(tlm.opi_temp_c10 / 10.0, 1),
                    "rx_age_ms": tlm.rx_age_ms,
                    "rx_loss_pct": tlm.rx_loss_pct,
                }

            return {
                "connected": self._connected,
                "online": online,
                "target_host": self._target_host,
                "target_port": self._target_port,
                "local_port": self._local_port,
                "rate_hz": self._rate_hz,
                "rtt_ms": None if self._rtt_ms is None else round(self._rtt_ms, 1),
                "tlm_age_ms": age_ms,
                "tlm_loss_pct": self._tlm_tracker.loss_percent(),
                "sent_ctrl": self._sent_ctrl,
                "rx_tlm": self._rx_tlm,
                "rx_bad": self._rx_bad,
                "axes": {
                    "roll": round(self._roll, 3),
                    "pitch": round(self._pitch, 3),
                    "yaw": round(self._yaw, 3),
                    "throttle": round(self._throttle, 3),
                },
                "mode_id": self._mode_id,
                "mode_name": proto.MODE_NAMES.get(self._mode_id, str(self._mode_id)),
                "armed": armed,
                "fc_ok": fc_ok,
                "arm_confirm_pending": arm_pending,
                "arm_confirm_left_s": round(max(0.0, self._arm_confirm_until - now), 1) if arm_pending else 0.0,
                "video_profile": self._video_profile,
                "video_running": self._video_running,
                "esp_led_state": self._esp_led_state,
                "telemetry": tlm_dict,
                "video": video_stats,
                "last_diag": self._last_diag,
                "last_motor": self._last_motor,
            }
