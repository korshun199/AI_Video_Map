#!/usr/bin/env python3
"""Проверить позиционную готовность без GPS в отдельном ArduCopter SITL."""

import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time

from pymavlink import mavutil

from sf_one_channel_sim import owned_udp, select_udp_port
from yaw_sim import BINARIES, DEFAULTS, available_instance, owned_listener


ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / 'tmp' / 'sf-nogps-sim'
NO_GPS_PARAMS = {
    'FRAME_CLASS': '1', 'FRAME_TYPE': '12',
    # Оставить SITL GPS backend, но полностью убрать из него координаты/фиксы.
    'GPS1_TYPE': '2', 'SIM_GPS1_ENABLE': '0',
    'EK3_SRC1_POSXY': '0', 'EK3_SRC1_VELXY': '0', 'EK3_SRC1_VELZ': '0',
    'RC_OPTIONS': '32', 'RC_OVERRIDE_TIME': '3', 'FLTMODE_CH': '0',
    'FS_THR_ENABLE': '0',
    'FS_GCS_ENABLE': '5', 'FS_GCS_TIMEOUT': '5', 'FS_OPTIONS': '0',
    'MAV_GCS_SYSID': '255', 'MAV_GCS_SYSID_HI': '0',
}
XY_POSITION_FLAGS = (mavutil.mavlink.ESTIMATOR_POS_HORIZ_ABS |
                     mavutil.mavlink.ESTIMATOR_POS_HORIZ_REL)
XY_VELOCITY_FLAG = mavutil.mavlink.ESTIMATOR_VELOCITY_HORIZ


def prepare_defaults(folder):
    """Создать только локальный файл параметров для модели без GPS и ExternalNav."""
    if not DEFAULTS.is_file():
        raise RuntimeError(f'не найден файл стандартных SITL-параметров: {DEFAULTS}')
    defaults = folder / 'defaults-no-gps.parm'
    original = DEFAULTS.read_text().splitlines()
    retained = [line for line in original
                if line.split() and line.split()[0].rstrip(',') not in NO_GPS_PARAMS]
    defaults.write_text('\n'.join(retained + [f'{name} {value}'
                                               for name, value in NO_GPS_PARAMS.items()]) + '\n')
    return defaults


def read_parameter(link, target, name):
    """Прочитать один параметр локальной модели и вернуть его число."""
    link.mav.param_request_read_send(*target, name.encode(), -1)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        message = link.recv_match(type='PARAM_VALUE', blocking=True, timeout=.2)
        if (message and (message.get_srcSystem(), message.get_srcComponent()) == target
                and message.param_id == name):
            return float(message.param_value)
    raise RuntimeError(f'SITL не вернул параметр {name}')


def send_gcs_heartbeat(link):
    """Поддерживать только локальный виртуальный GCS heartbeat."""
    link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                            mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                            mavutil.mavlink.MAV_STATE_ACTIVE)


def send_neutral_rc(link, receiver, sim, udp_port, target, pwm=1500):
    """Поддерживать нейтральный виртуальный RC-вход только для своего SITL."""
    if sim.poll() is not None or not owned_udp(sim.pid, udp_port):
        raise RuntimeError('локальный виртуальный RC-порт перестал принадлежать SITL')
    channels = (1500, 1500, 1000, 1500, 1500, pwm, 1000, 1000)
    packet = struct.pack('<8H', *channels)
    receiver.sendto(packet, ('127.0.0.1', udp_port))
    link.mav.rc_channels_override_send(*target, *channels)


def inspect_no_gps(link, receiver, sim, udp_port, target):
    """Дождаться здоровой ориентации/высоты и подтвердить отсутствие GPS и XY."""
    ekf_type = read_parameter(link, target, 'AHRS_EKF_TYPE')
    required_flags = (mavutil.mavlink.ESTIMATOR_ATTITUDE |
                      mavutil.mavlink.ESTIMATOR_VELOCITY_VERT |
                      mavutil.mavlink.ESTIMATOR_POS_VERT_ABS |
                      mavutil.mavlink.ESTIMATOR_CONST_POS_MODE)
    deadline = time.monotonic() + 70
    next_send = 0.0
    next_status_request = 0.0
    last_flags = None
    max_fix_type = 0
    last_progress = 0.0
    healthy_since = None
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_send:
            if sim.poll() is not None or not owned_udp(sim.pid, udp_port):
                raise RuntimeError('SITL завершился до чтения статуса EKF')
            send_neutral_rc(link, receiver, sim, udp_port, target)
            send_gcs_heartbeat(link)
            next_send = now + .2
        if now >= next_status_request:
            # Запросить EKF-отчёт явно: поток EXTRA3 не включается этой моделью.
            link.mav.command_long_send(
                *target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0,
                mavutil.mavlink.MAVLINK_MSG_ID_EKF_STATUS_REPORT,
                0, 0, 0, 0, 0, 0)
            next_status_request = now + 1.0
        message = link.recv_match(type=['EKF_STATUS_REPORT', 'GPS_RAW_INT'],
                                  blocking=True, timeout=.2)
        if message is None or (message.get_srcSystem(), message.get_srcComponent()) != target:
            continue
        if message.get_type() == 'GPS_RAW_INT':
            max_fix_type = max(max_fix_type, int(message.fix_type))
        elif message.get_type() == 'EKF_STATUS_REPORT':
            last_flags = int(message.flags)
            if now - last_progress >= 5:
                print(f'[SITL] ожидание EKF: flags={last_flags}; GPS fix={max_fix_type}',
                      flush=True)
                last_progress = now
            ready_flags = last_flags & required_flags == required_flags
            no_xy = not last_flags & XY_POSITION_FLAGS
            if max_fix_type <= 1 and ready_flags and no_xy:
                if healthy_since is None:
                    healthy_since = now
                if now - healthy_since < 30:
                    continue
                result = {'gps_max_fix_type': max_fix_type,
                          'ekf_flags': last_flags,
                          'ekf_type': int(ekf_type),
                          'required_flags': required_flags,
                          'ekf_stable_seconds': int(now - healthy_since),
                          'healthy_attitude_and_vertical_estimate': True,
                          'horizontal_position_valid': False,
                          'horizontal_velocity_flag_present': bool(
                              last_flags & XY_VELOCITY_FLAG)}
                print(f'[SITL] GPS fix={max_fix_type}; EKF flags={last_flags}; '
                      f'горизонтальной позиции нет; флаг скорости XY='
                      f'{result["horizontal_velocity_flag_present"]}', flush=True)
                return result
            healthy_since = None
    raise RuntimeError(f'не сформировался здоровый EKF без XY-позиции SITL; '
                       f'GPS fix={max_fix_type}, EKF flags={last_flags}, '
                       f'требовались={required_flags}')


def request_mode(link, receiver, sim, udp_port, target, mode, label, armed_expected):
    """Запросить режим локальной модели и вернуть наблюдённый HEARTBEAT/STATUSTEXT."""
    print(f'[SITL] Запрос {label} в модели', flush=True)
    link.mav.set_mode_send(target[0], mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                           mode)
    deadline = time.monotonic() + 8
    messages = []
    observed_mode = None
    observed_armed = None
    samples = []
    while time.monotonic() < deadline:
        send_neutral_rc(link, receiver, sim, udp_port, target)
        send_gcs_heartbeat(link)
        message = link.recv_match(type=['HEARTBEAT', 'STATUSTEXT'],
                                  blocking=True, timeout=.2)
        if (message and (message.get_srcSystem(), message.get_srcComponent()) == target):
            if message.get_type() == 'STATUSTEXT':
                messages.append(message.text)
            else:
                observed_mode = int(message.custom_mode)
                observed_armed = bool(message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                sample = {'mode': observed_mode, 'armed': observed_armed}
                if not samples or samples[-1] != sample:
                    samples.append(sample)
                if observed_mode == mode and observed_armed == armed_expected:
                    print(f'[SITL] {label} подтверждён; armed={observed_armed}', flush=True)
                    return {'mode': observed_mode, 'armed': observed_armed,
                            'accepted': True, 'samples': samples,
                            'statustext': messages}
    return {'mode': observed_mode, 'armed': observed_armed,
            'accepted': False, 'samples': samples, 'statustext': messages}


def arm_stabilize(link, receiver, sim, udp_port, target):
    """Вооружить только виртуальную модель в STABILIZE и подтвердить её состояние."""
    print('[SITL] Виртуальный ARM в STABILIZE для проверки перехвата в полёте', flush=True)
    link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                               0, 1, 0, 0, 0, 0, 0, 0)
    deadline = time.monotonic() + 4
    armed = False
    messages = []
    command_result = None
    next_send = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_send:
            send_neutral_rc(link, receiver, sim, udp_port, target)
            send_gcs_heartbeat(link)
            next_send = now + .2
        message = link.recv_match(type=['HEARTBEAT', 'COMMAND_ACK', 'STATUSTEXT'],
                                  blocking=True, timeout=.2)
        if message is None or (message.get_srcSystem(), message.get_srcComponent()) != target:
            continue
        if message.get_type() == 'HEARTBEAT':
            armed = bool(message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            if armed:
                link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                           0, 0, 0, 0, 0, 0, 0, 0)
        elif message.get_type() == 'COMMAND_ACK' and message.command == mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
            command_result = int(message.result)
        elif message.get_type() == 'STATUSTEXT':
            messages.append(message.text)
        if armed:
            break
    print(f'[SITL] ARM в STABILIZE: armed={armed}; COMMAND_ACK={command_result}; '
          f'сообщения={messages[-4:]}', flush=True)
    return {'armed': armed, 'arm_result': command_result, 'statustext': messages}


def disarm_virtual(link, receiver, sim, udp_port, target):
    """Снять ARM с модели после эксперимента и дождаться DISARM по HEARTBEAT."""
    link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                               0, 0, 0, 0, 0, 0, 0, 0)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        send_neutral_rc(link, receiver, sim, udp_port, target)
        send_gcs_heartbeat(link)
        message = link.recv_match(type='HEARTBEAT', blocking=True, timeout=.2)
        if (message and (message.get_srcSystem(), message.get_srcComponent()) == target
                and not message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            print('[SITL] DISARM модели подтверждён', flush=True)
            return True
    return False


def simulate():
    """Запустить изолированный SITL, исключив физические устройства и соединения."""
    binary = BINARIES['471']
    if not binary.is_file():
        raise RuntimeError(f'не найдена локальная модель ArduCopter 4.7.1: {binary}')
    RESULTS.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='run-', dir=RESULTS))
    defaults = prepare_defaults(folder)
    instance, tcp_port = available_instance()
    udp_port = select_udp_port()
    log_path = folder / 'sitl.log'
    sim = None
    link = None
    result = {'source': 'isolated_sitl_4.7.1', 'gps_disabled': True,
              'externalnav_sent': False, 'real_controller_tested': False,
              'flight_authorized': False, 'mission_tested': False}
    with log_path.open('w') as log:
        sim = subprocess.Popen([str(binary), '--model', 'quad',
                                '--home=-35.363261,149.165230,584,0',
                                '--instance', str(instance), '--rc-in-port', str(udp_port),
                                '--defaults=' + str(defaults)], cwd=folder,
                               stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if sim.poll() is not None:
                    raise RuntimeError(f'SITL завершился; журнал {log_path}')
                if owned_listener(sim.pid, tcp_port):
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('SITL не подтвердил свой локальный TCP-порт')
            link = mavutil.mavlink_connection(f'tcp:127.0.0.1:{tcp_port}',
                                              source_system=255, autoreconnect=False)
            heartbeat = link.wait_heartbeat(timeout=20)
            if (heartbeat is None or heartbeat.get_srcSystem() != 1 or
                    heartbeat.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
                raise RuntimeError('модель не подтвердила исходный DISARM')
            target = (heartbeat.get_srcSystem(), heartbeat.get_srcComponent())
            for name, value in NO_GPS_PARAMS.items():
                actual = read_parameter(link, target, name)
                if abs(actual - float(value)) > .01:
                    raise RuntimeError(f'параметр модели {name}: ожидалось {value}, получено {actual}')
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                result['no_gps_ekf'] = inspect_no_gps(link, receiver, sim, udp_port, target)
                if result['no_gps_ekf']['horizontal_position_valid']:
                    raise RuntimeError('в модели неожиданно есть позиция XY')
                result['guided_disarmed'] = request_mode(
                    link, receiver, sim, udp_port, target, 4, 'GUIDED в DISARM', False)
                result['stabilize_disarmed'] = request_mode(
                    link, receiver, sim, udp_port, target, 0, 'STABILIZE в DISARM', False)
                if not result['stabilize_disarmed']['accepted']:
                    result['outcome'] = 'INCONCLUSIVE: не удалось подтвердить STABILIZE в DISARM'
                else:
                    result['stabilize_arm'] = arm_stabilize(link, receiver, sim,
                                                           udp_port, target)
                    if not result['stabilize_arm']['armed']:
                        result['outcome'] = 'INCONCLUSIVE: SITL не удалось ARM в STABILIZE'
                    else:
                        result['guided_inflight'] = request_mode(
                            link, receiver, sim, udp_port, target, 4,
                            'переход в GUIDED без позиции при ARMED', True)
                        result['disarm_confirmed'] = disarm_virtual(
                            link, receiver, sim, udp_port, target)
                        if not result['disarm_confirmed']:
                            raise RuntimeError('после виртуального ARM не подтвердился DISARM')
                        status = ' '.join(result['guided_inflight']['statustext']).lower()
                        position_reason = any(word in status for word in
                                              ('position', 'ekf', 'location'))
                        stayed_manual_armed = (
                            result['guided_inflight']['mode'] == 0 and
                            result['guided_inflight']['armed'] is True)
                        if (not result['guided_inflight']['accepted'] and
                                stayed_manual_armed and position_reason):
                            result['outcome'] = ('PASS: GUIDED отклонён из ARMED без позиции; '
                                                 'модель вернулась в DISARM')
                        elif any(sample['mode'] == 4 and sample['armed']
                                 for sample in result['guided_inflight']['samples']):
                            result['outcome'] = ('FAIL: GUIDED принят без позиции; '
                                                 'модель возвращена в DISARM')
                        elif (result['guided_inflight']['mode'] == 4 and
                              result['guided_inflight']['armed'] is False and
                              position_reason):
                            result['outcome'] = ('NO-GO: без позиции запрос GUIDED завершился '
                                                 'с DISARM; так лететь нельзя')
                        elif not result['guided_inflight']['armed']:
                            result['outcome'] = ('INCONCLUSIVE: контроллер сам снял ARM '
                                                 'во время попытки перехода')
                        else:
                            result['outcome'] = ('INCONCLUSIVE: переход отклонён, '
                                                 'но причина позиции не подтверждена сообщением')
            result_path = folder / 'result.json'
            result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
            print(f'[SITL] Итог: {result_path}', flush=True)
            print(f"[SITL] {result['outcome']}; это не проверка физического аппарата.", flush=True)
            return 0 if result['outcome'].startswith('PASS:') else 2
        finally:
            if link is not None:
                link.close()
            if sim is not None and sim.poll() is None:
                sim.terminate()
                try:
                    sim.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    sim.kill()
                    sim.wait(timeout=5)


def main():
    """Показать понятную ошибку и запустить только локальную модель."""
    try:
        return simulate()
    except (OSError, RuntimeError, ValueError, ImportError) as error:
        print(f'[ОШИБКА] SITL no-GPS: {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
