#!/usr/bin/env python3
"""Программа пилота на ПК (Шаг 1): UDP-канал управления + телеметрия + HUD.

Работает со всеми тремя источниками ввода через InputManager:
- keyboard (клавиатура по умолчанию, удобно для стола и SITL);
- gamepad (геймпад/джойстик HID через pygame);
- rc_usb (USB-радиопульт EdgeTX/OpenTX/RadioMaster/ELRS через pygame).

Видео-приёмник будет подключён отдельным процессом на Шаге 5, чтобы падение видео
не влияло на цикл управления.
"""

from __future__ import annotations

import argparse
import curses
from dataclasses import dataclass
import socket
import sys
import time
from typing import Any

# Разрешаем прямой запуск файла `python3 remote/ground_app.py`.
if __package__ in (None, ""):
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from remote.ground_inputs import (
    ControlState,
    InputError,
    InputManager,
    InputProfile,
    JoystickAdapter,
    KeyboardAdapter,
    RcUsbAdapter,
    load_default_profile,
    make_pygame_backend,
)
from remote.protocol import (
    MODE_NAMES,
    SVC_CMD_DIAG_SENSORS,
    SVC_CMD_ESP_LED,
    SVC_CMD_MOTOR_STOP,
    SVC_CMD_MOTOR_TEST,
    SVC_CMD_VIDEO_CTRL,
    SVC_LED_DEFAULT_HZ,
    SVC_LED_DEFAULT_SEC,
    SVC_LED_NAME_TO_CODE,
    SVC_VIDEO_NAME_TO_CODE,
    SVC_VIDEO_STATUS,
    TLM_FLAG_ARMED,
    TLM_FLAG_FC_OK,
    TLM_FLAG_VIDEO_OK,
    TLM_FLAG_WATCHDOG,
    PingPacket,
    ProtocolError,
    SequenceTracker,
    ServiceReqPacket,
    ServiceRespPacket,
    TelemetryPacket,
    decode_packet,
)

# Порог устаревания телеметрии для индикации потери связи в HUD (мс).
TLM_STALE_MS = 1000
# Зарезервированный лимит размера входящей UDP-датаграммы.
UDP_MAX_BYTES = 2048


def monotonic_ms() -> int:
    """Возвращает монотонное время в миллисекундах (uint32)."""
    return int(time.monotonic() * 1000.0) & 0xFFFFFFFF


@dataclass
class LinkMetrics:
    """Статистика UDP-линка между ПК пилота и бортовым компьютером."""

    sent_ctrl: int = 0                  # Отправлено пакетов управления.
    sent_ping: int = 0                  # Отправлено PING.
    rx_tlm: int = 0                     # Принято свежих пакетов телеметрии.
    rx_bad: int = 0                     # Отброшено битых/некорректных пакетов.
    rtt_ms: float | None = None         # Последний измеренный RTT в мс.
    last_tlm: TelemetryPacket | None = None  # Последняя валидная телеметрия.
    last_tlm_time: float = 0.0          # Время приёма телеметрии (time.monotonic).
    last_warning: str = ""              # Последнее сообщение/предупреждение.

    def tlm_age_ms(self, now: float | None = None) -> int | None:
        """Возвращает возраст последней телеметрии в мс либо None, если её не было."""
        if self.last_tlm is None:
            return None
        cur = time.monotonic() if now is None else now
        return max(0, int((cur - self.last_tlm_time) * 1000.0))


class GroundSession:
    """Сетевой цикл отправки команд, приёма телеметрии и замера задержки."""

    def __init__(
        self,
        target_host: str,
        target_port: int,
        local_port: int,
        inputs: InputManager,
        rate_hz: float = 25.0,
    ) -> None:
        """Открывает неблокирующий UDP-сокет и готовит счётчики."""
        if not (1.0 <= rate_hz <= 60.0):
            raise ValueError(f"rate_hz={rate_hz} вне диапазона [1, 60]")
        if not (1 <= target_port <= 65535):
            raise ValueError(f"Неверный target_port={target_port}")
        if not (0 <= local_port <= 65535):
            raise ValueError(f"Неверный local_port={local_port}")
        self.target = (target_host, target_port)
        self.inputs = inputs
        self.rate_hz = float(rate_hz)
        # Неблокирующий UDP-сокет (без TCP-блокировок на LTE).
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", local_port))
        self.sock.setblocking(False)
        # Счётчики последовательности и качества канала.
        self._ctrl_seq = 0
        self._ping_seq = 0
        self._svc_seq = 0
        self._tlm_tracker = SequenceTracker()
        self._svc_responses: list[ServiceRespPacket] = []
        self._last_ping_time = 0.0
        self._last_step_time = time.monotonic()
        self.metrics = LinkMetrics()
        self.last_state = ControlState(source=inputs.active_source)

    @property
    def local_port(self) -> int:
        """Возвращает фактически назначенный локальный UDP-порт."""
        return int(self.sock.getsockname()[1])

    def close(self) -> None:
        """Аккуратно закрывает UDP-сокет."""
        try:
            self.sock.close()
        except OSError:
            pass

    def _poll_rx(self) -> None:
        """Читает все накопившиеся входящие UDP-пакеты без блокировки."""
        while True:
            try:
                data, _addr = self.sock.recvfrom(UDP_MAX_BYTES)
            except BlockingIOError:
                break
            except OSError as exc:
                self.metrics.last_warning = f"Ошибка UDP приёма: {exc}"
                break
            try:
                pkt = decode_packet(data)
            except ProtocolError:
                self.metrics.rx_bad += 1
                continue
            now_ms = monotonic_ms()
            if isinstance(pkt, TelemetryPacket):
                accepted, tlm_reset = self._tlm_tracker.update_resync(pkt.seq, allow_restart=True)
                if accepted:
                    self.metrics.rx_tlm += 1
                    self.metrics.last_tlm = pkt
                    self.metrics.last_tlm_time = time.monotonic()
                    if tlm_reset:
                        self.metrics.last_warning = "Переподключение: телеметрия борта синхронизирована."
                    if pkt.echo_ts_ms > 0:
                        rtt = (now_ms - pkt.echo_ts_ms) & 0xFFFFFFFF
                        if rtt < 10000:
                            self.metrics.rtt_ms = float(rtt)
            elif isinstance(pkt, PingPacket) and pkt.is_pong:
                rtt = (now_ms - pkt.ts_mono_ms) & 0xFFFFFFFF
                if rtt < 10000:
                    self.metrics.rtt_ms = float(rtt)
            elif isinstance(pkt, ServiceRespPacket):
                self._svc_responses.append(pkt)
                if len(self._svc_responses) > 32:
                    self._svc_responses.pop(0)

    def step(self) -> ControlState:
        """Выполняет один такт цикла: опрос ввода -> отправка UDP -> разбор RX."""
        now = time.monotonic()
        dt = max(0.0, min(0.25, now - self._last_step_time))
        self._last_step_time = now

        try:
            state = self.inputs.read(dt)
        except InputError as exc:
            # При сбое контроллера не держим старую команду — уходим в нейтраль.
            state = ControlState(source=self.inputs.active_source, warning=str(exc))

        self.last_state = state
        if state.warning:
            self.metrics.last_warning = state.warning

        self._ctrl_seq = (self._ctrl_seq + 1) & 0xFFFFFFFF
        ctrl_pkt = state.to_packet(self._ctrl_seq, monotonic_ms())
        try:
            self.sock.sendto(ctrl_pkt.to_bytes(), self.target)
            self.metrics.sent_ctrl += 1
        except OSError as exc:
            self.metrics.last_warning = f"Ошибка UDP отправки: {exc}"

        # Периодический PING раз в секунду для замера RTT даже без телеметрии.
        if now - self._last_ping_time >= 1.0:
            self._last_ping_time = now
            self._ping_seq = (self._ping_seq + 1) & 0xFFFFFFFF
            ping_pkt = PingPacket(seq=self._ping_seq, ts_mono_ms=monotonic_ms(), is_pong=False)
            try:
                self.sock.sendto(ping_pkt.to_bytes(), self.target)
                self.metrics.sent_ping += 1
            except OSError:
                pass

        self._poll_rx()
        return state

    def tlm_loss_pct(self) -> int:
        """Возвращает оценку потерь входящей телеметрии в процентах."""
        return self._tlm_tracker.loss_percent()

    def send_service_request(self, cmd: int, arg1: int = 0, arg2: int = 0, arg3: int = 0) -> int:
        """Отправляет сервисный запрос диагностики/теста на борт и возвращает seq."""
        self._svc_seq = (self._svc_seq + 1) & 0xFFFFFFFF
        pkt = ServiceReqPacket(
            seq=self._svc_seq,
            ts_mono_ms=monotonic_ms(),
            cmd=cmd,
            arg1=arg1,
            arg2=arg2,
            arg3=arg3,
        )
        self.sock.sendto(pkt.to_bytes(), self.target)
        return self._svc_seq

    def send_diag_sensors(self) -> int:
        """Запрашивает диагностику всех датчиков и оборудования на БК."""
        return self.send_service_request(SVC_CMD_DIAG_SENSORS)

    def send_motor_test(self, motor: int, pct: int, duration_s: float) -> int:
        """Запрашивает безопасный ограниченный тест одного двигателя."""
        dsec = int(round(duration_s * 10.0))
        return self.send_service_request(SVC_CMD_MOTOR_TEST, arg1=motor, arg2=pct, arg3=dsec)

    def send_motor_stop(self) -> int:
        """Отправляет команду остановки моторного теста."""
        return self.send_service_request(SVC_CMD_MOTOR_STOP)

    def send_video_ctrl(self, profile: str = "ppp", test_pattern: bool = False) -> int:
        """Запрашивает запуск, смену профиля, остановку или статус видеопотока на БК."""
        key = str(profile).strip().lower()
        if key == "status":
            code = SVC_VIDEO_STATUS
        elif key in SVC_VIDEO_NAME_TO_CODE:
            code = SVC_VIDEO_NAME_TO_CODE[key]
        else:
            raise ValueError(f"Неизвестный видеопрофиль: {profile!r}")
        return self.send_service_request(SVC_CMD_VIDEO_CTRL, arg1=code, arg2=1 if test_pattern else 0)

    def send_esp_led(
        self,
        mode: str = "green",
        duration_s: int = SVC_LED_DEFAULT_SEC,
        freq_hz: int = SVC_LED_DEFAULT_HZ,
    ) -> int:
        """Отправляет команду управления светофором ESP32 через бортовой агент."""
        key = str(mode).strip().lower()
        if key not in SVC_LED_NAME_TO_CODE:
            raise ValueError(f"Неизвестный режим светофора: {mode!r}")
        code = SVC_LED_NAME_TO_CODE[key]
        return self.send_service_request(
            SVC_CMD_ESP_LED, arg1=code, arg2=int(duration_s), arg3=int(freq_hz)
        )

    def pop_service_responses(self) -> list[ServiceRespPacket]:
        """Возвращает и очищает буфер полученных сервисных ответов."""
        out = list(self._svc_responses)
        self._svc_responses.clear()
        return out


def build_input_manager(
    source: str,
    profile_path: str | None = None,
    device_index: int = 0,
) -> InputManager:
    """Собирает InputManager: клавиатура всегда доступна, HID — по выбору."""
    kb_profile = load_default_profile("keyboard")
    if source == "keyboard" and profile_path:
        kb_profile = InputProfile.from_json(profile_path)
    adapters: dict[str, Any] = {"keyboard": KeyboardAdapter(kb_profile)}

    if source in ("gamepad", "rc_usb"):
        hid_profile = InputProfile.from_json(profile_path) if profile_path else load_default_profile(source)
        poll_fn = make_pygame_backend(device_index=device_index)
        if source == "gamepad":
            adapters["gamepad"] = JoystickAdapter(hid_profile, poll_fn)
        else:
            adapters["rc_usb"] = RcUsbAdapter(hid_profile, poll_fn)

    return InputManager(adapters, initial_source=source)


def _format_hud_lines(session: GroundSession) -> list[str]:
    """Готовит компактные строки статуса для curses HUD или текстового вывода."""
    m = session.metrics
    st = session.last_state
    tlm = m.last_tlm
    age = m.tlm_age_ms()
    link_state = "ОЖИДАНИЕ"
    if age is not None:
        link_state = "OK" if age <= TLM_STALE_MS else "ПОТЕРЯ"
    rtt_str = f"{m.rtt_ms:.0f} мс" if m.rtt_ms is not None else "—"
    age_str = f"{age} мс" if age is not None else "—"

    lines = [
        "=== AI_Video_Map :: Пульт пилота (UDP / WireGuard) ===",
        f"Цель: {session.target[0]}:{session.target[1]} | Лок. порт: {session.local_port} | Ввод: {session.inputs.active_source}",
        f"Связь: {link_state} | RTT: {rtt_str} | Возраст TLM: {age_str} | Потери TLM: {session.tlm_loss_pct()}% | Битых: {m.rx_bad}",
        f"Команда: R={st.roll:+.2f} P={st.pitch:+.2f} Y={st.yaw:+.2f} THR={st.throttle * 100:5.1f}% | Режим: {MODE_NAMES.get(st.mode_id, str(st.mode_id))}",
    ]
    if tlm is not None:
        armed = "ARMED" if (tlm.flags & TLM_FLAG_ARMED) else "DISARM"
        wd = "WATCHDOG!" if (tlm.flags & TLM_FLAG_WATCHDOG) else "ok"
        fc = "OK" if (tlm.flags & TLM_FLAG_FC_OK) else "НЕТ"
        vid = "OK" if (tlm.flags & TLM_FLAG_VIDEO_OK) else "off"
        lines.append(
            f"Борт: {armed} | FC: {fc} | WD: {wd} | Видео: {vid} | "
            f"АКБ: {tlm.batt_mv / 1000:.2f} В {tlm.batt_ca / 100:.2f} А | "
            f"OPi5: {tlm.opi_temp_c10 / 10:.1f} °C"
        )
        lines.append(
            f"Углы: R={tlm.roll_cd / 100:+.1f}° P={tlm.pitch_cd / 100:+.1f}° Y={tlm.yaw_cd / 100:.1f}° | "
            f"Alt: {tlm.alt_cm / 100:.2f} м | RX age: {tlm.rx_age_ms} мс | RX loss: {tlm.rx_loss_pct}%"
        )
    else:
        lines.append("Борт: телеметрия пока не поступала")
    lines.append(
        "Клавиши: W/S газ | A/D yaw | ←/→ roll | I/K pitch | 1-4 режимы | F→G ARM | X DISARM | Пробел ESTOP | Q выход"
    )
    if m.last_warning:
        lines.append(f"[ВНИМАНИЕ] {m.last_warning}")
    return lines


def _map_curses_key(code: int) -> str | None:
    """Преобразует код клавиши curses в имя для KeyboardAdapter."""
    if code == curses.KEY_UP:
        return "up"
    if code == curses.KEY_DOWN:
        return "down"
    if code == curses.KEY_LEFT:
        return "left"
    if code == curses.KEY_RIGHT:
        return "right"
    if 32 <= code <= 126:
        return chr(code).lower()
    return None


def _run_curses(stdscr: "curses._CursesWindow", session: GroundSession, kb_adapter: KeyboardAdapter) -> None:
    """Основной интерактивный цикл HUD в терминале."""
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.timeout(0)
    period = 1.0 / session.rate_hz
    next_tick = time.monotonic()

    while True:
        while True:
            ch = stdscr.getch()
            if ch == -1:
                break
            if ch in (ord("q"), ord("Q")):
                return
            key_name = _map_curses_key(ch)
            if key_name is not None and session.inputs.active_source == "keyboard":
                kb_adapter.handle_key(key_name)

        now = time.monotonic()
        if now >= next_tick:
            next_tick = now + period
            session.step()
            stdscr.erase()
            for row, line in enumerate(_format_hud_lines(session)):
                try:
                    stdscr.addnstr(row, 0, line, max(1, curses.COLS - 1))
                except curses.error:
                    pass
            stdscr.refresh()
        time.sleep(0.005)


def run_selftest() -> int:
    """Быстрая локальная самопроверка без железа и терминала."""
    kb = KeyboardAdapter(load_default_profile("keyboard"))
    mgr = InputManager({"keyboard": kb}, initial_source="keyboard")
    session = GroundSession("127.0.0.1", 19999, 0, mgr, rate_hz=20.0)
    try:
        kb.handle_key("w")
        st = session.step()
        assert abs(st.throttle - 0.05) < 1e-6, f"неожиданный газ: {st.throttle}"
        assert session.metrics.sent_ctrl == 1
        print("SELFTEST_OK")
        return 0
    finally:
        session.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(description="Пульт пилота ПК для управления дроном по UDP/WireGuard")
    parser.add_argument("--target", default="10.77.0.2", help="IP бортового агента (OPi5 в WireGuard)")
    parser.add_argument("--port", type=int, default=14600, help="UDP-порт управления на борту")
    parser.add_argument("--local-port", type=int, default=14601, help="Локальный UDP-порт приёма телеметрии")
    parser.add_argument("--source", choices=("keyboard", "gamepad", "rc_usb"), default="keyboard", help="Активный источник ввода")
    parser.add_argument("--profile", default=None, help="Путь к JSON-профилю калибровки")
    parser.add_argument("--device-index", type=int, default=0, help="Индекс HID-устройства для pygame")
    parser.add_argument("--rate", type=float, default=25.0, help="Частота отправки пакетов (Гц)")
    parser.add_argument("--headless-seconds", type=float, default=0.0, help="Прогон без curses на N секунд (для тестов)")
    parser.add_argument("--selftest", action="store_true", help="Выполнить локальную самопроверку и выйти")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа пульта пилота."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()

    try:
        inputs = build_input_manager(args.source, profile_path=args.profile, device_index=args.device_index)
        session = GroundSession(args.target, args.port, args.local_port, inputs, rate_hz=args.rate)
    except (InputError, ValueError, OSError) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr)
        return 1

    try:
        if args.headless_seconds > 0:
            deadline = time.monotonic() + args.headless_seconds
            period = 1.0 / session.rate_hz
            while time.monotonic() < deadline:
                session.step()
                time.sleep(period)
            for line in _format_hud_lines(session):
                print(line)
            return 0
        kb_adapter = inputs._adapters["keyboard"]
        curses.wrapper(_run_curses, session, kb_adapter)
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
