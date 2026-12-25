#!/usr/bin/env python3
"""Бортовой агент для OPi5 (Шаг 2): UDP (WireGuard) ↔ MAVLink2 (TBF81 / SITL).

Возможности и меры безопасности:
- принимает компактные ControlPacket и PING по UDP (без TCP-блокировок на LTE);
- отбрасывает битые, дублирующиеся и устаревшие пакеты через SequenceTracker;
- жёсткий watchdog (по умолчанию 0.8 с): при обрыве связи сбрасывает управление
  (`release` — отпуск RC_CHANNELS_OVERRIDE под перехват ELRS, `neutral` — центр и
  газ=0, или `land` — команда LAND в полёте);
- блокирует отправку ARM при газе > 5% или активном watchdog;
- отдаёт TelemetryPacket с эхом `ts_mono_ms` (для замера RTT на ПК) и температурой OPi5;
- поддерживает `--dry-run` (только чтение телеметрии без команд полётнику) и `--selftest`.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
import glob
import math
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from typing import Any

# Разрешаем прямой запуск `python3 remote/drone_agent.py`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from remote.protocol import (
    CTRL_FLAG_ARM_REQ,
    CTRL_FLAG_DISARM_REQ,
    CTRL_FLAG_ESTOP,
    MODE_LAND,
    MODE_NAMES,
    MODE_STABILIZE,
    SVC_CMD_DIAG_SENSORS,
    SVC_CMD_ESP_LED,
    SVC_CMD_MOTOR_STOP,
    SVC_CMD_MOTOR_TEST,
    SVC_CMD_VIDEO_CTRL,
    SVC_LED_CODE_TO_NAME,
    SVC_LED_DEFAULT_HZ,
    SVC_LED_DEFAULT_SEC,
    SVC_MOTOR_MAX_PCT,
    SVC_MOTOR_MAX_DSEC,
    SVC_MOTOR_MIN_DSEC,
    SVC_STATUS_ERR,
    SVC_STATUS_OK,
    SVC_STATUS_WARN,
    SVC_VIDEO_CODE_TO_NAME,
    SVC_VIDEO_STATUS,
    TLM_FLAG_ARMED,
    TLM_FLAG_FC_OK,
    TLM_FLAG_VIDEO_OK,
    TLM_FLAG_WATCHDOG,
    ControlPacket,
    PingPacket,
    ProtocolError,
    SequenceTracker,
    ServiceReqPacket,
    ServiceRespPacket,
    TelemetryPacket,
    decode_packet,
)

# Параметры моторов/рамы, запрашиваемые с полётника для предпускового контроля.
MOTOR_PARAM_NAMES = (
    "FRAME_CLASS",
    "FRAME_TYPE",
    "MOT_PWM_TYPE",
    "SERVO1_FUNCTION",
    "SERVO2_FUNCTION",
    "SERVO3_FUNCTION",
    "SERVO4_FUNCTION",
)
# Битовые маски датчиков в SYS_STATUS (MAV_SYS_STATUS_SENSOR_*).
_SENS_GYRO = 1
_SENS_ACCEL = 2
_SENS_MAG = 4
_SENS_BARO = 8
_SENS_AHRS = 2097152
_SENS_PREARM = 268435456

# Максимальный размер входящей UDP-датаграммы.
UDP_MAX_BYTES = 2048
# Порог «газ в минимуме» для разрешения ARM на борту.
ARM_MAX_THROTTLE = 0.05
# Порог свежести heartbeat полётника (с).
FC_HEARTBEAT_STALE_S = 3.0
# Минимальный интервал между повторными командами ARM/MODE (с).
CMD_DEBOUNCE_S = 0.8
# Интервал повторной попытки подключения к порту полётника (с).
FC_RECONNECT_INTERVAL_S = 2.0
# Адрес и порт UDP-индикатора ESP32 при работе через PPP на OPi5.
ESP32_LED_HOST = "192.168.11.1"
ESP32_LED_PORT = 41414
# Маркер отсутствия атрибута port у тестовых заглушек.
_NO_PORT_ATTR = object()


def _is_mav_io_error(exc: BaseException) -> bool:
    """Проверяет, относится ли исключение к потере или ошибке порта полётника."""
    if isinstance(exc, (OSError, EOFError)):
        return True
    try:
        import serial  # Ленивый импорт: pyserial не требуется в автономных тестах.
        if isinstance(exc, serial.SerialException):
            return True
    except ImportError:
        pass
    return False


def read_cpu_temp_c10() -> int:
    """Читает максимальную температуру CPU в десятых долях градуса (355 = 35.5 °C)."""
    best_mc = 0
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            val = int(Path(path).read_text(encoding="utf-8").strip())
            if 0 < val < 150000 and val > best_mc:
                best_mc = val
        except (OSError, ValueError):
            continue
    return int(round(best_mc / 100.0)) if best_mc > 0 else 0


@dataclass
class FcState:
    """Текущее состояние полётника, собранное из входящего MAVLink-потока."""

    last_hb_time: float = 0.0   # Время последнего HEARTBEAT полётника.
    armed: bool = False         # Признак ARM.
    mode_id: int = MODE_STABILIZE  # Текущий режим ArduCopter.
    batt_mv: int = 0            # Напряжение АКБ (мВ).
    batt_ca: int = 0            # Ток АКБ (сА).
    roll_cd: int = 0            # Крен (сантиградусы).
    pitch_cd: int = 0           # Тангаж (сантиградусы).
    yaw_cd: int = 0             # Курс [0..35999] (сантиградусы).
    alt_cm: int = 0             # Относительная высота (см).
    sys_id: int = 1             # MAVLink system_id полётника.
    comp_id: int = 1            # MAVLink component_id полётника.
    sensors_present: int = 0    # Маска установленных датчиков (SYS_STATUS).
    sensors_enabled: int = 0    # Маска включённых датчиков (SYS_STATUS).
    sensors_health: int = 0     # Маска исправных датчиков (SYS_STATUS).
    last_sys_status_time: float = 0.0  # Время свежего SYS_STATUS.
    rc_count: int = 0           # Число видимых каналов пульта.
    rc_rssi: int = 0            # Уровень RSSI приёмника RC.
    rc_ch: tuple[int, ...] = () # Первые 6 каналов пульта (мкс).
    press_abs_hpa: float = 0.0  # Абсолютное давление барометра (гПа).
    params: dict[str, float] = field(default_factory=dict)  # Кэш проверенных параметров рамы/моторов.
    status_texts: list[str] = field(default_factory=list)   # Последние STATUSTEXT полётника.
    last_motor_ack: int | None = None   # Последний COMMAND_ACK для MAV_CMD_DO_MOTOR_TEST.
    last_motor_ack_time: float = 0.0    # Время получения ACK моторного теста.
    servo_raw: tuple[int, int, int, int] = (0, 0, 0, 0)     # Выходы SERVO1..4 (мкс/DShot).

    def is_alive(self, now: float | None = None) -> bool:
        """Возвращает True, если свежий HEARTBEAT полётника был недавно."""
        if self.last_hb_time <= 0.0:
            return False
        cur = time.monotonic() if now is None else now
        return (cur - self.last_hb_time) <= FC_HEARTBEAT_STALE_S

    def clear_live(self, clear_params: bool = False) -> None:
        """Сбрасывает устаревшую телеметрию при отключении или обесточивании полётника."""
        self.armed = False
        self.mode_id = MODE_STABILIZE
        self.batt_mv = 0
        self.batt_ca = 0
        self.roll_cd = 0
        self.pitch_cd = 0
        self.yaw_cd = 0
        self.alt_cm = 0
        self.sensors_present = 0
        self.sensors_enabled = 0
        self.sensors_health = 0
        self.last_sys_status_time = 0.0
        self.rc_count = 0
        self.rc_rssi = 0
        self.rc_ch = ()
        self.press_abs_hpa = 0.0
        self.servo_raw = (0, 0, 0, 0)
        if clear_params:
            self.last_hb_time = 0.0
            self.params.clear()
            self.status_texts.clear()


class DroneAgentCore:
    """Ядро логики бортового агента (отделено от реального порта для юнит-тестов)."""

    def __init__(
        self,
        mavlink_conn: Any | None,
        watchdog_s: float = 0.8,
        on_watchdog: str = "release",
        dry_run: bool = False,
        send_heartbeat: bool = True,
        override_hz: float = 20.0,
        tlm_hz: float = 10.0,
        video_alive_fn: Any = None,
        on_mav_error: Any = None,
        video_ctrl_fn: Any = None,
        esp_led_fn: Any = None,
        esp_led_async_fn: Any = None,
    ) -> None:
        """Проверяет настройки и инициализирует счётчики watchdog и телеметрии."""
        if not (0.2 <= watchdog_s <= 5.0):
            raise ValueError(f"watchdog_s={watchdog_s} вне диапазона [0.2, 5.0]")
        if on_watchdog not in ("release", "neutral", "land"):
            raise ValueError(f"Неизвестный режим on_watchdog={on_watchdog!r}")
        if not (1.0 <= override_hz <= 50.0):
            raise ValueError(f"override_hz={override_hz} вне диапазона [1.0, 50.0]")
        if not (1.0 <= tlm_hz <= 30.0):
            raise ValueError(f"tlm_hz={tlm_hz} вне диапазона [1.0, 30.0]")

        self.mav = mavlink_conn
        self.watchdog_s = float(watchdog_s)
        self.on_watchdog = on_watchdog
        self.dry_run = bool(dry_run)
        self.send_heartbeat = bool(send_heartbeat)
        self.override_period = 1.0 / float(override_hz)
        self.tlm_period = 1.0 / float(tlm_hz)
        self._video_alive_fn = video_alive_fn

        self.fc = FcState()
        self.ctrl_tracker = SequenceTracker()
        self.last_ctrl: ControlPacket | None = None
        self.last_ctrl_time: float = 0.0
        self.watchdog_active: bool = True
        self.watchdog_triggers: int = 0
        self.arm_blocked_count: int = 0
        self.tlm_seq: int = 0

        self._last_override_time: float = 0.0
        self._last_tlm_time: float = 0.0
        self._last_hb_tx: float = 0.0
        self._last_arm_cmd: float = 0.0
        self._last_mode_cmd: float = 0.0
        self._last_mode_requested: int | None = None
        self._land_sent_for_wd: bool = False
        self._start_time: float = time.monotonic()
        self.svc_seq: int = 0
        self._last_diag_poll: float = 0.0
        self.mav_io_errors: int = 0
        self._on_mav_error = on_mav_error
        self._video_ctrl_fn = video_ctrl_fn
        self._esp_led_fn = esp_led_fn
        self._esp_led_async_fn = esp_led_async_fn
        self._fc_was_alive: bool = False

    def set_mavlink(self, mavlink_conn: Any | None) -> None:
        """Привязывает новый MAVLink-канал или сбрасывает оборвавшееся подключение."""
        self.mav = mavlink_conn
        if mavlink_conn is None:
            self._fc_was_alive = False
            self.fc.clear_live(clear_params=True)

    def _handle_mav_io_error(self, exc: BaseException) -> None:
        """Безопасно переводит связь с FC в оффлайн при ошибке порта, не роняя агент."""
        self.mav_io_errors += 1
        old = self.mav
        self.set_mavlink(None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        if callable(self._on_mav_error):
            self._on_mav_error(exc)

    def _send_arm_disarm(self, arm: bool) -> None:
        """Отправляет команду ARM или DISARM (в dry-run ничего не шлёт)."""
        if self.dry_run or self.mav is None:
            return
        from pymavlink import mavutil  # Ленивый импорт для автономных юнит-тестов.
        try:
            self.mav.mav.command_long_send(
                self.fc.sys_id,
                self.fc.comp_id,
                mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                0,
                1.0 if arm else 0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
            )
        except Exception as exc:
            if _is_mav_io_error(exc):
                self._handle_mav_io_error(exc)
            else:
                raise

    def _send_mode(self, mode_id: int) -> None:
        """Отправляет запрос смены режима ArduCopter (в dry-run ничего не шлёт)."""
        if self.dry_run or self.mav is None:
            return
        from pymavlink import mavutil
        try:
            self.mav.mav.set_mode_send(
                self.fc.sys_id,
                mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                int(mode_id),
            )
        except Exception as exc:
            if _is_mav_io_error(exc):
                self._handle_mav_io_error(exc)
            else:
                raise

    def _send_rc_override(self, ch1: int, ch2: int, ch3: int, ch4: int) -> None:
        """Отправляет RC_CHANNELS_OVERRIDE для каналов 1–4 (0 = отпуск канала)."""
        if self.dry_run or self.mav is None:
            return
        try:
            self.mav.mav.rc_channels_override_send(
                self.fc.sys_id,
                self.fc.comp_id,
                int(ch1),
                int(ch2),
                int(ch3),
                int(ch4),
                0,
                0,
                0,
                0,
            )
        except Exception as exc:
            if _is_mav_io_error(exc):
                self._handle_mav_io_error(exc)
            else:
                raise

    def release_rc_override(self) -> None:
        """Полностью отпускает все перехваченные каналы (приоритет живому ELRS)."""
        self._send_rc_override(0, 0, 0, 0)

    def _send_gcs_heartbeat(self) -> None:
        """Отправляет HEARTBEAT на полётник (нужен для FS_GCS_ENABLE=5)."""
        if self.dry_run or not self.send_heartbeat or self.mav is None:
            return
        from pymavlink import mavutil
        try:
            self.mav.mav.heartbeat_send(
                mavutil.mavlink.MAV_TYPE_GCS,
                mavutil.mavlink.MAV_AUTOPILOT_INVALID,
                0,
                0,
                mavutil.mavlink.MAV_STATE_ACTIVE,
            )
        except Exception as exc:
            if _is_mav_io_error(exc):
                self._handle_mav_io_error(exc)
            else:
                raise

    def _request_diag_snapshot(self, request_all_params: bool = False, now: float | None = None) -> None:
        """Запрашивает у полётника статусы датчиков и недостающие параметры моторов."""
        if self.mav is None or not self.fc.is_alive(now):
            return
        from pymavlink import mavutil
        try:
            for msg_id in (1, 29, 30, 36, 65):
                self.mav.mav.command_long_send(
                    self.fc.sys_id,
                    self.fc.comp_id,
                    mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                    0,
                    float(msg_id),
                    0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
                )
            for pname in MOTOR_PARAM_NAMES:
                if request_all_params or pname not in self.fc.params:
                    self.mav.mav.param_request_read_send(
                        self.fc.sys_id,
                        self.fc.comp_id,
                        pname.encode("ascii"),
                        -1,
                    )
        except Exception as exc:
            if _is_mav_io_error(exc):
                self._handle_mav_io_error(exc)
            else:
                raise

    def _send_motor_test_cmd(self, motor: int, throttle_pct: int, duration_s: float, count: int = 1) -> None:
        """Отправляет MAV_CMD_DO_MOTOR_TEST (строго при DISARM и не в dry-run)."""
        if self.dry_run or self.mav is None:
            return
        from pymavlink import mavutil
        try:
            self.mav.mav.command_long_send(
                self.fc.sys_id,
                self.fc.comp_id,
                mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST,
                0,
                float(motor),
                float(mavutil.mavlink.MOTOR_TEST_THROTTLE_PERCENT),
                float(throttle_pct),
                float(duration_s),
                float(count),
                0.0,
                0.0,
            )
        except Exception as exc:
            if _is_mav_io_error(exc):
                self._handle_mav_io_error(exc)
            else:
                raise

    def drain_mavlink(self, now: float | None = None) -> None:
        """Вычитывает все свежие сообщения от полётника и обновляет FcState."""
        cur = time.monotonic() if now is None else now
        if self.mav is None:
            return
        while True:
            try:
                msg = self.mav.recv_match(blocking=False)
            except Exception as exc:
                if _is_mav_io_error(exc):
                    self._handle_mav_io_error(exc)
                    return
                raise
            if getattr(self.mav, "port", _NO_PORT_ATTR) is None:
                self._handle_mav_io_error(EOFError("Порт полётника закрылся"))
                return
            if msg is None:
                break
            from pymavlink import mavutil
            mtype = msg.get_type()
            if mtype == "HEARTBEAT":
                # Игнорируем собственный heartbeat / другие GCS.
                if msg.type in (mavutil.mavlink.MAV_TYPE_GCS, mavutil.mavlink.MAV_TYPE_ONBOARD_CONTROLLER):
                    continue
                self.fc.sys_id = int(msg.get_srcSystem()) or 1
                self.fc.comp_id = int(msg.get_srcComponent()) or 1
                self.fc.last_hb_time = cur
                self._fc_was_alive = True
                self.fc.armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                self.fc.mode_id = int(msg.custom_mode)
            elif mtype == "SYS_STATUS":
                self.fc.batt_mv = max(0, min(65535, int(msg.voltage_battery)))
                self.fc.batt_ca = max(-32768, min(32767, int(msg.current_battery)))
                self.fc.sensors_present = int(msg.onboard_control_sensors_present)
                self.fc.sensors_enabled = int(msg.onboard_control_sensors_enabled)
                self.fc.sensors_health = int(msg.onboard_control_sensors_health)
                self.fc.last_sys_status_time = cur
            elif mtype == "ATTITUDE":
                self.fc.roll_cd = max(-18000, min(18000, int(round(math.degrees(msg.roll) * 100.0))))
                self.fc.pitch_cd = max(-18000, min(18000, int(round(math.degrees(msg.pitch) * 100.0))))
                yaw_deg = math.degrees(msg.yaw) % 360.0
                self.fc.yaw_cd = max(0, min(35999, int(round(yaw_deg * 100.0))))
            elif mtype == "SCALED_PRESSURE":
                self.fc.press_abs_hpa = float(getattr(msg, "press_abs", 0.0))
            elif mtype == "RC_CHANNELS":
                self.fc.rc_count = int(getattr(msg, "chancount", 0))
                self.fc.rc_rssi = int(getattr(msg, "rssi", 0))
                self.fc.rc_ch = tuple(
                    int(getattr(msg, f"chan{idx}_raw", 0)) for idx in range(1, 7)
                )
            elif mtype == "SERVO_OUTPUT_RAW":
                self.fc.servo_raw = (
                    int(getattr(msg, "servo1_raw", 0)),
                    int(getattr(msg, "servo2_raw", 0)),
                    int(getattr(msg, "servo3_raw", 0)),
                    int(getattr(msg, "servo4_raw", 0)),
                )
            elif mtype == "PARAM_VALUE":
                pid = str(getattr(msg, "param_id", "")).rstrip("\x00")
                if pid in MOTOR_PARAM_NAMES:
                    self.fc.params[pid] = float(msg.param_value)
            elif mtype == "STATUSTEXT":
                txt = str(getattr(msg, "text", "")).rstrip("\x00").strip()
                if txt and (not self.fc.status_texts or self.fc.status_texts[-1] != txt):
                    self.fc.status_texts.append(txt)
                    if len(self.fc.status_texts) > 6:
                        self.fc.status_texts.pop(0)
            elif mtype == "COMMAND_ACK":
                if int(getattr(msg, "command", 0)) == mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST:
                    self.fc.last_motor_ack = int(getattr(msg, "result", -1))
                    self.fc.last_motor_ack_time = cur
            elif mtype == "GLOBAL_POSITION_INT":
                self.fc.alt_cm = int(round(msg.relative_alt / 10.0))
            elif mtype == "VFR_HUD" and self.fc.alt_cm == 0:
                self.fc.alt_cm = int(round(float(msg.alt) * 100.0))

        # Если полётник обесточили на постоянном UART4 — очищаем устаревшие значения.
        if self._fc_was_alive and not self.fc.is_alive(cur):
            self._fc_was_alive = False
            self.fc.clear_live(clear_params=False)

    def handle_control(self, pkt: ControlPacket, now: float | None = None) -> bool:
        """Обрабатывает свежий ControlPacket с поддержкой горячего переподключения пульта."""
        cur = time.monotonic() if now is None else now
        # В DISARM разрешаем моментальное переподключение нового пульта; в ARMED — только после таймаута watchdog.
        allow_restart = (not self.fc.armed) or self.watchdog_active or (
            self.last_ctrl_time > 0.0 and (cur - self.last_ctrl_time) >= self.watchdog_s
        )
        accepted, reset_happened = self.ctrl_tracker.update_resync(
            pkt.seq, now=cur, allow_restart=allow_restart
        )
        if not accepted:
            return False
        if reset_happened:
            # Сбрасываем кэш запрошенного режима, чтобы новая сессия пульта сразу действовала.
            self._last_mode_requested = None

        self.last_ctrl = pkt
        self.last_ctrl_time = cur
        if self.watchdog_active:
            self.watchdog_active = False
            self._land_sent_for_wd = False

        # ESTOP всегда имеет высший приоритет.
        if pkt.flags & CTRL_FLAG_ESTOP:
            self._send_rc_override(1500, 1500, 1000, 1500)
            self._send_arm_disarm(False)
            self._last_arm_cmd = cur
            return True

        # Запрос смены режима — только при изменении и с защитой от дребезга.
        if (
            pkt.mode_id != self._last_mode_requested
            and pkt.mode_id != self.fc.mode_id
            and (cur - self._last_mode_cmd) >= CMD_DEBOUNCE_S
        ):
            self._send_mode(pkt.mode_id)
            self._last_mode_requested = pkt.mode_id
            self._last_mode_cmd = cur
        elif pkt.mode_id == self.fc.mode_id:
            self._last_mode_requested = pkt.mode_id

        # Запросы DISARM и ARM с защитой по газу и интервалу повтора.
        if pkt.flags & CTRL_FLAG_DISARM_REQ:
            if self.fc.armed and (cur - self._last_arm_cmd) >= CMD_DEBOUNCE_S:
                self._send_arm_disarm(False)
                self._last_arm_cmd = cur
        elif pkt.flags & CTRL_FLAG_ARM_REQ:
            if pkt.throttle > ARM_MAX_THROTTLE:
                self.arm_blocked_count += 1
            elif not self.fc.armed and (cur - self._last_arm_cmd) >= CMD_DEBOUNCE_S:
                self._send_arm_disarm(True)
                self._last_arm_cmd = cur

        return True

    def tick(self, now: float | None = None) -> None:
        """Выполняет периодический такт: heartbeat, watchdog и отправку RC override."""
        cur = time.monotonic() if now is None else now

        if (cur - self._last_hb_tx) >= 1.0:
            self._last_hb_tx = cur
            self._send_gcs_heartbeat()

        stale = (self.last_ctrl is None) or ((cur - self.last_ctrl_time) > self.watchdog_s)
        if self.fc.is_alive(cur) and (cur - self._last_diag_poll) >= 2.0:
            missing = any(name not in self.fc.params for name in MOTOR_PARAM_NAMES)
            sys_stale = (self.fc.last_sys_status_time <= 0.0) or ((cur - self.fc.last_sys_status_time) >= 2.5)
            if missing or sys_stale:
                self._last_diag_poll = cur
                self._request_diag_snapshot(request_all_params=False, now=cur)

        if stale:
            if not self.watchdog_active:
                self.watchdog_active = True
                self.watchdog_triggers += 1
                self._land_sent_for_wd = False
                # Сразу отрабатываем безопасную реакцию на обрыв.
                if self.on_watchdog == "neutral":
                    self._send_rc_override(1500, 1500, 1000, 1500)
                elif self.on_watchdog == "land" and self.fc.armed and not self._land_sent_for_wd:
                    self._send_mode(MODE_LAND)
                    self._land_sent_for_wd = True
                    self.release_rc_override()
                else:
                    self.release_rc_override()
            return

        if (cur - self._last_override_time) >= self.override_period and self.last_ctrl is not None:
            self._last_override_time = cur
            ch1, ch2, ch3, ch4 = self.last_ctrl.to_rc_channels()
            self._send_rc_override(ch1, ch2, ch3, ch4)

    def should_send_telemetry(self, now: float | None = None) -> bool:
        """Возвращает True, если пора отправить очередной TelemetryPacket."""
        cur = time.monotonic() if now is None else now
        if (cur - self._last_tlm_time) >= self.tlm_period:
            self._last_tlm_time = cur
            return True
        return False

    def build_telemetry(self, now: float | None = None) -> TelemetryPacket:
        """Формирует компактный TelemetryPacket для отправки пилоту."""
        cur = time.monotonic() if now is None else now
        self.tlm_seq = (self.tlm_seq + 1) & 0xFFFFFFFF
        flags = 0
        if self.fc.armed:
            flags |= TLM_FLAG_ARMED
        if self.watchdog_active:
            flags |= TLM_FLAG_WATCHDOG
        if self.fc.is_alive(cur):
            flags |= TLM_FLAG_FC_OK
        if callable(self._video_alive_fn) and self._video_alive_fn():
            flags |= TLM_FLAG_VIDEO_OK

        rx_age_ms = 65535 if self.last_ctrl is None else max(0, min(65535, int((cur - self.last_ctrl_time) * 1000.0)))
        echo_seq = 0 if self.last_ctrl is None else self.last_ctrl.seq
        echo_ts_ms = 0 if self.last_ctrl is None else self.last_ctrl.ts_mono_ms
        return TelemetryPacket(
            seq=self.tlm_seq,
            echo_seq=echo_seq,
            echo_ts_ms=echo_ts_ms,
            uptime_ms=max(0, int((cur - self._start_time) * 1000.0)) & 0xFFFFFFFF,
            batt_mv=self.fc.batt_mv,
            batt_ca=self.fc.batt_ca,
            roll_cd=self.fc.roll_cd,
            pitch_cd=self.fc.pitch_cd,
            yaw_cd=self.fc.yaw_cd,
            alt_cm=self.fc.alt_cm,
            mode_id=self.fc.mode_id,
            flags=flags,
            opi_temp_c10=read_cpu_temp_c10(),
            rx_age_ms=rx_age_ms,
            rx_loss_pct=self.ctrl_tracker.loss_percent(),
        )

    def _sensor_status(self, bit: int, has_sys: bool) -> str:
        """Возвращает короткий статус датчика по битовой маске SYS_STATUS."""
        if not has_sys:
            return "na"
        present = bool(self.fc.sensors_present & bit)
        enabled = bool(self.fc.sensors_enabled & bit)
        health = bool(self.fc.sensors_health & bit)
        if present and enabled and health:
            return "ok"
        if present and enabled:
            return "err"
        if present:
            return "warn"
        return "na"

    def build_diag_snapshot(self, now: float | None = None) -> tuple[int, dict[str, Any]]:
        """Собирает компактную сводку состояния датчиков и оборудования (<= 960 Б JSON)."""
        cur = time.monotonic() if now is None else now
        fc_alive = self.fc.is_alive(cur)
        has_sys = fc_alive and self.fc.last_sys_status_time > 0.0 and (cur - self.fc.last_sys_status_time) <= 8.0
        sens = {
            "gyro": self._sensor_status(_SENS_GYRO, has_sys),
            "acc": self._sensor_status(_SENS_ACCEL, has_sys),
            "mag": self._sensor_status(_SENS_MAG, has_sys),
            "baro": self._sensor_status(_SENS_BARO, has_sys),
            "ahrs": self._sensor_status(_SENS_AHRS, has_sys),
            "prearm": self._sensor_status(_SENS_PREARM, has_sys),
        }
        cam_ok = bool(glob.glob("/dev/video*"))
        note = ""
        for item in reversed(self.fc.status_texts):
            if "prearm" in item.lower() or "motor" in item.lower():
                note = item[:110]
                break
        if not note and self.fc.status_texts:
            note = self.fc.status_texts[-1][:110]
        if not fc_alive and not note:
            note = "Нет связи с полётником (HEARTBEAT)"

        frame = {
            "cls": int(self.fc.params["FRAME_CLASS"]) if "FRAME_CLASS" in self.fc.params else None,
            "type": int(self.fc.params["FRAME_TYPE"]) if "FRAME_TYPE" in self.fc.params else None,
            "pwm": int(self.fc.params["MOT_PWM_TYPE"]) if "MOT_PWM_TYPE" in self.fc.params else None,
            "srv": [int(self.fc.params[f"SERVO{i}_FUNCTION"]) for i in range(1, 5)]
            if all(f"SERVO{i}_FUNCTION" in self.fc.params for i in range(1, 5))
            else None,
        }
        data: dict[str, Any] = {
            "fc": {
                "ok": fc_alive,
                "arm": self.fc.armed,
                "mode": MODE_NAMES.get(self.fc.mode_id, str(self.fc.mode_id)),
                "v": round(self.fc.batt_mv / 1000.0, 2),
                "a": round(self.fc.batt_ca / 100.0, 2),
                "hpa": round(self.fc.press_abs_hpa, 1),
            },
            "opi": {
                "t": round(read_cpu_temp_c10() / 10.0, 1),
                "cam": cam_ok,
            },
            "sens": sens,
            "rc": {
                "n": self.fc.rc_count,
                "rssi": self.fc.rc_rssi,
                "ch": list(self.fc.rc_ch[:4]),
            },
            "frame": frame,
            "srv_raw": list(self.fc.servo_raw),
            "note": note,
        }
        if not fc_alive:
            status = SVC_STATUS_ERR
        elif any(sens[k] == "err" for k in ("gyro", "acc", "baro", "ahrs", "prearm")):
            status = SVC_STATUS_ERR
        elif not has_sys or any(sens[k] != "ok" for k in ("gyro", "acc", "baro", "ahrs")):
            status = SVC_STATUS_WARN
        else:
            status = SVC_STATUS_OK
        return status, data

    def handle_service_req(
        self,
        pkt: ServiceReqPacket,
        now: float | None = None,
        peer_addr: tuple[str, int] | None = None,
    ) -> ServiceRespPacket | None:
        """Обрабатывает сервисную команду (датчики, моторы, видеопоток, светофор ESP32)."""
        cur = time.monotonic() if now is None else now
        self.svc_seq = (self.svc_seq + 1) & 0xFFFFFFFF

        if pkt.cmd == SVC_CMD_DIAG_SENSORS:
            self._request_diag_snapshot(request_all_params=True, now=cur)
            status, data = self.build_diag_snapshot(cur)
            return ServiceRespPacket(seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=status, data=data)

        if pkt.cmd == SVC_CMD_VIDEO_CTRL:
            prof = "status" if pkt.arg1 == SVC_VIDEO_STATUS else SVC_VIDEO_CODE_TO_NAME.get(pkt.arg1, "")
            if not prof:
                return ServiceRespPacket(
                    seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_ERR,
                    data={"msg": f"Неизвестный профиль видео arg1={pkt.arg1}"},
                )
            if not callable(self._video_ctrl_fn):
                return ServiceRespPacket(
                    seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_WARN,
                    data={"profile": "off", "running": False, "msg": "Менеджер видео не подключён"},
                )
            peer_host = peer_addr[0] if peer_addr else ""
            status, data = self._video_ctrl_fn(prof, peer_host, bool(pkt.arg2))
            return ServiceRespPacket(seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=status, data=data)

        if pkt.cmd == SVC_CMD_ESP_LED:
            mode = SVC_LED_CODE_TO_NAME.get(pkt.arg1, "")
            if not mode:
                return ServiceRespPacket(
                    seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_ERR,
                    data={"msg": f"Неизвестный режим светофора arg1={pkt.arg1}"},
                )
            if mode == "off":
                return ServiceRespPacket(
                    seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_OK,
                    data={"mode": "off", "msg": "Светофор ESP32: режим сброшен"},
                )
            dur = int(pkt.arg2) if pkt.arg2 > 0 else SVC_LED_DEFAULT_SEC
            hz = int(pkt.arg3) if pkt.arg3 > 0 else SVC_LED_DEFAULT_HZ
            if callable(self._esp_led_async_fn) and peer_addr is not None:
                self._esp_led_async_fn(peer_addr, pkt.seq, self.svc_seq, mode, dur, hz)
                return None
            if callable(self._esp_led_fn):
                status, data = self._esp_led_fn(mode, dur, hz)
                return ServiceRespPacket(seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=status, data=data)
            return ServiceRespPacket(
                seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_WARN,
                data={"mode": mode, "msg": "Контроллер светофора ESP32 не подключён"},
            )

        if pkt.cmd == SVC_CMD_MOTOR_STOP:
            if self.dry_run:
                return ServiceRespPacket(
                    seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_WARN,
                    data={"msg": "dry-run: стоп проигнорирован (реальных команд не было)"},
                )
            if self.fc.is_alive(cur):
                self._send_motor_test_cmd(1, 0, 0.0, count=4)
            return ServiceRespPacket(
                seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_OK,
                data={"msg": "Отправлена команда остановки всех моторов"},
            )

        if pkt.cmd != SVC_CMD_MOTOR_TEST:
            return ServiceRespPacket(
                seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_ERR,
                data={"msg": f"Неизвестная сервисная команда cmd={pkt.cmd}"},
            )

        # SVC_CMD_MOTOR_TEST с жёсткой бортовой блокировкой.
        motor = max(1, min(4, int(pkt.arg1)))
        pct = max(1, min(SVC_MOTOR_MAX_PCT, int(pkt.arg2)))
        dsec = max(SVC_MOTOR_MIN_DSEC, min(SVC_MOTOR_MAX_DSEC, int(pkt.arg3)))
        dur_s = dsec / 10.0

        def err_resp(msg: str, status: int = SVC_STATUS_ERR) -> ServiceRespPacket:
            return ServiceRespPacket(
                seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=status,
                data={"motor": motor, "msg": msg},
            )

        if self.dry_run:
            return err_resp("Отказ: агент в режиме --dry-run")
        if not self.fc.is_alive(cur):
            return err_resp("Отказ: нет связи с полётником (HEARTBEAT)")
        if self.fc.armed:
            return err_resp("Отказ: полётник ARMED! Тест моторов разрешён только в DISARM")
        if self.last_ctrl is not None and self.last_ctrl.throttle > ARM_MAX_THROTTLE:
            return err_resp("Отказ: газ с пульта > 5%, сбросьте газ в ноль")

        missing = [p for p in MOTOR_PARAM_NAMES if p not in self.fc.params]
        if missing:
            self._request_diag_snapshot(request_all_params=True, now=cur)
            return err_resp(
                f"Ожидание параметров FC ({len(missing)} шт.) — повторите нажатие через 1 с",
                status=SVC_STATUS_WARN,
            )

        fc_cls = int(self.fc.params["FRAME_CLASS"])
        srv_funcs = [int(self.fc.params[f"SERVO{i}_FUNCTION"]) for i in range(1, 5)]
        if fc_cls != 1 or srv_funcs != [33, 34, 35, 36]:
            return err_resp(f"Отказ: неожиданные параметры рамы cls={fc_cls} srv={srv_funcs}")

        self._send_motor_test_cmd(motor, pct, dur_s, count=1)
        return ServiceRespPacket(
            seq=self.svc_seq, req_seq=pkt.seq, cmd=pkt.cmd, status=SVC_STATUS_OK,
            data={"motor": motor, "pct": pct, "dur": dur_s, "msg": f"Мотор M{motor}: {pct}% на {dur_s:.1f} с"},
        )


def run_selftest() -> int:
    """Быстрая локальная самопроверка ядра агента без полётника."""

    class _DummyMav:
        def __init__(self) -> None:
            self.overrides: list[tuple[int, ...]] = []
            self.commands: list[tuple[Any, ...]] = []
            self.mav = self

        def rc_channels_override_send(self, _sys: int, _comp: int, *ch: int) -> None:
            self.overrides.append(tuple(ch))

        def command_long_send(self, *args: Any) -> None:
            self.commands.append(tuple(args))

        def param_request_read_send(self, *args: Any) -> None:
            pass

        def set_mode_send(self, *args: Any) -> None:
            pass

        def heartbeat_send(self, *args: Any) -> None:
            pass

        def recv_match(self, blocking: bool = False) -> None:
            del blocking
            return None

    dummy = _DummyMav()
    core = DroneAgentCore(dummy, watchdog_s=0.5, on_watchdog="release")
    now = time.monotonic()
    pkt = ControlPacket(seq=1, ts_mono_ms=10, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.2)
    assert core.handle_control(pkt, now=now) is True
    core.tick(now=now + 0.06)
    assert dummy.overrides[-1][:4] == (1500, 1500, 1200, 1500)
    core.tick(now=now + 0.7)
    assert core.watchdog_active is True
    assert dummy.overrides[-1][:4] == (0, 0, 0, 0)
    # Проверка диагностики и безопасной блокировки моторного теста.
    core.fc.last_hb_time = now + 0.7
    core.fc.last_sys_status_time = now + 0.7
    core.fc.sensors_present = core.fc.sensors_enabled = core.fc.sensors_health = (_SENS_GYRO | _SENS_ACCEL | _SENS_BARO | _SENS_AHRS)
    diag = core.handle_service_req(ServiceReqPacket(seq=1, ts_mono_ms=20, cmd=SVC_CMD_DIAG_SENSORS), now=now + 0.7)
    assert diag.status == SVC_STATUS_OK and diag.data["sens"]["gyro"] == "ok"
    m_req = ServiceReqPacket(seq=2, ts_mono_ms=21, cmd=SVC_CMD_MOTOR_TEST, arg1=1, arg2=5, arg3=20)
    assert core.handle_service_req(m_req, now=now + 0.7).status == SVC_STATUS_ERR   # Газ 0.2 > 0.05 -> отказ.
    core.last_ctrl = ControlPacket(seq=2, ts_mono_ms=22, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0)
    assert core.handle_service_req(m_req, now=now + 0.7).status == SVC_STATUS_WARN  # Параметры ещё не загружены.
    core.fc.params.update({"FRAME_CLASS": 1.0, "FRAME_TYPE": 12.0, "MOT_PWM_TYPE": 5.0,
                           "SERVO1_FUNCTION": 33.0, "SERVO2_FUNCTION": 34.0, "SERVO3_FUNCTION": 35.0, "SERVO4_FUNCTION": 36.0})
    assert core.handle_service_req(m_req, now=now + 0.7).status == SVC_STATUS_OK
    assert dummy.commands[-1][2] == 209  # MAV_CMD_DO_MOTOR_TEST
    print("SELFTEST_OK")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки бортового агента."""
    parser = argparse.ArgumentParser(description="Бортовой агент UDP(WireGuard) ↔ MAVLink2")
    parser.add_argument("--fc", default="/dev/ttyS4", help="Порт или URI полётника (например tcp:127.0.0.1:5762)")
    parser.add_argument("--baud", type=int, default=57600, help="Скорость UART для полётника")
    parser.add_argument("--listen-host", default="0.0.0.0", help="IP прослушивания UDP")
    parser.add_argument("--listen-port", type=int, default=14600, help="UDP-порт приёма команд управления")
    parser.add_argument("--pilot-host", default=None, help="Явный IP пилота для телеметрии (по умолчанию — адрес отправителя)")
    parser.add_argument("--pilot-port", type=int, default=None, help="Явный UDP-порт пилота для телеметрии")
    parser.add_argument("--watchdog", type=float, default=0.8, help="Таймаут потери управления (с)")
    parser.add_argument("--on-watchdog", choices=("release", "neutral", "land"), default="release", help="Реакция на обрыв")
    parser.add_argument("--tlm-hz", type=float, default=10.0, help="Частота телеметрии (Гц)")
    parser.add_argument("--override-hz", type=float, default=20.0, help="Частота отправки RC override (Гц)")
    parser.add_argument("--no-heartbeat", action="store_true", help="Не отправлять HEARTBEAT полётнику")
    parser.add_argument("--sysid", type=int, default=255, help="MAVLink source_system (должен совпадать с MAV_GCS_SYSID=255)")
    parser.add_argument("--dry-run", action="store_true", help="Только телеметрия, без команд полётнику")
    parser.add_argument("--video-device", default="/dev/video0", help="Устройство камеры V4L2 на борту")
    parser.add_argument("--video-port", type=int, default=14610, help="UDP-порт видеопотока")
    parser.add_argument("--video-profile", choices=("off", "ppp", "lte", "hd"), default="off", help="Стартовый профиль видео")
    parser.add_argument("--video-host", default=None, help="Явный IP получателя видео (по умолчанию — IP пилота)")
    parser.add_argument("--video-input-format", default="yuyv422", help="Формат захвата камеры (yuyv422/mjpeg)")
    parser.add_argument("--video-test-pattern", action="store_true", help="Тестовая картинка video_tx без камеры")
    parser.add_argument("--esp-host", default=ESP32_LED_HOST, help="IP ESP32 для команд светофора")
    parser.add_argument("--esp-port", type=int, default=ESP32_LED_PORT, help="UDP-порт светофора ESP32")
    parser.add_argument("--selftest", action="store_true", help="Локальная самопроверка без железа")
    return parser.parse_args(argv)


class VideoTxManager:
    """Управляет изолированным дочерним процессом `remote/video_tx.py`."""

    def __init__(
        self,
        device: str = "/dev/video0",
        video_port: int = 14610,
        input_format: str = "yuyv422",
        default_test_pattern: bool = False,
        fixed_host: str | None = None,
        popen_fn: Any = None,
    ) -> None:
        self.device = str(device)
        self.video_port = int(video_port)
        self.input_format = str(input_format)
        self.default_test_pattern = bool(default_test_pattern)
        self.fixed_host = str(fixed_host).strip() if fixed_host else None
        self._popen_fn = popen_fn or subprocess.Popen

        self.profile: str = "off"
        self.target_host: str = self.fixed_host or ""
        self.test_pattern: bool = False
        self._proc: Any | None = None
        self._last_exit_code: int | None = None

    def is_running(self) -> bool:
        """Проверяет, жив ли дочерний процесс видеопередачи."""
        if self._proc is None:
            return False
        rc = self._proc.poll()
        if rc is not None:
            self._last_exit_code = int(rc)
            self._proc = None
            self.profile = "off"
            return False
        return True

    def status_dict(self) -> dict[str, Any]:
        """Возвращает компактный статус видеопроцесса для сервисного ответа."""
        running = self.is_running()
        return {
            "profile": self.profile,
            "running": running,
            "pid": getattr(self._proc, "pid", None) if running and self._proc is not None else None,
            "host": self.target_host,
            "port": self.video_port,
            "cam": Path(self.device).exists(),
            "rc": self._last_exit_code,
            "test": self.test_pattern,
        }

    def stop(self) -> dict[str, Any]:
        """Корректно завершает дочерний процесс video_tx."""
        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        self._proc.wait(timeout=1.0)
            except Exception:
                pass
            self._proc = None
        self.profile = "off"
        self.test_pattern = False
        data = self.status_dict()
        data["msg"] = "Видеопоток выключен"
        return data

    def handle_command(self, profile: str, peer_host: str, test_pattern: bool = False) -> tuple[int, dict[str, Any]]:
        """Обрабатывает запрос статуса, остановки или запуска нужного профиля видео."""
        if profile == "status":
            st = self.status_dict()
            state_txt = "работает" if st["running"] else "остановлено"
            st["msg"] = f"Видео: {st['profile']} ({state_txt})"
            return SVC_STATUS_OK, st
        if profile == "off":
            return SVC_STATUS_OK, self.stop()
        if profile not in ("ppp", "lte", "hd"):
            return SVC_STATUS_ERR, {"msg": f"Неизвестный видеопрофиль: {profile}", **self.status_dict()}

        dest_host = self.fixed_host or str(peer_host or "").strip()
        if not dest_host:
            return SVC_STATUS_ERR, {"msg": "Неизвестен IP получателя видеопотока", **self.status_dict()}

        use_test = bool(test_pattern or self.default_test_pattern)
        if not use_test and not Path(self.device).exists():
            self.stop()
            return SVC_STATUS_ERR, {"msg": f"Видеоустройство {self.device} не найдено", **self.status_dict()}

        if self.is_running() and self.profile == profile and self.target_host == dest_host and self.test_pattern == use_test:
            st = self.status_dict()
            st["msg"] = f"Видео уже работает: {profile} → {dest_host}:{self.video_port}"
            return SVC_STATUS_OK, st

        self.stop()
        script_path = Path(__file__).with_name("video_tx.py")
        cmd = [
            sys.executable,
            "-B",
            str(script_path),
            "--device", self.device,
            "--host", dest_host,
            "--port", str(self.video_port),
            "--profile", profile,
            "--input-format", self.input_format,
        ]
        if use_test:
            cmd.append("--test-pattern")

        try:
            self._proc = self._popen_fn(
                cmd,
                cwd=str(Path(__file__).resolve().parent.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._proc = None
            return SVC_STATUS_ERR, {"msg": f"Не удалось запустить video_tx: {exc}", **self.status_dict()}

        self.profile = profile
        self.target_host = dest_host
        self.test_pattern = use_test
        self._last_exit_code = None
        st = self.status_dict()
        if not st["running"]:
            return SVC_STATUS_ERR, {"msg": f"video_tx сразу завершился (код {st['rc']})", **st}
        st["msg"] = f"Запущено видео {profile} → {dest_host}:{self.video_port}"
        return SVC_STATUS_OK, st

    def retarget_if_needed(self, peer_host: str) -> None:
        """Перенаправляет активный видеопоток на новый IP пилота после переподключения."""
        if self.fixed_host or not self.is_running():
            return
        clean = str(peer_host or "").strip()
        if clean and clean != self.target_host:
            self.handle_command(self.profile, clean, test_pattern=self.test_pattern)


class EspLedController:
    """Асинхронная отправка команд светофора ESP32 (192.168.11.1:41414) без блокировки агента."""

    def __init__(
        self,
        host: str = ESP32_LED_HOST,
        port: int = ESP32_LED_PORT,
        timeout_s: float = 2.6,
        send_udp_fn: Any = None,
    ) -> None:
        self.host = str(host)
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self._send_udp_fn = send_udp_fn
        self._lock = threading.Lock()
        self._ready: deque[tuple[tuple[str, int], ServiceRespPacket]] = deque()
        self._io_sem = threading.Semaphore(1)

    @staticmethod
    def build_command(mode: str, duration_s: int, freq_hz: int) -> str | None:
        """Формирует строковую команду для прошивки `onboard/esp_wifi/src/main.c`."""
        if mode == "off":
            return None
        if mode == "test":
            return "test"
        if mode in ("green", "yellow", "blue", "red"):
            dur = max(1, min(30, int(duration_s)))
            hz = max(1, min(10, int(freq_hz)))
            return f"msg {mode} {dur} {hz}"
        raise ValueError(f"Неизвестный режим светофора: {mode}")

    def _default_udp_exchange(self, command: str) -> str:
        """Отправляет UDP-команду на ESP32 и ждёт подтверждение."""
        wait_s = max(self.timeout_s, 3.2) if command == "test" else self.timeout_s
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(wait_s)
            udp.sendto(command.encode("ascii"), (self.host, self.port))
            reply, peer = udp.recvfrom(64)
        if peer[0] != self.host:
            raise OSError(f"Неожиданный отправитель ответа {peer[0]} вместо {self.host}")
        return reply.decode("ascii", errors="replace").strip()

    def send_sync(self, mode: str, duration_s: int, freq_hz: int) -> tuple[int, dict[str, Any]]:
        """Синхронно отправляет команду на ESP32 и проверяет ответ."""
        cmd_str = self.build_command(mode, duration_s, freq_hz)
        if cmd_str is None:
            return SVC_STATUS_OK, {"mode": "off", "msg": "Светофор ESP32: режим сброшен"}
        try:
            reply = (
                self._send_udp_fn(cmd_str)
                if callable(self._send_udp_fn)
                else self._default_udp_exchange(cmd_str)
            )
        except OSError as exc:
            return SVC_STATUS_ERR, {"mode": mode, "cmd": cmd_str, "msg": f"ESP32 не ответила: {exc}"}

        reply_clean = str(reply).strip()
        if cmd_str == "test":
            # В прошивке ESP32 команда `test` возвращает `OK ...` после прогона 4 цветов.
            ok = reply_clean.startswith("OK") and not reply_clean.startswith("ERR")
        else:
            ok = reply_clean == f"OK {cmd_str}"
        if not ok:
            return SVC_STATUS_ERR, {"mode": mode, "cmd": cmd_str, "msg": f"ESP32 ответила: {reply_clean}"}
        return SVC_STATUS_OK, {"mode": mode, "cmd": cmd_str, "msg": f"ESP32 подтвердила: {cmd_str}"}

    def submit_async(
        self,
        peer_addr: tuple[str, int],
        req_seq: int,
        svc_seq: int,
        mode: str,
        duration_s: int,
        freq_hz: int,
    ) -> None:
        """Запускает отправку на ESP32 в фоновом потоке, чтобы не тормозить цикл RC override."""
        if not self._io_sem.acquire(blocking=False):
            with self._lock:
                self._ready.append(
                    (
                        peer_addr,
                        ServiceRespPacket(
                            seq=svc_seq, req_seq=req_seq, cmd=SVC_CMD_ESP_LED, status=SVC_STATUS_WARN,
                            data={"mode": mode, "msg": "ESP32 ещё выполняет предыдущую команду светофора"},
                        ),
                    )
                )
            return

        def _worker() -> None:
            try:
                status, data = self.send_sync(mode, duration_s, freq_hz)
                resp = ServiceRespPacket(
                    seq=svc_seq, req_seq=req_seq, cmd=SVC_CMD_ESP_LED, status=status, data=data
                )
            finally:
                self._io_sem.release()
            with self._lock:
                self._ready.append((peer_addr, resp))

        threading.Thread(target=_worker, daemon=True).start()

    def pop_ready(self) -> list[tuple[tuple[str, int], ServiceRespPacket]]:
        """Забирает готовые сервисные ответы светофора для отправки пилоту."""
        with self._lock:
            items = list(self._ready)
            self._ready.clear()
        return items


class MavlinkAutoConnector:
    """Управляет неблокирующим подключением и автопереподключением к порту FC."""

    def __init__(
        self,
        fc_uri: str,
        baud: int = 57600,
        sysid: int = 255,
        retry_interval_s: float = FC_RECONNECT_INTERVAL_S,
        connect_fn: Any = None,
    ) -> None:
        self.fc_uri = str(fc_uri or "").strip()
        self.baud = int(baud)
        self.sysid = int(sysid)
        self.retry_interval_s = float(retry_interval_s)
        self._connect_fn = connect_fn
        self._next_try_at: float = 0.0
        self._reported_down: bool = False

    def enabled(self) -> bool:
        """Возвращает True, если порт полётника задан (не пусто и не 'none')."""
        return bool(self.fc_uri) and self.fc_uri.lower() != "none"

    def schedule_retry(self, now: float | None = None) -> None:
        """Планирует следующую попытку открытия порта через retry_interval_s."""
        cur = time.monotonic() if now is None else now
        self._next_try_at = cur + self.retry_interval_s
        self._reported_down = True

    def maybe_connect(self, core: DroneAgentCore, now: float | None = None) -> bool:
        """При отсутствии активного канала пытается открыть порт FC без падения агента."""
        if core.mav is not None or not self.enabled():
            return False
        cur = time.monotonic() if now is None else now
        if cur < self._next_try_at:
            return False
        self._next_try_at = cur + self.retry_interval_s
        try:
            if callable(self._connect_fn):
                conn = self._connect_fn(self.fc_uri, self.baud, self.sysid)
            else:
                from pymavlink import mavutil
                conn = mavutil.mavlink_connection(self.fc_uri, baud=self.baud, source_system=self.sysid)
        except Exception as exc:
            if _is_mav_io_error(exc):
                if not self._reported_down:
                    print(
                        f"[AGENT] FC порт {self.fc_uri} пока недоступен ({exc}); работаю без FC и жду...",
                        flush=True,
                    )
                    self._reported_down = True
                return False
            raise
        core.set_mavlink(conn)
        if self._reported_down:
            print(f"[AGENT] Подключение к FC {self.fc_uri} восстановлено.", flush=True)
        self._reported_down = False
        return True


def main(argv: list[str] | None = None) -> int:
    """Запускает цикл обмена UDP ↔ MAVLink2."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.listen_host, args.listen_port))
    sock.setblocking(False)

    connector = MavlinkAutoConnector(args.fc, baud=args.baud, sysid=args.sysid)
    video_mgr = VideoTxManager(
        device=args.video_device,
        video_port=args.video_port,
        input_format=args.video_input_format,
        default_test_pattern=args.video_test_pattern,
        fixed_host=args.video_host,
    )
    esp_led = EspLedController(host=args.esp_host, port=args.esp_port)

    def _on_mav_error(exc: BaseException) -> None:
        print(f"[AGENT] Потерян канал FC ({args.fc}): {exc}; ожидаю переподключения...", flush=True)
        connector.schedule_retry()

    core = DroneAgentCore(
        None,
        watchdog_s=args.watchdog,
        on_watchdog=args.on_watchdog,
        dry_run=args.dry_run,
        send_heartbeat=not args.no_heartbeat,
        override_hz=args.override_hz,
        tlm_hz=args.tlm_hz,
        video_alive_fn=video_mgr.is_running,
        on_mav_error=_on_mav_error,
        video_ctrl_fn=video_mgr.handle_command,
        esp_led_async_fn=esp_led.submit_async,
    )
    connector.maybe_connect(core, now=time.monotonic())

    fixed_pilot: tuple[str, int] | None = None
    if args.pilot_host and args.pilot_port:
        fixed_pilot = (args.pilot_host, int(args.pilot_port))
    pilot_addr: tuple[str, int] | None = fixed_pilot
    if args.video_profile != "off" and (args.video_host or pilot_addr is not None):
        v_host = args.video_host or pilot_addr[0]
        v_status, v_data = video_mgr.handle_command(args.video_profile, v_host, args.video_test_pattern)
        print(f"[AGENT] Автостарт видео ({v_status}): {v_data.get('msg')}", flush=True)

    print(
        f"[AGENT] Старт: fc={args.fc} udp={args.listen_host}:{sock.getsockname()[1]} "
        f"watchdog={args.watchdog}s ({args.on_watchdog}) dry_run={args.dry_run}",
        flush=True,
    )
    try:
        while True:
            now = time.monotonic()
            connector.maybe_connect(core, now=now)
            core.drain_mavlink(now)

            while True:
                try:
                    data, addr = sock.recvfrom(UDP_MAX_BYTES)
                except BlockingIOError:
                    break
                except OSError:
                    break
                try:
                    pkt = decode_packet(data)
                except ProtocolError:
                    continue
                if isinstance(pkt, PingPacket) and not pkt.is_pong:
                    pong = PingPacket(seq=pkt.seq, ts_mono_ms=pkt.ts_mono_ms, is_pong=True)
                    sock.sendto(pong.to_bytes(), addr)
                    if fixed_pilot is None and (pilot_addr is None or core.watchdog_active):
                        pilot_addr = addr
                        video_mgr.retarget_if_needed(addr[0])
                elif isinstance(pkt, ControlPacket):
                    if core.handle_control(pkt, now=now):
                        pilot_addr = fixed_pilot if fixed_pilot is not None else addr
                        video_mgr.retarget_if_needed(pilot_addr[0])
                elif isinstance(pkt, ServiceReqPacket):
                    if fixed_pilot is None and (pilot_addr is None or core.watchdog_active):
                        pilot_addr = addr
                        video_mgr.retarget_if_needed(addr[0])
                    resp = core.handle_service_req(pkt, now=now, peer_addr=addr)
                    if resp is not None:
                        try:
                            sock.sendto(resp.to_bytes(), addr)
                        except OSError:
                            pass

            for led_addr, led_resp in esp_led.pop_ready():
                try:
                    sock.sendto(led_resp.to_bytes(), led_addr)
                except OSError:
                    pass

            core.tick(now)
            if pilot_addr is not None and core.should_send_telemetry(now):
                tlm = core.build_telemetry(now)
                try:
                    sock.sendto(tlm.to_bytes(), pilot_addr)
                except OSError:
                    pass
            time.sleep(0.005)
    except KeyboardInterrupt:
        print("[AGENT] Остановка по Ctrl+C, отпуск RC override", flush=True)
        return 0
    finally:
        try:
            video_mgr.stop()
        except Exception:
            pass
        try:
            core.release_rc_override()
        except Exception:
            pass
        sock.close()
        if core.mav is not None:
            try:
                core.mav.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
