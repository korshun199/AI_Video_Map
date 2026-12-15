#!/usr/bin/env python3
"""Один короткий опрос полётника и температуры Orange без команд управления."""

import json
import math
from pathlib import Path
import subprocess
import sys
import time


def temperature():
    """Считать максимум доступных температур; остановить опрос при 70 °C."""
    zones = sorted(Path('/sys/class/thermal').glob('thermal_zone*'))
    if not zones:
        raise RuntimeError('нет датчиков температуры Orange')
    values = []
    for zone in zones:
        try:
            value = int((zone / 'temp').read_text().strip()) / 1000.0
        except (OSError, ValueError) as error:
            raise RuntimeError('не удалось прочитать температуру Orange') from error
        if not -40 <= value <= 150:
            raise RuntimeError('недостоверная температура Orange')
        values.append(value)
    maximum = max(values)
    if maximum >= 70:
        raise RuntimeError(f'температура Orange {maximum:.1f} °C, опрос остановлен')
    return maximum


def snapshot():
    """Запросить один ATTITUDE и вернуть свежий HEARTBEAT с температурой."""
    from pymavlink import mavutil

    maximum = temperature()
    ports = sorted(Path('/dev/serial/by-id').glob('usb-ArduPilot*'))
    if len(ports) != 1:
        raise RuntimeError(f'USB-портов ArduPilot найдено: {len(ports)}')
    # fuser не гарантирует обнаружение процессов других пользователей без прав.
    try:
        used = subprocess.run(['fuser', str(ports[0])], capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError('не удалось проверить занятость порта') from error
    if used.returncode == 0:
        raise RuntimeError('порт полётника занят другой программой')
    if used.returncode != 1:
        raise RuntimeError('не удалось проверить занятость порта')
    connection = mavutil.mavlink_connection(str(ports[0]), baud=115200,
                                             source_system=250, autoreconnect=False)
    try:
        deadline = time.monotonic() + 6
        heartbeat = attitude = None
        requested = False
        while time.monotonic() < deadline:
            maximum = max(maximum, temperature())
            message = connection.recv_match(blocking=True, timeout=0.4)
            if message is None:
                continue
            kind = message.get_type()
            if kind == 'HEARTBEAT' and message.autopilot == mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
                heartbeat = message
                if not requested:
                    # Один запрос сообщения, не меняет параметры и не управляет полётом.
                    connection.mav.command_long_send(
                        message.get_srcSystem(), message.get_srcComponent(),
                        mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0, 30, 0, 0, 0, 0, 0, 0)
                    requested = True
            elif kind == 'ATTITUDE' and heartbeat is not None:
                if (message.get_srcSystem(), message.get_srcComponent()) == (heartbeat.get_srcSystem(), heartbeat.get_srcComponent()):
                    attitude = message
            if heartbeat is not None and attitude is not None:
                break
        maximum = max(maximum, temperature())
        if heartbeat is None:
            raise RuntimeError('нет HEARTBEAT полётника')
        result = {'ok': True, 'armed': bool(heartbeat.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED),
                  'temperature': round(maximum, 1), 'attitude': None}
        if attitude is not None and all(math.isfinite(x) for x in (attitude.roll, attitude.pitch, attitude.yaw)):
            result['attitude'] = [round(math.degrees(x), 1) for x in (attitude.roll, attitude.pitch, attitude.yaw)]
        return result
    finally:
        connection.close()


def main():
    """Вывести один JSON-ответ, включая явную ошибку вместо старых данных."""
    try:
        result = snapshot()
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
