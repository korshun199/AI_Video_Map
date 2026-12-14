#!/usr/bin/env python3
"""Стендовая калибровка компаса с непрерывной телеметрией MAVLink."""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import termios
import threading
import time
import tty
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import serial
from pymavlink.dialects.v20 import ardupilotmega as mavlink


# Идентификаторы команд ArduPilot, которых нет в общем наборе MAVLink.
CMD_START_MAG_CAL = 42424
CMD_CANCEL_MAG_CAL = 42426
CMD_SET_MESSAGE_INTERVAL = 511

# Идентификаторы сообщений MAVLink, для которых включается отдельный поток.
MSG_RAW_IMU = 27
MSG_MAG_CAL_PROGRESS = 191

# Состояния компасного калибратора ArduPilot.
CAL_WAITING = 1
CAL_RUNNING_STEP_ONE = 2
CAL_RUNNING_STEP_TWO = 3
CAL_SUCCESS = 4
GUIDE_STEP_TIMEOUT = 180.0

# Автопоиск ограничен USB-устройствами ArduPilot; серийный номер платы не хранится в Git.
ARDUPILOT_PORT_GLOB = "usb-ArduPilot*"

# Шесть положений калибровки в ориентации самого дрона.
CALIBRATION_STEPS = (
    ("ПЕРЕД / НОС ВНИЗ", "Направь нос дрона прямо к полу."),
    ("ЗАД / ХВОСТ ВНИЗ", "Направь хвост дрона прямо к полу."),
    ("ЛЕВЫЙ БОРТ ВНИЗ", "Опусти к полу левую сторону дрона."),
    ("ПРАВЫЙ БОРТ ВНИЗ", "Опусти к полу правую сторону дрона."),
    ("ВЕРХ ДРОНА ВНИЗ", "Переверни дрон верхней стороной прямо к полу."),
    ("ДНИЩЕ ВНИЗ", "Поставь дрон как при посадке: днище к полу."),
)


class RunLog:
    """Создаёт отдельный журнал попытки и синхронно сбрасывает каждую запись."""

    def __init__(self, directory: Path) -> None:
        # Каталог и файл журнала находятся внутри проекта и не перезаписываются.
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.path = directory / f"fc-magcal-{stamp}.jsonl"
        descriptor = os.open(
            self.path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        self.file = os.fdopen(descriptor, "w", encoding="utf-8")
        self.write("session_created", log_path=str(self.path))

    def write(self, event: str, **fields: Any) -> None:
        """Добавляет одну запись JSONL и немедленно сбрасывает её на диск."""
        row = {
            "time_utc": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **fields,
        }
        self.file.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.file.flush()
        os.fsync(self.file.fileno())

    def close(self) -> None:
        """Закрывает файл журнала после завершения или отмены сеанса."""
        self.file.close()


class MavlinkSession:
    """Ведёт единственное последовательное соединение с полётником."""

    def __init__(self, port: str, log: RunLog) -> None:
        # Один эксклюзивный порт исключает одновременное чтение Mission Planner.
        self.serial = serial.Serial(
            port,
            baudrate=115200,
            timeout=0.1,
            exclusive=True,
        )
        self.mav = mavlink.MAVLink(self.serial, srcSystem=255, srcComponent=190)
        self.mav.robust_parsing = True
        self.log = log
        self.target_system: int | None = None
        self.target_component: int | None = None
        self.last_gcs_heartbeat = 0.0
        self.last_raw_console = 0.0
        self.last_progress_console_key: tuple[int, int] | None = None
        self.last_report_console_key: tuple[int, float, int] | None = None
        self.quiet_live = False
        self.raw_imu_count = 0
        self.raw_imu_min = [None, None, None]
        self.raw_imu_max = [None, None, None]
        self.sys_status: Any | None = None
        self.params: dict[str, float] = {}
        self.latest_progress: dict[str, Any] | None = None
        self.latest_progress_time = 0.0
        self.progress_count = 0
        self.reports: dict[int, dict[str, Any]] = {}

    def close(self) -> None:
        """Закрывает последовательный порт после остановки обмена."""
        if self.serial.is_open:
            self.serial.close()

    def set_target(self, heartbeat: Any) -> None:
        """Запоминает адрес автопилота из принятого HEARTBEAT."""
        self.target_system = heartbeat.get_srcSystem()
        self.target_component = heartbeat.get_srcComponent()

    def send_gcs_heartbeat(self) -> None:
        """Поддерживает активность GCS-канала с частотой один пакет в секунду."""
        if self.target_system is None:
            return
        now = time.monotonic()
        if now - self.last_gcs_heartbeat < 1.0:
            return
        self.mav.heartbeat_send(
            mavlink.MAV_TYPE_GCS,
            mavlink.MAV_AUTOPILOT_INVALID,
            0,
            0,
            mavlink.MAV_STATE_ACTIVE,
        )
        self.last_gcs_heartbeat = now

    @staticmethod
    def _text(value: Any) -> str:
        """Преобразует поле MAVLink в обычный текст без нулевых окончаний."""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace").rstrip("\x00")
        return str(value).rstrip("\x00")

    def _record_message(self, message: Any) -> None:
        """Сохраняет только нужные для стенда поля телеметрии."""
        message_type = message.get_type()
        now = time.monotonic()

        if message_type == "STATUSTEXT":
            text = self._text(message.text)
            self.log.write("statustext", severity=message.severity, text=text)
            print(f"[Полётник] {text}", flush=True)
        elif message_type == "SYS_STATUS":
            self.sys_status = message
            self.log.write(
                "sys_status",
                sensor_health=int(message.onboard_control_sensors_health),
            )
        elif message_type == "RAW_IMU":
            self.raw_imu_count += 1
            magnetic = {
                "x": int(message.xmag),
                "y": int(message.ymag),
                "z": int(message.zmag),
            }
            for index, value in enumerate(magnetic.values()):
                previous_min = self.raw_imu_min[index]
                previous_max = self.raw_imu_max[index]
                self.raw_imu_min[index] = value if previous_min is None else min(previous_min, value)
                self.raw_imu_max[index] = value if previous_max is None else max(previous_max, value)
            self.log.write("raw_imu", magnetic_xyz=magnetic)
            if not self.quiet_live and now - self.last_raw_console >= 10.0:
                print(
                    "[Компас] RAW_IMU: "
                    f"X={magnetic['x']} Y={magnetic['y']} Z={magnetic['z']} | "
                    f"диапазон X/Y/Z={self._raw_ranges()}",
                    flush=True,
                )
                self.last_raw_console = now
        elif message_type == "PARAM_VALUE":
            name = self._text(message.param_id)
            value = float(message.param_value)
            self.params[name] = value
            self.log.write("param_value", name=name, value=value)
        elif message_type == "COMMAND_ACK":
            self.log.write(
                "command_ack",
                command=int(message.command),
                result=int(message.result),
            )
        elif message_type == "MAG_CAL_PROGRESS":
            self.progress_count += 1
            self.latest_progress_time = now
            self.latest_progress = {
                "compass_id": int(message.compass_id),
                "cal_mask": int(message.cal_mask),
                "cal_status": int(message.cal_status),
                "attempt": int(message.attempt),
                "completion_pct": int(message.completion_pct),
                "completion_mask": list(message.completion_mask),
            }
            self.log.write("mag_cal_progress", **self.latest_progress)
            console_key = (
                self.latest_progress["cal_status"],
                self.latest_progress["completion_pct"],
            )
            if console_key != self.last_progress_console_key:
                self.last_progress_console_key = console_key
                print(
                    "[Калибровка] "
                    f"статус={console_key[0]} прогресс={console_key[1]}%",
                    flush=True,
                )
        elif message_type == "MAG_CAL_REPORT":
            report = {
                "compass_id": int(message.compass_id),
                "cal_mask": int(message.cal_mask),
                "cal_status": int(message.cal_status),
                "fitness": float(message.fitness),
                "autosaved": int(message.autosaved),
                "ofs_x": float(message.ofs_x),
                "ofs_y": float(message.ofs_y),
                "ofs_z": float(message.ofs_z),
                "diag_x": float(message.diag_x),
                "diag_y": float(message.diag_y),
                "diag_z": float(message.diag_z),
                "offdiag_x": float(message.offdiag_x),
                "offdiag_y": float(message.offdiag_y),
                "offdiag_z": float(message.offdiag_z),
                "orientation_confidence": float(message.orientation_confidence),
                "old_orientation": int(message.old_orientation),
                "new_orientation": int(message.new_orientation),
                "scale_factor": float(message.scale_factor),
            }
            self.reports[report["compass_id"]] = report
            self.log.write("mag_cal_report", **report)
            report_console_key = (
                report["cal_status"],
                report["fitness"],
                report["autosaved"],
            )
            if report_console_key != self.last_report_console_key:
                self.last_report_console_key = report_console_key
                print(
                    "[Итог] "
                    f"компас={report['compass_id']} "
                    f"статус={report['cal_status']} "
                    f"fitness={report['fitness']:.2f} "
                    f"autosaved={report['autosaved']}",
                    flush=True,
                )

    def _raw_ranges(self) -> str:
        """Возвращает диапазоны магнитных компонент с начала сеанса."""
        ranges = []
        for minimum, maximum in zip(self.raw_imu_min, self.raw_imu_max):
            if minimum is None or maximum is None:
                ranges.append("?")
            else:
                ranges.append(str(maximum - minimum))
        return "/".join(ranges)

    def read_messages(self, duration: float) -> list[Any]:
        """Читает и журналирует MAVLink-пакеты в течение заданного времени."""
        messages: list[Any] = []
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            self.send_gcs_heartbeat()
            payload = self.serial.read(512)
            if not payload:
                continue
            for message in self.mav.parse_buffer(payload) or []:
                if message is None:
                    continue
                self._record_message(message)
                messages.append(message)
        return messages

    def wait_for_heartbeat(self, timeout: float) -> Any | None:
        """Ищет HEARTBEAT именно от автопилота до истечения тайм-аута."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for message in self.read_messages(0.25):
                if (
                    message.get_type() == "HEARTBEAT"
                    and message.autopilot != mavlink.MAV_AUTOPILOT_INVALID
                ):
                    self.set_target(message)
                    return message
        return None

    def request_stream(self, stream_id: int, rate_hz: int) -> None:
        """Просит автопилот передавать стандартную группу MAVLink-пакетов."""
        self.mav.request_data_stream_send(
            self.target_system,
            self.target_component,
            stream_id,
            rate_hz,
            1,
        )

    def command(self, command_id: int, params: list[float], timeout: float) -> int | None:
        """Отправляет COMMAND_LONG и возвращает ACK именно этой команды."""
        padded = (params + [0.0] * 7)[:7]
        self.mav.command_long_send(
            self.target_system,
            self.target_component,
            command_id,
            0,
            *padded,
        )
        self.log.write("command_sent", command=command_id, params=padded)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for message in self.read_messages(0.25):
                if (
                    message.get_type() == "COMMAND_ACK"
                    and int(message.command) == command_id
                ):
                    return int(message.result)
        return None

    def read_parameter(self, name: str, timeout: float = 4.0) -> float | None:
        """Запрашивает одно значение параметра без записи в полётник."""
        self.mav.param_request_read_send(
            self.target_system,
            self.target_component,
            name.encode("ascii"),
            -1,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.read_messages(0.25)
            if name in self.params:
                return self.params[name]
        return None


def parse_arguments() -> argparse.Namespace:
    """Разбирает параметры и требует явного флага для старта калибровки."""
    parser = argparse.ArgumentParser(
        description="Непрерывная стендовая калибровка компаса ArduPilot."
    )
    parser.add_argument(
        "--start",
        action="store_true",
        help="явно запустить калибровку без автосохранения",
    )
    parser.add_argument(
        "--port",
        default=None,
        help="USB-порт автопилота; по умолчанию ищется единственное usb-ArduPilot*",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=20.0,
        help="секунды на первый отчёт о ходе калибровки",
    )
    parser.add_argument(
        "--no-progress-timeout",
        type=float,
        default=60.0,
        help="секунды без изменения процента до автоматической отмены",
    )
    args = parser.parse_args()
    if not args.start:
        parser.error("для отправки команды требуется явный флаг --start")
    if args.startup_timeout < 5 or args.no_progress_timeout < 10:
        parser.error("тайм-ауты слишком короткие для безопасного наблюдения")
    return args


def cancel_calibration(session: MavlinkSession, log: RunLog, reason: str) -> None:
    """Отменяет только текущую калибровку и не принимает её результат."""
    print(f"[Отмена] {reason}; параметрам компаса автосохранение выключено.", flush=True)
    result: int | None = None
    for attempt in range(1, 4):
        try:
            result = session.command(CMD_CANCEL_MAG_CAL, [0.0], timeout=2.0)
        except (OSError, serial.SerialException) as error:
            log.write(
                "cancel_error",
                reason=reason,
                attempt=attempt,
                message=str(error),
            )
            break
        log.write("cancel_attempt", reason=reason, attempt=attempt, ack=result)
        if result == mavlink.MAV_RESULT_ACCEPTED:
            break
    if result == mavlink.MAV_RESULT_ACCEPTED:
        print("[Отмена] Полётник подтвердил отмену.", flush=True)
    else:
        print(
            "[ВНИМАНИЕ] Подтверждение отмены не получено; не считай калибровку "
            "остановленной. Оставь полётник разоружённым и не подключай аккумулятор.",
            flush=True,
        )


def read_guide_input(input_queue: queue.Queue[str | None]) -> None:
    """В фоне читает пробел/q по одной клавише, не останавливая MAVLink-чтение."""
    descriptor = sys.stdin.fileno()
    while True:
        try:
            previous_settings = termios.tcgetattr(descriptor)
            try:
                tty.setcbreak(descriptor)
                current_settings = termios.tcgetattr(descriptor)
                current_settings[3] &= ~termios.ECHO
                termios.tcsetattr(descriptor, termios.TCSADRAIN, current_settings)
                character = sys.stdin.read(1)
            finally:
                termios.tcsetattr(descriptor, termios.TCSADRAIN, previous_settings)
        except (OSError, termios.error):
            input_queue.put(None)
            return

        if character == "":
            input_queue.put(None)
            return
        if character == " ":
            input_queue.put("space")
        elif character.lower() == "q" or character == "\x03":
            input_queue.put("cancel")
        else:
            input_queue.put("other")


def print_calibration_step(step_index: int, round_number: int, phase: str = "position") -> None:
    """Показывает отдельно установку положения или выполнение оборота."""
    title, direction = CALIBRATION_STEPS[step_index]
    color = "\033[1;36m" if sys.stdin.isatty() else ""
    reset = "\033[0m" if color else ""
    if phase == "position":
        print(f"\n{color}[Круг {round_number}, шаг {step_index + 1}/6 — 1. ПОЛОЖЕНИЕ] {title}{reset}", flush=True)
        print(f"  {direction} Удержи это положение несколько секунд.", flush=True)
        print("  Когда положение установлено — нажми ПРОБЕЛ. Пока не вращай вокруг вертикали.", flush=True)
    elif phase == "rotation":
        print(f"\n{color}[Круг {round_number}, шаг {step_index + 1}/6 — 2. ОБОРОТ] {title}{reset}", flush=True)
        print(
            "  Сохраняй эту же сторону направленной в пол. Медленно поверни весь дрон "
            "вокруг вертикальной оси на полный круг 360° — в любую сторону.", flush=True,
        )
        print("  Запомни деталь дрона, направленную в сторону: после круга она снова должна смотреть туда же. Затем нажми ПРОБЕЛ.", flush=True)
    else:
        raise ValueError(f"неизвестный этап подсказки: {phase}")
    print("  Компас собирает данные непрерывно, в том числе во время ожидания. q — отмена.", flush=True)


def advance_guide(step: int, round_number: int, phase: str, log: RunLog, progress: dict[str, Any] | None) -> tuple[int, int, str]:
    """Фиксирует подтверждение и переводит подсказку к следующей фазе."""
    title, _ = CALIBRATION_STEPS[step]
    log.write("guided_phase_confirmed", round=round_number, step=step + 1, title=title, phase=phase)
    if phase == "position":
        return step, round_number, "rotation"
    if phase != "rotation":
        raise ValueError(f"неизвестный этап подсказки: {phase}")
    step += 1
    if step == len(CALIBRATION_STEPS):
        log.write("guided_round_confirmed", round=round_number, completion_pct=progress["completion_pct"] if progress else None)
        print(f"[Повороты] Круг {round_number} завершён. Если полётник ещё не выдал итог, начнём следующий круг.", flush=True)
        return 0, round_number + 1, "position"
    return step, round_number, "position"


def print_all_calibration_steps() -> None:
    """Показывает все стороны сразу, если запуск идёт без интерактивного терминала."""
    print(
        "[Повороты] Направления считаются по самому дрону: представь, что смотришь "
        "от хвоста к носу; левый и правый — борта дрона.",
        flush=True,
    )
    for step_index, (title, direction) in enumerate(CALIBRATION_STEPS, start=1):
        print(f"  {step_index}/6 — {title}: {direction}", flush=True)
        print(
            "     Установи положение, удержи несколько секунд, затем сделай полный круг 360° вокруг вертикали.",
            flush=True,
        )
    print("  Полётник собирает данные непрерывно, включая установку положения и паузы.", flush=True)


def find_port(explicit_port: str | None) -> str:
    """Выбирает указанный порт или единственное USB-устройство ArduPilot."""
    if explicit_port:
        if not Path(explicit_port).exists():
            raise RuntimeError(f"USB-порт не найден: {explicit_port}")
        return explicit_port

    by_id = Path("/dev/serial/by-id")
    candidates = sorted(str(path) for path in by_id.glob(ARDUPILOT_PORT_GLOB))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise RuntimeError(
            "не найдено устройство ArduPilot в /dev/serial/by-id; "
            "проверьте USB-подключение или укажите --port"
        )
    raise RuntimeError(
        "найдено несколько устройств ArduPilot; укажите нужный --port: "
        + ", ".join(candidates)
    )


def run_calibration(args: argparse.Namespace) -> int:
    """Проверяет стенд, запускает калибровку и следит за ней в одном сеансе."""
    project_dir = Path(__file__).resolve().parents[1]
    log = RunLog(project_dir / "tmp")
    session: MavlinkSession | None = None
    start_sent = False
    final_report_received = False

    try:
        port = find_port(args.port)
        print(f"[Журнал] {log.path}", flush=True)
        print(f"[Порт] Открываю единственный MAVLink-сеанс: {port}", flush=True)
        session = MavlinkSession(port, log)

        heartbeat = session.wait_for_heartbeat(timeout=8.0)
        if heartbeat is None:
            raise RuntimeError("за 8 секунд не получен HEARTBEAT автопилота")
        if heartbeat.autopilot != mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
            raise RuntimeError("найденное устройство не сообщает ArduPilot в HEARTBEAT")
        if heartbeat.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
            raise RuntimeError("автопилот сообщает ARMED; калибровка не запущена")
        print(
            f"[Связь] Автопилот отвечает, disarmed; "
            f"sys={session.target_system} comp={session.target_component}.",
            flush=True,
        )

        # Потоки запрашиваются и подтверждаются до команды начала калибровки.
        session.request_stream(mavlink.MAV_DATA_STREAM_EXTENDED_STATUS, 2)
        session.request_stream(mavlink.MAV_DATA_STREAM_RAW_SENSORS, 5)
        session.request_stream(mavlink.MAV_DATA_STREAM_EXTRA3, 2)
        interval_progress = session.command(
            CMD_SET_MESSAGE_INTERVAL,
            [float(MSG_MAG_CAL_PROGRESS), 1_000_000.0],
            timeout=5.0,
        )
        interval_raw = session.command(
            CMD_SET_MESSAGE_INTERVAL,
            [float(MSG_RAW_IMU), 200_000.0],
            timeout=5.0,
        )
        if interval_progress != mavlink.MAV_RESULT_ACCEPTED:
            raise RuntimeError(
                f"полётник не подтвердил поток MAG_CAL_PROGRESS: {interval_progress}"
            )
        if interval_raw != mavlink.MAV_RESULT_ACCEPTED:
            raise RuntimeError(f"полётник не подтвердил поток RAW_IMU: {interval_raw}")

        # Эти параметры только читаются; прошивка меняет COMPASS_LEARN при старте.
        fit_limit = session.read_parameter("COMPASS_CAL_FIT")
        learn_mode = session.read_parameter("COMPASS_LEARN")
        old_offsets = {
            axis: session.read_parameter(f"COMPASS_OFS_{axis}")
            for axis in ("X", "Y", "Z")
        }
        if fit_limit is None or learn_mode is None or any(v is None for v in old_offsets.values()):
            raise RuntimeError("не удалось прочитать параметры компаса; старт отменён")
        if abs(learn_mode) > 0.01:
            raise RuntimeError(
                "COMPASS_LEARN не равен 0; старт остановлен, чтобы не менять его "
                "побочным действием прошивки"
            )

        # Нужны исправный датчик и несколько живых магнитных пакетов до старта.
        session.read_messages(3.0)
        if session.sys_status is None:
            raise RuntimeError("не получен SYS_STATUS; состояние датчиков неизвестно")
        sensor_health = session.sys_status.onboard_control_sensors_health
        mag_ok = bool(sensor_health & mavlink.MAV_SYS_STATUS_SENSOR_3D_MAG)
        baro_ok = bool(sensor_health & mavlink.MAV_SYS_STATUS_SENSOR_ABSOLUTE_PRESSURE)
        if not mag_ok:
            raise RuntimeError("компас не отмечен исправным; старт отменён")
        if not baro_ok:
            raise RuntimeError("барометр не отмечен исправным; старт отменён")
        if session.raw_imu_count < 3:
            raise RuntimeError(
                f"получено только {session.raw_imu_count} RAW_IMU-пакетов; "
                "поток датчика не подтверждён"
            )

        print(
            "[Проверка] MAG и BARO исправны; "
            f"RAW_IMU={session.raw_imu_count}; fitness-порог={fit_limit}; "
            f"COMPASS_LEARN={learn_mode}; смещения={old_offsets}.",
            flush=True,
        )

        # Параметры старта: все используемые компасы, без retry/autosave/autoreboot.
        start_sent = True
        start_ack = session.command(
            CMD_START_MAG_CAL,
            [0.0, 0.0, 0.0, 5.0, 0.0],
            timeout=8.0,
        )
        if start_ack != mavlink.MAV_RESULT_ACCEPTED:
            cancel_calibration(session, log, "ACK старта не подтверждён")
            start_sent = False
            return 1

        # Отчёты и прогресс, принятые до ACK, относятся к прошлому состоянию.
        previous_progress_count = session.progress_count
        session.reports.clear()

        print(
            "[Старт] Команда принята; автосохранение и авторестарт выключены. "
            "Жду подтверждение потока прогресса перед движением.",
            flush=True,
        )
        start_time = time.monotonic()
        first_progress_deadline = start_time + args.startup_timeout
        active_state_seen = False
        previous_progress_key: tuple[int, int, tuple[int, ...]] | None = None
        last_change = start_time
        guide_started = False
        guide_interactive = False
        guide_step = 0
        guide_round = 1
        guide_phase = "position"
        guide_deadline: float | None = None
        guide_input: queue.Queue[str | None] = queue.Queue()

        while True:
            session.read_messages(0.5)
            progress = session.latest_progress
            if session.progress_count > previous_progress_count and progress is not None:
                previous_progress_count = session.progress_count
                status = progress["cal_status"]
                progress_key = (
                    status,
                    progress["completion_pct"],
                    tuple(progress["completion_mask"]),
                )
                if progress_key != previous_progress_key:
                    previous_progress_key = progress_key
                    last_change = time.monotonic()
                if status in (CAL_RUNNING_STEP_ONE, CAL_RUNNING_STEP_TWO):
                    if not active_state_seen:
                        active_state_seen = True
                        print(
                            "[Поток подтверждён] Полётник передаёт активное состояние "
                            "калибратора. Сейчас дам повороты по одному.",
                            flush=True,
                        )
                        if not guide_started:
                            guide_started = True
                            print(
                                "[Ориентиры] Нос — сторона камеры и стрелки полётника; "
                                "хвост — противоположная. Лево и право — стороны дрона, "
                                "если смотреть от хвоста к носу.",
                                flush=True,
                            )
                            print("[Сбор данных] Калибровка активна непрерывно. Пробел меняет только подсказку; он не запускает и не останавливает измерения.", flush=True)
                            if sys.stdin.isatty():
                                guide_interactive = True
                                session.quiet_live = True
                                reader = threading.Thread(
                                    target=read_guide_input,
                                    args=(guide_input,),
                                    daemon=True,
                                )
                                reader.start()
                                print_calibration_step(guide_step, guide_round)
                                guide_deadline = time.monotonic() + GUIDE_STEP_TIMEOUT
                            else:
                                print_all_calibration_steps()
                                guide_step = len(CALIBRATION_STEPS)
                elif status == CAL_WAITING:
                    print(
                        "[Ожидание] Поток прогресса виден, калибратор ожидает первые точки.",
                        flush=True,
                    )

            # Сначала принимаем готовый отчёт, чтобы watchdog не отменил уже
            # завершённую калибровку в том же цикле чтения MAVLink.
            if active_state_seen and progress is not None and session.reports:
                expected_mask = progress["cal_mask"]
                reported_mask = sum(1 << compass_id for compass_id in session.reports)
                if expected_mask and (reported_mask & expected_mask) == expected_mask:
                    final_report_received = True
                    print("\n[СТОП] Полётник завершил калибровку. Больше не вращай дрон; можно поставить его на стол.", flush=True)
                    reports = [
                        report
                        for compass_id, report in sorted(session.reports.items())
                        if expected_mask & (1 << compass_id)
                    ]
                    fitness_ok = all(
                        report["cal_status"] == CAL_SUCCESS
                        and report["fitness"] <= fit_limit
                        for report in reports
                    )
                    if fitness_ok:
                        print(
                            "[Успех] Все компасы из маски прошли порог. "
                            "Результат оставлен на проверку; автоматически не принят.",
                            flush=True,
                        )
                        return 0
                    print(
                        "[Результат] Хотя бы один компас не прошёл порог либо "
                        "завершился ошибкой; результат автоматически не принимался.",
                        flush=True,
                    )
                    return 1

            now = time.monotonic()
            if guide_interactive and guide_step < len(CALIBRATION_STEPS):
                try:
                    answer = guide_input.get_nowait()
                except queue.Empty:
                    answer = None
                    input_received = False
                else:
                    input_received = True

                if input_received and answer == "cancel":
                    cancel_calibration(session, log, "владелец отменил пошаговую калибровку")
                    start_sent = False
                    return 1
                if input_received and answer is None:
                    guide_interactive = False
                    print_all_calibration_steps()
                    guide_step = len(CALIBRATION_STEPS)
                    print(
                        "[Подсказки] Ввод закрыт; дальнейшие шаги показаны списком выше.",
                        flush=True,
                    )
                elif input_received and answer == "space":
                    guide_step, guide_round, guide_phase = advance_guide(
                        guide_step, guide_round, guide_phase, log, progress
                    )
                    print_calibration_step(guide_step, guide_round, guide_phase)
                    guide_deadline = now + GUIDE_STEP_TIMEOUT
                elif input_received and answer:
                    print(
                        "[Подсказки] Подтверди текущий этап пробелом; для отмены нажми q.",
                        flush=True,
                    )

            if not active_state_seen and now >= first_progress_deadline:
                cancel_calibration(
                    session,
                    log,
                    "за отведённое время не появилось активное состояние калибратора",
                )
                start_sent = False
                return 1
            if guide_interactive and guide_deadline is not None and now >= guide_deadline:
                cancel_calibration(
                    session,
                    log,
                    "не получено подтверждение поворота пробелом за отведённое время",
                )
                start_sent = False
                return 1
            no_progress_limit = args.no_progress_timeout
            if guide_interactive:
                no_progress_limit = max(no_progress_limit, GUIDE_STEP_TIMEOUT)
            if active_state_seen and now - last_change >= no_progress_limit:
                cancel_calibration(
                    session,
                    log,
                    "стадия, процент и маска покрытия не менялись",
                )
                start_sent = False
                return 1

    except KeyboardInterrupt:
        print("[Остановка] Получен Ctrl+C.", flush=True)
        if session is not None and start_sent and not final_report_received:
            cancel_calibration(session, log, "оператор прервал сеанс")
        return 130
    except (OSError, serial.SerialException, RuntimeError, ValueError) as error:
        print(f"[Ошибка] {error}", flush=True)
        log.write("error", message=str(error))
        if session is not None and start_sent and not final_report_received:
            cancel_calibration(session, log, "ошибка во время активного сеанса")
        return 1
    finally:
        # Порт всегда закрывается; команда отмены отправляется только до итога.
        if session is not None:
            session.close()
        log.close()


def main() -> int:
    """Запускает строго подтверждённую стендовую процедуру и возвращает код."""
    args = parse_arguments()
    return run_calibration(args)


if __name__ == "__main__":
    sys.exit(main())
