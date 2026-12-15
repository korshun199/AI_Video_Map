#!/usr/bin/env python3
"""Измерить команды моторам при газе и рыскании ТОЛЬКО в локальном SITL."""

import argparse
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from heartbeat import ControlFreshness

ROOT = Path(__file__).resolve().parent.parent
BINARIES = {
    '471': ROOT / 'tmp/preflight-sitl-build/sitl/bin/arducopter',
    'dev': ROOT / 'tmp/yaw-sitl-dev/arducopter',
}
DEFAULTS = ROOT / 'tmp/ardupilot471-qmc/Tools/autotest/default_params/copter.parm'
BASE = ROOT / 'tmp/yaw-sim'


def available_instance():
    """Найти свободный локальный порт, не подключаясь к чужим устройствам."""
    for number in range(120, 200):
        port = 5760 + number * 10
        with socket.socket() as test:
            try:
                test.bind(('127.0.0.1', port))
                return number, port
            except OSError:
                continue
    raise RuntimeError('не найден свободный локальный порт симулятора')


def compare(left, right):
    """Сравнить команды диагональным парам для проверяемой схемы BetaFlightX."""
    if len(left) != 4 or len(right) != 4:
        raise ValueError('ожидались четыре выхода моторов')
    def difference(values):
        """Оценить относительную команду моторам с противоположным вращением."""
        return (values[1] + values[2] - values[0] - values[3]) / 2
    return {'left_pair_delta': difference(left), 'right_pair_delta': difference(right),
            'opposite_response': difference(left) < -5 and difference(right) > 5}


def owned_listener(pid, port):
    """Проверить, что локальным портом владеет именно запущенный SITL."""
    sockets = set()
    try:
        for descriptor in Path(f'/proc/{pid}/fd').iterdir():
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            if target.startswith('socket:[') and target.endswith(']'):
                sockets.add(target[8:-1])
        for line in Path('/proc/net/tcp').read_text().splitlines()[1:]:
            fields = line.split()
            address, port_hex = fields[1].split(':')
            if (int(port_hex, 16) == port and fields[3] == '0A'
                    and address in ('00000000', '0100007F') and fields[9] in sockets):
                return True
    except (OSError, ValueError, IndexError):
        return False
    return False


def simulate(version, watchdog=False):
    """Создать собственный SITL-процесс и собрать только его виртуальные выходы."""
    from pymavlink import mavutil

    binary = BINARIES[version]
    if not binary.is_file() or not DEFAULTS.is_file():
        raise RuntimeError(f'не найдена сборка симулятора: {binary}')
    BASE.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=version + '-', dir=BASE))
    config = folder / 'defaults.parm'
    # Это параметры отдельного симулятора, ни одна реальная плата не меняется.
    overrides = {'FRAME_CLASS': '1', 'FRAME_TYPE': '12', 'RC_OPTIONS': '1',
                 'ARMING_SKIPCHK': '64', 'FS_THR_ENABLE': '0',
                 'FS_GCS_ENABLE': '5', 'FS_GCS_TIMEOUT': '5',
                 'FS_OPTIONS': '0', 'RC_OVERRIDE_TIME': '3'}
    lines = DEFAULTS.read_text().splitlines()
    kept = [line for line in lines if line.split() and line.split()[0].rstrip(',') not in overrides]
    config.write_text('\n'.join(kept + [f'{k} {v}' for k, v in overrides.items()]) + '\n')
    instance, port = available_instance()
    log_path = folder / 'sitl.log'
    log = log_path.open('w')
    process = subprocess.Popen([str(binary), '--model', 'quad', '--home=-35.363261,149.165230,584,0',
                                '--instance', str(instance), '--defaults=' + str(config)],
                               cwd=folder, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    link = None
    arm_sent = False
    sim_disarmed = False
    try:
        # Подключаться можно только к только что запущенному локальному SITL.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f'SITL завершился; журнал: {log_path}')
            if (log_path.exists() and f'SERIAL0 on TCP port {port}' in log_path.read_text(errors='replace')
                    and owned_listener(process.pid, port)):
                break
            time.sleep(.1)
        else:
            raise RuntimeError('SITL не открыл собственный локальный порт')
        link = mavutil.mavlink_connection(f'tcp:127.0.0.1:{port}', source_system=255, autoreconnect=False)
        heartbeat = link.wait_heartbeat(timeout=20)
        if heartbeat is None or heartbeat.get_srcSystem() != 1 or heartbeat.custom_mode != 0:
            raise RuntimeError('симулятор не отвечает в режиме Stabilize')
        target = (heartbeat.get_srcSystem(), heartbeat.get_srcComponent())
        # Значения порогов демонстрационные и относятся только к частоте SITL.
        control_freshness = ControlFreshness(command_timeout=.5, feedback_timeout=1.0)

        def heartbeat_gcs():
            """Поддержать локальный канал стендовой модели."""
            link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                    mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                                    mavutil.mavlink.MAV_STATE_ACTIVE)

        def override(throttle, yaw):
            """Подать только в SITL виртуальные нейтральные каналы, газ и рыскание."""
            link.mav.rc_channels_override_send(*target, 1500, 1500, throttle, yaw,
                                                65535, 65535, 65535, 65535)
            control_freshness.record_command(time.monotonic())

        last_control = [0.0]

        def update_control(throttle, yaw):
            """Ограничить передачу виртуальных команд частотой 10 Гц."""
            now = time.monotonic()
            if now - last_control[0] >= .1:
                override(throttle, yaw)
                heartbeat_gcs()
                last_control[0] = now

        for name, value in overrides.items():
            link.mav.param_request_read_send(*target, name.encode(), -1)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                heartbeat_gcs()
                msg = link.recv_match(type='PARAM_VALUE', blocking=True, timeout=.2)
                if msg and msg.param_id == name:
                    if abs(msg.param_value - float(value)) > .01:
                        raise RuntimeError(f'параметр модели {name} не совпадает')
                    break
            else:
                raise RuntimeError(f'нет параметра модели {name}')
        for name, expected in (('RCMAP_ROLL', 1), ('RCMAP_PITCH', 2),
                               ('RCMAP_THROTTLE', 3), ('RCMAP_YAW', 4)):
            link.mav.param_request_read_send(*target, name.encode(), -1)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                heartbeat_gcs()
                msg = link.recv_match(type='PARAM_VALUE', blocking=True, timeout=.2)
                if msg and msg.param_id == name:
                    if msg.param_value != expected:
                        raise RuntimeError(f'другое назначение модельного канала {name}')
                    break
            else:
                raise RuntimeError(f'нет назначения канала {name}')
        link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
                                   0, mavutil.mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW, 100000, 0, 0, 0, 0, 0)
        link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
                                   0, mavutil.mavlink.MAVLINK_MSG_ID_RC_CHANNELS, 100000, 0, 0, 0, 0, 0)
        deadline = time.monotonic() + 30
        next_request = 0.0
        prearm = False
        while time.monotonic() < deadline:
            update_control(1000, 1500)
            if time.monotonic() >= next_request:
                link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                           0, 1, 0, 0, 0, 0, 0, 0)
                next_request = time.monotonic() + 1
            msg = link.recv_match(blocking=True, timeout=.1)
            bit = 268435456
            if msg and msg.get_type() == 'SYS_STATUS':
                prearm = bool(msg.onboard_control_sensors_present & bit and
                              msg.onboard_control_sensors_enabled & bit and
                              msg.onboard_control_sensors_health & bit)
                if prearm:
                    break
        if not prearm:
            raise RuntimeError('симулятор не прошёл PreArm')
        arm_sent = True
        link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 0, 0, 0, 0, 0, 0)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            update_control(1000, 1500)
            msg = link.recv_match(blocking=True, timeout=.2)
            if msg and msg.get_type() == 'STATUSTEXT':
                print(f'[SITL] {msg.text}', flush=True)
            if msg and msg.get_type() == 'COMMAND_ACK' and msg.command == mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
                print(f'[SITL] ARM ACK={msg.result}', flush=True)
            if msg and msg.get_type() == 'HEARTBEAT' and msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                break
        else:
            raise RuntimeError('симулятор не подтвердил ARM')
        stages = [('idle', 1000, 1500, 3), ('low_1050', 1050, 1500, 3),
                  ('low_1100', 1100, 1500, 3), ('low_1200', 1200, 1500, 3),
                  ('left', 1200, 1400, 3), ('right', 1200, 1600, 3)]
        results = {}
        for name, throttle, yaw, duration in stages:
            print(f'[SITL] {name}: RC throttle={throttle}, yaw={yaw}', flush=True)
            deadline = time.monotonic() + duration
            samples = []
            while time.monotonic() < deadline:
                update_control(throttle, yaw)
                stop = time.monotonic() + .1
                while time.monotonic() < stop:
                    msg = link.recv_match(blocking=True, timeout=.02)
                    if msg and msg.get_type() == 'SERVO_OUTPUT_RAW':
                        control_freshness.record_feedback(time.monotonic())
                        samples.append((time.monotonic(), [msg.servo1_raw, msg.servo2_raw,
                                                          msg.servo3_raw, msg.servo4_raw]))
            recent = [row for stamp, row in samples if stamp >= deadline - 1]
            if len(recent) < 3:
                raise RuntimeError(f'недостаточно свежих выходов модели на этапе {name}')
            medians = [round(statistics.median(row[i] for row in recent), 1) for i in range(4)]
            results[name] = {'rc_throttle': throttle, 'rc_yaw': yaw, 'servo_pwm': medians,
                             'samples': len(recent)}
            print(f'[SITL] {name}: команды моторам {medians}', flush=True)
        comparison = compare(results['left']['servo_pwm'], results['right']['servo_pwm'])
        # Потеря обновлений управления при продолжающемся heartbeat — только в SITL.
        print('[SITL] Проверка: команды прекратились, heartbeat ' +
              ('остановлен вместе с ними.' if watchdog else 'продолжает идти.'), flush=True)
        duration = 10 if watchdog else 6
        deadline = time.monotonic() + duration
        next_heartbeat = 0.0
        loss_outputs = []
        loss_channels = []
        loss_armed = None
        loss_mode = None
        loss_status = []
        heartbeat_stopped_due_stale = False
        while time.monotonic() < deadline:
            if time.monotonic() >= next_heartbeat:
                if not watchdog or control_freshness.healthy(time.monotonic()):
                    heartbeat_gcs()
                else:
                    heartbeat_stopped_due_stale = True
                next_heartbeat = time.monotonic() + 1
            msg = link.recv_match(blocking=True, timeout=.1)
            if msg is None:
                continue
            if msg.get_type() == 'HEARTBEAT':
                loss_armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                loss_mode = msg.custom_mode
            elif msg.get_type() == 'STATUSTEXT' and msg.text and msg.text not in loss_status:
                loss_status.append(msg.text)
            elif msg.get_type() == 'SERVO_OUTPUT_RAW':
                control_freshness.record_feedback(time.monotonic())
            if time.monotonic() >= deadline - 1:
                if msg.get_type() == 'SERVO_OUTPUT_RAW':
                    loss_outputs.append([msg.servo1_raw, msg.servo2_raw, msg.servo3_raw, msg.servo4_raw])
                elif msg.get_type() == 'RC_CHANNELS':
                    loss_channels.append([msg.chan3_raw, msg.chan4_raw])
        if len(loss_outputs) < 3 or not loss_channels or loss_armed is None:
            raise RuntimeError('недостаточно свежих данных модели после потери управления')
        loss = {'seconds_without_override': duration, 'gcs_heartbeat_continued': not watchdog,
                'heartbeat_stopped_due_stale': heartbeat_stopped_due_stale,
                'armed': loss_armed, 'mode': loss_mode, 'status': loss_status,
                'servo_pwm': [round(statistics.median(row[i] for row in loss_outputs), 1) for i in range(4)],
                'rc_throttle_yaw': loss_channels[-1]}
        print(f'[SITL] После потери команд: {loss}', flush=True)
        if watchdog and (not heartbeat_stopped_due_stale
                         or not any('failsafe' in text.lower() and 'gcs' in text.lower() for text in loss_status)
                         or (loss_armed and loss_mode != 9)):
            raise RuntimeError('модель не подтвердила GCS failsafe и LAND либо DISARM')
        override(1000, 1500)
        # SITL может считать модель взлетевшей; дождаться посадки и обычного DISARM.
        deadline = time.monotonic() + 30
        disarmed = False
        next_disarm = 0.0
        while time.monotonic() < deadline:
            update_control(1000, 1500)
            if time.monotonic() >= next_disarm:
                link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                           0, 0, 0, 0, 0, 0, 0, 0)
                next_disarm = time.monotonic() + 1
            msg = link.recv_match(blocking=True, timeout=.2)
            if msg and msg.get_type() == 'STATUSTEXT' and ('disarm' in msg.text.lower() or 'land' in msg.text.lower()):
                print(f'[SITL] {msg.text}', flush=True)
            if msg and msg.get_type() == 'HEARTBEAT' and not msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                disarmed = True
                break
        if not disarmed:
            raise RuntimeError('симулятор не подтвердил DISARM')
        sim_disarmed = True
        result = {'source': 'SITL', 'version': version, 'frame_type': 12, 'watchdog_scenario': watchdog,
                  'simulated_no_receiver': True, 'stages': results, 'comparison': comparison,
                  'loss_of_control_updates': loss, 'sim_disarm_confirmed': True,
                  'real_motors_verified': False, 'flight_authorized': False}
        (folder / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
        print(f'[SITL] Результат: {folder / "result.json"}', flush=True)
        if not comparison['opposite_response']:
            raise RuntimeError('противоположная реакция виртуальных выходов не подтверждена')
        return 0
    finally:
        if link is not None:
            if arm_sent and not sim_disarmed:
                try:
                    for _ in range(5):
                        link.mav.rc_channels_override_send(1, 1, 1500, 1500, 1000, 1500,
                                                           65535, 65535, 65535, 65535)
                        link.mav.command_long_send(1, 1, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                                   0, 0, 0, 0, 0, 0, 0, 0)
                        time.sleep(.1)
                except OSError:
                    pass
            link.close()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        log.close()


def main():
    """Выбрать только одну из локальных сборок симулятора."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dev', action='store_true', help='предварительный SITL 4.8-dev')
    parser.add_argument('--watchdog', action='store_true', help='потеря команд останавливает heartbeat в SITL')
    args = parser.parse_args()
    try:
        return simulate('dev' if args.dev else '471', args.watchdog)
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        print(f'[SITL] ОШИБКА: {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
