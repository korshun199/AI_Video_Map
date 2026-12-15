#!/usr/bin/env python3
"""Один ограниченный стендовый тест двигателя с Orange, без зависимости от RC."""

import argparse
import json
import time
from pathlib import Path

from fc_snapshot import temperature
from heartbeat import HeartbeatGate, find_port, parent_lost, read_profile, verify_profile


EXPECTED = {'FRAME_CLASS': 1, 'FRAME_TYPE': 12, 'MOT_PWM_TYPE': 5,
            'SERVO1_FUNCTION': 33, 'SERVO2_FUNCTION': 34,
            'SERVO3_FUNCTION': 35, 'SERVO4_FUNCTION': 36}


def require_parameters(values):
    """Разрешить тест только на ранее проверенной конфигурации двигателей."""
    for name, value in EXPECTED.items():
        if values.get(name) != value:
            raise RuntimeError(f'{name}: получено {values.get(name)}, ожидалось {value}')


def run_test(execute, watch_parent, motor=1, observe=False):
    """Запросить свежую телеметрию и выполнить максимум один моторный тест."""
    from pymavlink import mavutil

    if type(motor) is not int or motor not in (1, 2, 3, 4):
        raise RuntimeError('номер двигателя должен быть от 1 до 4')
    if observe and not execute:
        raise RuntimeError('телеметрия вращения доступна только при моторном тесте')
    model = Path('/proc/device-tree/model').read_bytes().replace(b'\x00', b'').decode()
    if model != 'Orange Pi 5':
        raise RuntimeError('нужна Orange Pi 5')
    maximum = temperature()
    connection = mavutil.mavlink_connection(find_port(), baud=115200,
                                             source_system=250, autoreconnect=False)
    try:
        initial = connection.wait_heartbeat(timeout=8)
        if (initial is None or initial.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
                or initial.type != mavutil.mavlink.MAV_TYPE_QUADROTOR
                or initial.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            raise RuntimeError('не найден разоружённый ArduCopter')
        target = (initial.get_srcSystem(), initial.get_srcComponent())
        system_id = verify_profile(read_profile(connection, target, mavutil))
        connection.mav.srcSystem = system_id
        for name in EXPECTED:
            connection.mav.param_request_read_send(*target, name.encode('ascii'), -1)
        gate = HeartbeatGate(time.monotonic())
        start = time.monotonic()
        values = {}
        ground_at = heartbeat_at = status_at = 0.0
        prearm = False
        last_request = 0.0
        sent = False
        ack = None
        finished = False
        finished_at = 0.0
        armed = False
        warned_temperature = False
        output_samples = []
        esc_samples = []
        last_observation_request = 0.0
        esc_id = getattr(mavutil.mavlink, 'MAVLINK_MSG_ID_ESC_TELEMETRY_1_TO_4', None)
        if observe and esc_id is None:
            raise RuntimeError('для телеметрии ESC необходим MAVLink2')
        deadline = start + 25
        while time.monotonic() < deadline:
            if watch_parent and parent_lost():
                raise RuntimeError('канал управления закрыт')
            now = time.monotonic()
            if now - last_request >= 1:
                for message_id in (1, 245):
                    connection.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                                     0, message_id, 0, 0, 0, 0, 0, 0)
                last_request = now
            if sent and observe and now - last_observation_request >= .5:
                for message_id in (mavutil.mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW, esc_id):
                    connection.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                                     0, message_id, 0, 0, 0, 0, 0, 0)
                last_observation_request = now
            msg = connection.recv_match(blocking=True, timeout=.1)
            now = time.monotonic()
            fc_seen = False
            if msg is not None and (msg.get_srcSystem(), msg.get_srcComponent()) == target:
                kind = msg.get_type()
                if kind == 'HEARTBEAT':
                    armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    if armed and not sent:
                        raise RuntimeError('обнаружен ARM до моторного теста')
                    heartbeat_at = now
                    fc_seen = True
                elif kind == 'PARAM_VALUE' and msg.param_id in EXPECTED:
                    values[msg.param_id] = msg.param_value
                elif kind == 'EXTENDED_SYS_STATE':
                    ground_at = now if msg.landed_state == mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND else 0.0
                elif kind == 'SYS_STATUS':
                    bit = 268435456
                    status_at = now
                    prearm = bool(msg.onboard_control_sensors_present & bit and
                                  msg.onboard_control_sensors_enabled & bit and
                                  msg.onboard_control_sensors_health & bit)
                elif sent and kind == 'COMMAND_ACK' and msg.command == mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST:
                    ack = msg.result
                    print(f'[Мотор] ACK={ack}', flush=True)
                    if ack not in (mavutil.mavlink.MAV_RESULT_ACCEPTED, mavutil.mavlink.MAV_RESULT_IN_PROGRESS):
                        raise RuntimeError('полётник отклонил моторный тест')
                elif sent and observe and not finished and kind == 'SERVO_OUTPUT_RAW':
                    output_samples.append([msg.servo1_raw, msg.servo2_raw, msg.servo3_raw, msg.servo4_raw])
                elif sent and observe and not finished and kind == 'ESC_TELEMETRY_1_TO_4':
                    esc_samples.append({'rpm': list(msg.rpm), 'count': list(msg.count)})
                elif kind == 'STATUSTEXT' and msg.text:
                    print(f'[Полётник] {msg.text}', flush=True)
                    if sent and 'finished motor test' in msg.text.lower():
                        finished = True
                        finished_at = now
                    if sent and 'motor test: cancelled' in msg.text.lower():
                        raise RuntimeError('полётник отменил моторный тест')
            maximum = max(maximum, temperature())
            if maximum >= 65 and not warned_temperature:
                print(f'[ВНИМАНИЕ] Температура Orange достигла {maximum:.1f} °C.', flush=True)
                warned_temperature = True
            if gate.tick(now, fc_seen, True, maximum):
                connection.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                              mavutil.mavlink.MAV_AUTOPILOT_INVALID,
                                              0, 0, mavutil.mavlink.MAV_STATE_ACTIVE)
            if not sent and now - start >= 6 and len(values) == len(EXPECTED) and prearm and all(
                    now - stamp < 2 for stamp in (ground_at, heartbeat_at, status_at)):
                require_parameters(values)
                print(f'[Проверка] DISARM, на земле, PreArm пройден; максимум {maximum:.1f} °C', flush=True)
                if not execute:
                    print('[Проверка] Только диагностика; моторная команда не отправлена.', flush=True)
                    return 0
                print(f'[Мотор] Тест {motor}: 5%, 3 секунды, один мотор.', flush=True)
                connection.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST, 0,
                                                motor, mavutil.mavlink.MOTOR_TEST_THROTTLE_PERCENT, 5, 3, 1, 0, 0)
                sent = True
                deadline = now + 9
            if (sent and ack == mavutil.mavlink.MAV_RESULT_ACCEPTED and finished
                    and not armed and heartbeat_at >= finished_at and now - heartbeat_at < 2):
                if observe:
                    summary = {'motor_test': motor, 'output_samples': len(output_samples),
                               'output_last': output_samples[-1] if output_samples else None,
                               'output_min': [min(row[i] for row in output_samples) for i in range(4)] if output_samples else None,
                               'output_max': [max(row[i] for row in output_samples) for i in range(4)] if output_samples else None,
                               'esc_samples': len(esc_samples),
                               'esc_last': esc_samples[-1] if esc_samples else None}
                    print('[Телеметрия] ' + json.dumps(summary, ensure_ascii=False), flush=True)
                    print('[Телеметрия] Выходы — команды, наличие реальных оборотов определяется отдельно.', flush=True)
                print(f'[Итог] Тест завершён, DISARM; максимум {maximum:.1f} °C.', flush=True)
                return 0
        raise RuntimeError('нет подтверждения условий или завершения теста; повтор не выполнялся')
    finally:
        connection.close()


def main():
    """Ограничить физический запуск явным флагом и обработать отказ."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--watch-parent', action='store_true')
    parser.add_argument('--motor', type=int, choices=range(1, 5), default=1)
    parser.add_argument('--observe', action='store_true', help='запросить выходы и телеметрию ESC во время теста')
    args = parser.parse_args()
    try:
        return run_test(args.execute, args.watch_parent, args.motor, args.observe)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(f'[ОТКАЗ] {error}', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
