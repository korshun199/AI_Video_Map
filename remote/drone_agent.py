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
from dataclasses import dataclass
import glob
import math
from pathlib import Path
import socket
import sys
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
    MODE_STABILIZE,
    TLM_FLAG_ARMED,
    TLM_FLAG_FC_OK,
    TLM_FLAG_VIDEO_OK,
    TLM_FLAG_WATCHDOG,
    ControlPacket,
    PingPacket,
    ProtocolError,
    SequenceTracker,
    TelemetryPacket,
    decode_packet,
)

# Максимальный размер входящей UDP-датаграммы.
UDP_MAX_BYTES = 2048
# Порог «газ в минимуме» для разрешения ARM на борту.
ARM_MAX_THROTTLE = 0.05
# Порог свежести heartbeat полётника (с).
FC_HEARTBEAT_STALE_S = 3.0
# Минимальный интервал между повторными командами ARM/MODE (с).
CMD_DEBOUNCE_S = 0.8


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

    def is_alive(self, now: float | None = None) -> bool:
        """Возвращает True, если свежий HEARTBEAT полётника был недавно."""
        if self.last_hb_time <= 0.0:
            return False
        cur = time.monotonic() if now is None else now
        return (cur - self.last_hb_time) <= FC_HEARTBEAT_STALE_S


class DroneAgentCore:
    """Ядро логики бортового агента (отделено от реального порта для юнит-тестов)."""

    def __init__(
        self,
        mavlink_conn: Any,
        watchdog_s: float = 0.8,
        on_watchdog: str = "release",
        dry_run: bool = False,
        send_heartbeat: bool = True,
        override_hz: float = 20.0,
        tlm_hz: float = 10.0,
        video_alive_fn: Any = None,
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

    def _send_arm_disarm(self, arm: bool) -> None:
        """Отправляет команду ARM или DISARM (в dry-run ничего не шлёт)."""
        if self.dry_run:
            return
        from pymavlink import mavutil  # Ленивый импорт для автономных юнит-тестов.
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

    def _send_mode(self, mode_id: int) -> None:
        """Отправляет запрос смены режима ArduCopter (в dry-run ничего не шлёт)."""
        if self.dry_run:
            return
        from pymavlink import mavutil
        self.mav.mav.set_mode_send(
            self.fc.sys_id,
            mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
            int(mode_id),
        )

    def _send_rc_override(self, ch1: int, ch2: int, ch3: int, ch4: int) -> None:
        """Отправляет RC_CHANNELS_OVERRIDE для каналов 1–4 (0 = отпуск канала)."""
        if self.dry_run:
            return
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

    def release_rc_override(self) -> None:
        """Полностью отпускает все перехваченные каналы (приоритет живому ELRS)."""
        self._send_rc_override(0, 0, 0, 0)

    def _send_gcs_heartbeat(self) -> None:
        """Отправляет HEARTBEAT на полётник (нужен для FS_GCS_ENABLE=5)."""
        if self.dry_run or not self.send_heartbeat:
            return
        from pymavlink import mavutil
        self.mav.mav.heartbeat_send(
            mavutil.mavlink.MAV_TYPE_GCS,
            mavutil.mavlink.MAV_AUTOPILOT_INVALID,
            0,
            0,
            mavutil.mavlink.MAV_STATE_ACTIVE,
        )

    def drain_mavlink(self, now: float | None = None) -> None:
        """Вычитывает все свежие сообщения от полётника и обновляет FcState."""
        cur = time.monotonic() if now is None else now
        from pymavlink import mavutil
        while True:
            msg = self.mav.recv_match(blocking=False)
            if msg is None:
                break
            mtype = msg.get_type()
            if mtype == "HEARTBEAT":
                # Игнорируем собственный heartbeat / другие GCS.
                if msg.type in (mavutil.mavlink.MAV_TYPE_GCS, mavutil.mavlink.MAV_TYPE_ONBOARD_CONTROLLER):
                    continue
                self.fc.sys_id = int(msg.get_srcSystem()) or 1
                self.fc.comp_id = int(msg.get_srcComponent()) or 1
                self.fc.last_hb_time = cur
                self.fc.armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                self.fc.mode_id = int(msg.custom_mode)
            elif mtype == "SYS_STATUS":
                self.fc.batt_mv = max(0, min(65535, int(msg.voltage_battery)))
                self.fc.batt_ca = max(-32768, min(32767, int(msg.current_battery)))
            elif mtype == "ATTITUDE":
                self.fc.roll_cd = max(-18000, min(18000, int(round(math.degrees(msg.roll) * 100.0))))
                self.fc.pitch_cd = max(-18000, min(18000, int(round(math.degrees(msg.pitch) * 100.0))))
                yaw_deg = math.degrees(msg.yaw) % 360.0
                self.fc.yaw_cd = max(0, min(35999, int(round(yaw_deg * 100.0))))
            elif mtype == "GLOBAL_POSITION_INT":
                self.fc.alt_cm = int(round(msg.relative_alt / 10.0))
            elif mtype == "VFR_HUD" and self.fc.alt_cm == 0:
                self.fc.alt_cm = int(round(float(msg.alt) * 100.0))

    def handle_control(self, pkt: ControlPacket, now: float | None = None) -> bool:
        """Обрабатывает свежий ControlPacket. Возвращает True, если пакет принят."""
        cur = time.monotonic() if now is None else now
        if not self.ctrl_tracker.update(pkt.seq):
            return False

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


def run_selftest() -> int:
    """Быстрая локальная самопроверка ядра агента без полётника."""

    class _DummyMav:
        def __init__(self) -> None:
            self.overrides: list[tuple[int, ...]] = []
            self.mav = self

        def rc_channels_override_send(self, _sys: int, _comp: int, *ch: int) -> None:
            self.overrides.append(tuple(ch))

        def command_long_send(self, *args: Any) -> None:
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
    parser.add_argument("--selftest", action="store_true", help="Локальная самопроверка без железа")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Запускает цикл обмена UDP ↔ MAVLink2."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()

    from pymavlink import mavutil

    # В ArduCopter 4.7 RC_CHANNELS_OVERRIDE принимается только от MAV_GCS_SYSID (по умолчанию 255).
    mav = mavutil.mavlink_connection(args.fc, baud=args.baud, source_system=int(args.sysid))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.listen_host, args.listen_port))
    sock.setblocking(False)

    core = DroneAgentCore(
        mav,
        watchdog_s=args.watchdog,
        on_watchdog=args.on_watchdog,
        dry_run=args.dry_run,
        send_heartbeat=not args.no_heartbeat,
        override_hz=args.override_hz,
        tlm_hz=args.tlm_hz,
    )
    pilot_addr: tuple[str, int] | None = None
    if args.pilot_host and args.pilot_port:
        pilot_addr = (args.pilot_host, args.pilot_port)

    print(
        f"[AGENT] Старт: fc={args.fc} udp={args.listen_host}:{sock.getsockname()[1]} "
        f"watchdog={args.watchdog}s ({args.on_watchdog}) dry_run={args.dry_run}",
        flush=True,
    )
    try:
        while True:
            now = time.monotonic()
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
                    if pilot_addr is None:
                        pilot_addr = addr
                elif isinstance(pkt, ControlPacket):
                    if core.handle_control(pkt, now=now):
                        pilot_addr = (args.pilot_host, args.pilot_port) if (args.pilot_host and args.pilot_port) else addr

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
            core.release_rc_override()
        except Exception:
            pass
        sock.close()
        mav.close()


if __name__ == "__main__":
    raise SystemExit(main())
