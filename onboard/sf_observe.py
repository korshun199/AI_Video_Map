#!/usr/bin/env python3
"""Наблюдать каналы SF и режим полётника в DISARM; команды управления не передаёт."""

import argparse
import time

from heartbeat import find_port


def snapshot(message, switch_channel, mode_channel):
    """Взять значения каналов без предположений о модели передатчика."""
    return (message.chancount,
            getattr(message, f'chan{switch_channel}_raw'),
            getattr(message, f'chan{mode_channel}_raw'))


def observe(seconds, switch_channel, mode_channel):
    """Собирать только телеметрию RC и HEARTBEAT в течение ограниченного времени."""
    from pymavlink import mavutil

    conn = mavutil.mavlink_connection(find_port(), baud=115200, source_system=249)
    try:
        h = conn.wait_heartbeat(timeout=8)
        if h is None or h.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
            raise RuntimeError('нет подтверждённого ArduPilot')
        target = (h.get_srcSystem(), h.get_srcComponent())
        if h.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
            raise RuntimeError('полётник вооружён; наблюдение остановлено')
        print(f'[Полётник] DISARM, режим {h.custom_mode}', flush=True)
        end = time.monotonic() + seconds
        next_request = 0.0
        last = None
        last_hb = time.monotonic()
        count = 0
        while time.monotonic() < end:
            now = time.monotonic()
            if now - last_hb > 3:
                raise RuntimeError('свежий HEARTBEAT не получен')
            if now >= next_request:
                conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                           0, mavutil.mavlink.MAVLINK_MSG_ID_RC_CHANNELS,
                                           0, 0, 0, 0, 0, 0)
                next_request = now + .25
            msg = conn.recv_match(blocking=True, timeout=.2)
            if msg is None or (msg.get_srcSystem(), msg.get_srcComponent()) != target:
                continue
            if msg.get_type() == 'HEARTBEAT':
                if msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                    raise RuntimeError('полётник вооружён; наблюдение остановлено')
                last_hb = time.monotonic()
            elif msg.get_type() == 'RC_CHANNELS':
                state = snapshot(msg, switch_channel, mode_channel)
                count += 1
                if state != last:
                    print(f'[RC] каналов={state[0]} RC{switch_channel}={state[1]} '
                          f'RC{mode_channel}={state[2]}', flush=True)
                    last = state
        if not count:
            raise RuntimeError('сообщения RC_CHANNELS не получены')
        print(f'[Итог] Принято RC_CHANNELS: {count}; только наблюдение.', flush=True)
    finally:
        conn.close()


def main():
    """Проверить аргументы и выполнить наблюдение."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=20)
    parser.add_argument('--switch-channel', type=int, default=6)
    parser.add_argument('--mode-channel', type=int, default=7)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 60 or any(not 1 <= x <= 16 for x in (args.switch_channel, args.mode_channel)):
        parser.error('время 1–60 с, номера каналов 1–16')
    try:
        observe(args.seconds, args.switch_channel, args.mode_channel)
    except (OSError, RuntimeError, ImportError) as err:
        print(f'[ОШИБКА] {err}', flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
