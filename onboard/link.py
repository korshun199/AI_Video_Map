#!/usr/bin/env python3
"""Стендовая проверка USB/MAVLink полётника без управления двигателями."""

import argparse
from pathlib import Path
import sys
import time

def find_port() -> str:
    """Найти единственный USB-порт ArduPilot, не выбирая плату наугад."""
    candidates = sorted(Path("/dev/serial/by-id").glob("usb-ArduPilot*"))
    if len(candidates) != 1:
        raise RuntimeError(f"Ожидался один порт ArduPilot, найдено {len(candidates)}; "
                           "проверь USB или укажи --port")
    return str(candidates[0])


def check_link(port: str, baud: int) -> int:
    """Прочитать HEARTBEAT, углы, IMU и барометр по MAVLink."""
    try:
        from pymavlink import mavutil
    except ImportError as error:
        raise RuntimeError("Нужен пакет pymavlink в Python Orange Pi 5") from error
    connection = mavutil.mavlink_connection(
        port, baud=baud, source_system=250, autoreconnect=False)
    try:
        heartbeat = connection.wait_heartbeat(timeout=8)
        if heartbeat is None:
            print("Нет HEARTBEAT от полётника за 8 секунд", file=sys.stderr)
            return 2
        armed = bool(heartbeat.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        print(f"HEARTBEAT: система={heartbeat.get_srcSystem()}, "
              f"компонент={heartbeat.get_srcComponent()}, тип={heartbeat.type}, "
              f"автопилот={heartbeat.autopilot}, armed={armed}")
        if heartbeat.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
            print("Это не ArduPilot; проверь подключённый порт", file=sys.stderr)
            return 2
        if armed:
            print("Полётник вооружён: стендовая проверка остановлена", file=sys.stderr)
            return 2

        message_ids = {"ATTITUDE": 30, "RAW_IMU": 27, "SCALED_PRESSURE": 29}
        for message_id in message_ids.values():
            connection.mav.command_long_send(
                connection.target_system, connection.target_component,
                mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0,
                message_id, 0, 0, 0, 0, 0, 0)
        missing = set(message_ids)
        deadline = time.monotonic() + 6
        while missing and time.monotonic() < deadline:
            message = connection.recv_match(blocking=True, timeout=1)
            if message is None or message.get_type() not in missing:
                continue
            kind = message.get_type()
            if kind == "ATTITUDE":
                print(f"ATTITUDE: roll={message.roll:.3f}, pitch={message.pitch:.3f}, "
                      f"yaw={message.yaw:.3f} рад")
            elif kind == "RAW_IMU":
                print(f"RAW_IMU: acc=({message.xacc},{message.yacc},{message.zacc}), "
                      f"gyro=({message.xgyro},{message.ygyro},{message.zgyro})")
            else:
                print(f"SCALED_PRESSURE: {message.press_abs:.2f} гПа")
            missing.remove(kind)
        if missing:
            print(f"Не получены сообщения: {', '.join(sorted(missing))}", file=sys.stderr)
            return 3
        return 0
    finally:
        connection.close()


def main() -> int:
    """Проверить аргументы и выполнить ограниченную по времени диагностику."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="путь USB-порта; по умолчанию поиск по serial/by-id")
    parser.add_argument("--baud", type=int, default=115200, help="скорость UART, если не USB")
    args = parser.parse_args()
    try:
        port = args.port or find_port()
        print(f"Порт: {port}")
        return check_link(port, args.baud)
    except (OSError, RuntimeError) as error:
        print(f"Ошибка MAVLink: {error}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
