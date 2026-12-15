#!/usr/bin/env python3
"""Опрос полётника с ограниченным стендовым heartbeat без ARM и моторов."""

import json
import sys
import time
from fc_snapshot import temperature
from heartbeat import HeartbeatGate, find_port, read_profile, verify_profile


def scan():
    """Получить свежие данные во время heartbeat из того же цикла."""
    from pymavlink import mavutil

    maximum = temperature()
    connection = mavutil.mavlink_connection(find_port(), baud=115200, source_system=250, autoreconnect=False)
    try:
        initial = connection.wait_heartbeat(timeout=8)
        if (initial is None or initial.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
                or initial.type != mavutil.mavlink.MAV_TYPE_QUADROTOR
                or initial.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            raise RuntimeError('не найден разоружённый ArduCopter')
        target = (initial.get_srcSystem(), initial.get_srcComponent())
        profile = read_profile(connection, target, mavutil)
        connection.mav.srcSystem = verify_profile(profile)
        start = time.monotonic()
        gate = HeartbeatGate(start)
        latest_heartbeat = 0.0
        last_request = 0.0
        messages = {}
        message_times = {}
        params = ('BATT_MONITOR', 'SERVO_BLH_BDMASK', 'SERVO_DSHOT_ESC', 'SERVO_BLH_AUTO',
                  'RC_OPTIONS', 'RC_OVERRIDE_TIME', 'RCMAP_ROLL', 'RCMAP_PITCH',
                  'RCMAP_THROTTLE', 'RCMAP_YAW', 'RC3_MIN', 'RC3_MAX', 'RC4_MIN', 'RC4_MAX',
                  'MOT_SPIN_ARM', 'MOT_SPIN_MIN', 'FS_THR_ENABLE',
                  'SERIAL0_PROTOCOL', 'SERIAL1_PROTOCOL', 'SERIAL2_PROTOCOL', 'SERIAL3_PROTOCOL',
                  'SERIAL4_PROTOCOL', 'SERIAL5_PROTOCOL', 'SERIAL6_PROTOCOL', 'SERIAL7_PROTOCOL')
        message_ids = [1, 27, 29, 30, 65, mavutil.mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW]
        esc_id = getattr(mavutil.mavlink, 'MAVLINK_MSG_ID_ESC_TELEMETRY_1_TO_4', None)
        if esc_id is not None:
            message_ids.append(esc_id)
        statuses = []
        while time.monotonic() - start < 8:
            now = time.monotonic()
            if now - last_request >= 2:
                for message_id in message_ids:
                    connection.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                                     0, message_id, 0, 0, 0, 0, 0, 0)
                for name in params:
                    connection.mav.param_request_read_send(*target, name.encode('ascii'), -1)
                last_request = now
            msg = connection.recv_match(blocking=True, timeout=.1)
            now = time.monotonic()
            fc_seen = False
            if msg is not None and (msg.get_srcSystem(), msg.get_srcComponent()) == target:
                kind = msg.get_type()
                if kind == 'HEARTBEAT':
                    if msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                        raise RuntimeError('полётник вооружён')
                    fc_seen = True
                    latest_heartbeat = now
                elif kind in ('SYS_STATUS', 'RAW_IMU', 'SCALED_PRESSURE', 'ATTITUDE', 'RC_CHANNELS',
                              'SERVO_OUTPUT_RAW', 'ESC_TELEMETRY_1_TO_4'):
                    messages[kind] = msg.to_dict()
                    message_times[kind] = now
                elif kind == 'PARAM_VALUE' and msg.param_id in params:
                    messages[msg.param_id] = msg.param_value
                elif kind == 'STATUSTEXT' and msg.text:
                    statuses.append(msg.text)
            maximum = max(maximum, temperature())
            if gate.tick(now, fc_seen, True, maximum):
                connection.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                              mavutil.mavlink.MAV_AUTOPILOT_INVALID,
                                              0, 0, mavutil.mavlink.MAV_STATE_ACTIVE)
        if not latest_heartbeat or time.monotonic() - latest_heartbeat > 3:
            raise RuntimeError('нет свежего heartbeat полётника')
        for kind, seen_at in message_times.items():
            if time.monotonic() - seen_at > 3:
                messages.pop(kind, None)
        return {'ok': True, 'armed': False, 'temperature': round(maximum, 1), 'gcs_profile': profile,
                'messages': messages, 'status_text': list(dict.fromkeys(statuses))[-8:]}
    finally:
        connection.close()


def main():
    """Вывести данные или явную ошибку опроса."""
    try:
        print(json.dumps(scan(), ensure_ascii=False, allow_nan=False), flush=True)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
