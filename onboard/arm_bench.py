#!/usr/bin/env python3
"""Стендовая проверка ARM и возврата в DISARM с Orange Pi без пульта."""

import argparse
import time
from pathlib import Path
from fc_snapshot import temperature
from heartbeat import HeartbeatGate, find_port, parent_lost, read_profile, verify_profile


def run_test(execute, watch_parent):
    """Проверить условия и выполнить не более одного ARM с немедленным DISARM."""
    from pymavlink import mavutil

    model = Path('/proc/device-tree/model').read_bytes().replace(b'\x00', b'').decode()
    if model != 'Orange Pi 5':
        raise RuntimeError('нужна Orange Pi 5')
    maximum = temperature()
    conn = mavutil.mavlink_connection(find_port(), baud=115200, source_system=250, autoreconnect=False)
    target = None
    arm_sent = False
    disarmed = False
    disarm_requested = False
    try:
        initial = conn.wait_heartbeat(timeout=8)
        if (initial is None or initial.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
                or initial.type != mavutil.mavlink.MAV_TYPE_QUADROTOR
                or initial.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            raise RuntimeError('не найден разоружённый ArduCopter')
        target = (initial.get_srcSystem(), initial.get_srcComponent())
        conn.mav.srcSystem = verify_profile(read_profile(conn, target, mavutil))
        now = time.monotonic()
        gate = HeartbeatGate(now)
        start = now
        deadline = now + 25
        last_request = ground_at = heartbeat_at = status_at = 0.0
        prearm = False
        armed_seen = False
        armed = False
        warning = False
        while time.monotonic() < deadline:
            if watch_parent and parent_lost():
                raise RuntimeError('канал управления закрыт')
            now = time.monotonic()
            if now - last_request >= 1:
                for message_id in (1, 245):
                    conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                               0, message_id, 0, 0, 0, 0, 0, 0)
                last_request = now
            msg = conn.recv_match(blocking=True, timeout=.1)
            now = time.monotonic()
            fc_seen = False
            if msg is not None and (msg.get_srcSystem(), msg.get_srcComponent()) == target:
                kind = msg.get_type()
                if kind == 'HEARTBEAT':
                    armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    heartbeat_at = now
                    fc_seen = True
                    if armed and not arm_sent:
                        raise RuntimeError('обнаружен неожиданный ARM')
                    if armed and arm_sent and not disarm_requested:
                        armed_seen = True
                        print('[Полётник] ARM подтверждён; отправляю DISARM.', flush=True)
                        conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                                   0, 0, 0, 0, 0, 0, 0, 0)
                        disarm_requested = True
                    elif arm_sent and disarm_requested and armed_seen and not armed:
                        disarmed = True
                        print('[Полётник] DISARM подтверждён.', flush=True)
                        return 0
                elif kind == 'EXTENDED_SYS_STATE':
                    ground_at = now if msg.landed_state == mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND else 0.0
                elif kind == 'SYS_STATUS':
                    bit = 268435456
                    status_at = now
                    prearm = bool(msg.onboard_control_sensors_present & bit and
                                  msg.onboard_control_sensors_enabled & bit and
                                  msg.onboard_control_sensors_health & bit)
                elif kind == 'STATUSTEXT' and msg.text:
                    print(f'[Полётник] {msg.text}', flush=True)
                elif kind == 'COMMAND_ACK' and msg.command == mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
                    print(f'[Полётник] Ответ ARM/DISARM: {msg.result}', flush=True)
                    if not disarm_requested and msg.result not in (mavutil.mavlink.MAV_RESULT_ACCEPTED,
                                                                   mavutil.mavlink.MAV_RESULT_IN_PROGRESS):
                        raise RuntimeError('полётник отклонил ARM')
            maximum = max(maximum, temperature())
            if maximum >= 65 and not warning:
                print(f'[ВНИМАНИЕ] Температура Orange {maximum:.1f} °C.', flush=True)
                warning = True
            if gate.tick(now, fc_seen, True, maximum):
                conn.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                        mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                                        mavutil.mavlink.MAV_STATE_ACTIVE)
            if (not arm_sent and now - start >= 6 and prearm and
                    all(now - stamp < 2 for stamp in (ground_at, heartbeat_at, status_at))):
                print(f'[Проверка] DISARM, на земле, PreArm пройден; максимум {maximum:.1f} °C.', flush=True)
                if not execute:
                    return 0
                print('[БК] Отправляю обычный ARM, без принудительного обхода.', flush=True)
                # Флаг устанавливается до отправки, чтобы finally попытался снять ARM даже при ошибке записи.
                arm_sent = True
                conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                           0, 1, 0, 0, 0, 0, 0, 0)
                deadline = now + 8
        raise RuntimeError('не подтверждён ARM и последующий DISARM')
    finally:
        if arm_sent and not disarmed and target:
            try:
                print('[БК] Аварийный запрос DISARM; его результат нужно проверить.', flush=True)
                conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                           0, 0, 0, 0, 0, 0, 0, 0)
            except (OSError, RuntimeError) as error:
                print(f'[ОШИБКА] Не удалось передать DISARM: {error}', flush=True)
        conn.close()


def main():
    """Принимать явный флаг запуска и показывать ошибки."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--watch-parent', action='store_true')
    args = parser.parse_args()
    try:
        return run_test(args.execute, args.watch_parent)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(f'[ОТКАЗ] {error}', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
