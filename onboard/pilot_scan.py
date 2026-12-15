#!/usr/bin/env python3
"""Стендовый опрос состояния полётника; не меняет настройки и не управляет моторами."""

import json
from pathlib import Path
import subprocess
import sys
import time

from fc_snapshot import temperature


def scan():
    """Собрать доступные статусы и показания с контролем температуры Orange."""
    from pymavlink import mavutil

    maximum = temperature()
    ports = sorted(Path('/dev/serial/by-id').glob('usb-ArduPilot*'))
    if len(ports) != 1:
        raise RuntimeError(f'USB-портов ArduPilot найдено: {len(ports)}')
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
        deadline = time.monotonic() + 10
        heartbeat = None
        messages = {}
        statuses = []
        sent = False
        heartbeat_at = 0.0
        while time.monotonic() < deadline:
            maximum = max(maximum, temperature())
            message = connection.recv_match(blocking=True, timeout=0.4)
            if message is None:
                continue
            kind = message.get_type()
            if kind == 'HEARTBEAT' and message.autopilot == mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
                if heartbeat is None:
                    heartbeat = message
                elif (message.get_srcSystem(), message.get_srcComponent()) == (heartbeat.get_srcSystem(), heartbeat.get_srcComponent()):
                    heartbeat = message
                else:
                    continue
                heartbeat_at = time.monotonic()
                if not sent:
                    # Отдельные запросы сообщений и одного параметра не меняют настройки.
                    for message_id in (1, 27, 29, 30, 65):
                        connection.mav.command_long_send(
                            message.get_srcSystem(), message.get_srcComponent(),
                            mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0, message_id, 0, 0, 0, 0, 0, 0)
                    connection.mav.param_request_read_send(
                        message.get_srcSystem(), message.get_srcComponent(), b'BATT_MONITOR', -1)
                    sent = True
                continue
            if heartbeat is None or (message.get_srcSystem(), message.get_srcComponent()) != (heartbeat.get_srcSystem(), heartbeat.get_srcComponent()):
                continue
            if kind in ('SYS_STATUS', 'RAW_IMU', 'SCALED_PRESSURE', 'ATTITUDE', 'RC_CHANNELS'):
                messages[kind] = message.to_dict()
            elif kind == 'PARAM_VALUE' and message.param_id == 'BATT_MONITOR':
                messages['BATT_MONITOR'] = message.param_value
            elif kind == 'STATUSTEXT' and message.text:
                statuses.append(message.text)
            if {'SYS_STATUS', 'RAW_IMU', 'SCALED_PRESSURE', 'ATTITUDE', 'RC_CHANNELS', 'BATT_MONITOR'} <= messages.keys():
                break
        maximum = max(maximum, temperature())
        if heartbeat is None or time.monotonic() - heartbeat_at > 3:
            raise RuntimeError('нет HEARTBEAT полётника')
        return {'ok': True, 'temperature': round(maximum, 1),
                'armed': bool(heartbeat.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED),
                'messages': messages, 'status_text': list(dict.fromkeys(statuses))[-8:]}
    finally:
        connection.close()


def main():
    """Вернуть JSON с результатом или явным отказом диагностики."""
    try:
        result = scan()
        output = json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError, TypeError, ValueError) as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), flush=True)
        return 1
    print(output, flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
