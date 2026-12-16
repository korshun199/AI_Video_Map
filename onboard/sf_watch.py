#!/usr/bin/env python3
"""Наблюдать SF и режим полётника без записи параметров и управления."""

import argparse
import time
from sf_audit import SyncAudit


def observe(conn, audit, seconds=30):
    """Ограниченно наблюдать RC6 и heartbeat, сохранять данные и итог."""
    from pymavlink import mavutil
    h = conn.wait_heartbeat(timeout=6)
    if (h is None or h.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA or
            h.type != mavutil.mavlink.MAV_TYPE_QUADROTOR or h.base_mode & 128):
        raise RuntimeError('не подтверждён разоружённый ArduCopter')
    target = (h.get_srcSystem(), h.get_srcComponent())
    audit.record('start', {'target': list(target), 'seconds': seconds, 'mode': h.custom_mode})
    end = time.monotonic() + seconds
    last_hb = time.monotonic()
    last_rc = None
    next_request = 0.0
    positions = set()
    count = 0
    last_shown = None
    while time.monotonic() < end:
        now = time.monotonic()
        if now - last_hb > 3:
            raise RuntimeError('потерян HEARTBEAT')
        if last_rc is not None and now - last_rc > 3:
            raise RuntimeError('потеряны данные RC6')
        if now >= next_request:
            conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                       0, mavutil.mavlink.MAVLINK_MSG_ID_RC_CHANNELS,
                                       0, 0, 0, 0, 0, 0)
            next_request = now + .5
        msg = conn.recv_match(blocking=True, timeout=.2)
        if msg is None or (msg.get_srcSystem(), msg.get_srcComponent()) != target:
            continue
        if msg.get_type() == 'HEARTBEAT':
            if msg.base_mode & 128:
                raise RuntimeError('обнаружен ARM, наблюдение остановлено')
            last_hb = time.monotonic()
            audit.record('heartbeat', {'armed': False, 'mode': msg.custom_mode})
        elif msg.get_type() == 'RC_CHANNELS':
            if msg.chancount < 6 or not 800 <= msg.chan6_raw <= 2200:
                raise RuntimeError('нет допустимого сигнала RC6')
            position = 'manual' if msg.chan6_raw >= 1800 else 'auto' if msg.chan6_raw <= 1200 else 'intermediate'
            positions.add(position)
            last_rc = time.monotonic()
            count += 1
            audit.record('rc', {'rc5': msg.chan5_raw, 'rc6': msg.chan6_raw,
                                'count': msg.chancount, 'position': position})
            state = (msg.chan6_raw, position)
            if state != last_shown:
                print(f'[SF] RC6={msg.chan6_raw} положение={position}', flush=True)
                last_shown = state
    if not count or last_rc is None or time.monotonic() - last_rc > 3:
        raise RuntimeError('нет свежих данных RC6')
    result = {'samples': count, 'positions': sorted(positions),
              'both_positions_seen': {'manual', 'auto'} <= positions}
    audit.record('end', result)
    return result


def main():
    """Явный запуск оператором на свободном порту и в указанном каталоге."""
    from pymavlink import mavutil
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True)
    parser.add_argument('--logs', required=True)
    parser.add_argument('--seconds', type=int, default=30)
    args = parser.parse_args()
    if not args.port.startswith('/dev/') or not 5 <= args.seconds <= 60:
        parser.error('укажи порт /dev/ и время 5–60 секунд')
    audit = SyncAudit(args.logs, {'purpose': 'sf_observation'})
    conn = None
    try:
        conn = mavutil.mavlink_connection(args.port, baud=115200, source_system=249)
        result = observe(conn, audit, args.seconds)
        print(f'[Итог] {result}; журнал {audit.path}', flush=True)
    except (OSError, RuntimeError) as err:
        try:
            audit.record('error', {'message': str(err)})
        except OSError:
            pass
        print(f'[ОШИБКА] {err}; журнал {audit.path}', flush=True)
        return 1
    finally:
        if conn is not None:
            conn.close()
        audit.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
