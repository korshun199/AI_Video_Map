#!/usr/bin/env python3
"""Проверить SF, виртуальные стики и смену режима только в отдельном SITL."""

import argparse
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time

from yaw_sim import BINARIES, DEFAULTS, available_instance, owned_listener


ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / 'tmp' / 'handoff-sim'


def owned_udp(pid, port):
    """Разрешить отправку только когда UDP-порт принадлежит созданной модели."""
    try:
        sockets = set()
        for descriptor in list(Path(f'/proc/{pid}/fd').iterdir()):
            try:
                target = os.readlink(descriptor)
            except FileNotFoundError:
                # Дескриптор мог закрыться между перечислением и чтением.
                continue
            if target.startswith('socket:[') and target.endswith(']'):
                sockets.add(target[8:-1])
        matches = []
        for line in Path('/proc/net/udp').read_text().splitlines()[1:]:
            fields = line.split()
            _, port_hex = fields[1].split(':')
            if int(port_hex, 16) == port:
                matches.append(fields[9])
        return bool(matches) and all(inode in sockets for inode in matches)
    except (OSError, ValueError, IndexError):
        return False


def select_udp_port():
    """Выбрать свободный локальный UDP-порт для виртуального приёмника."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def simulate():
    """Сравнить виртуальные RC и MAVLink-команды, не подключаясь к плате."""
    from pymavlink import mavutil

    binary = BINARIES['471']
    if not binary.is_file() or not DEFAULTS.is_file():
        raise RuntimeError('не найдена локальная сборка SITL 4.7.1')
    BASE.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='run-', dir=BASE))
    defaults = folder / 'defaults.parm'
    overrides = {'FRAME_CLASS': '1', 'FRAME_TYPE': '12', 'RC_OPTIONS': '34', 'RC6_REVERSED': '0',
                 'RC6_OPTION': '0', 'RC_OVERRIDE_TIME': '3', 'FS_THR_ENABLE': '1',
                 'MAV_GCS_SYSID': '255', 'MAV_GCS_SYSID_HI': '0',
                 'RC7_OPTION': '0', 'FLTMODE_CH': '6', 'FLTMODE1': '4', 'FLTMODE2': '0', 'FLTMODE3': '0', 'FLTMODE4': '0', 'FLTMODE5': '0', 'FLTMODE6': '0', 'FLTMODE_GCSBLOCK': '16777215'}
    lines = DEFAULTS.read_text().splitlines()
    kept = [line for line in lines if line.split() and line.split()[0].rstrip(',') not in overrides]
    defaults.write_text('\n'.join(kept + [f'{key} {value}' for key, value in overrides.items()]) + '\n')
    instance, tcp_port = available_instance()
    udp_port = select_udp_port()
    logfile = folder / 'sitl.log'
    link = None
    with logfile.open('w') as log:
        sim = subprocess.Popen([str(binary), '--model', 'quad', '--home=-35.363261,149.165230,584,0',
                                '--instance', str(instance), '--rc-in-port', str(udp_port),
                                '--defaults=' + str(defaults)], cwd=folder, stdout=log,
                               stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if sim.poll() is not None:
                    raise RuntimeError(f'модель завершилась; журнал {logfile}')
                if owned_listener(sim.pid, tcp_port):
                    break
                time.sleep(.1)
            else:
                raise RuntimeError(f'модель не подтвердила свои локальные порты; журнал {logfile}')
            link = mavutil.mavlink_connection(f'tcp:127.0.0.1:{tcp_port}', source_system=255,
                                              autoreconnect=False)
            heartbeat = link.wait_heartbeat(timeout=20)
            if (heartbeat is None or heartbeat.get_srcSystem() != 1 or
                    heartbeat.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
                raise RuntimeError('модель не подтвердила исходный DISARM')
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if sim.poll() is not None:
                    raise RuntimeError('модель завершилась до запуска приёмника')
                if owned_udp(sim.pid, udp_port):
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('виртуальный приёмник не подтвердил свой локальный порт')
            target = (heartbeat.get_srcSystem(), heartbeat.get_srcComponent())
            for name in ('RC_OPTIONS', 'RC6_OPTION', 'RC6_REVERSED', 'RC_OVERRIDE_TIME', 'RC7_OPTION', 'FLTMODE_CH', 'FLTMODE1', 'FLTMODE6', 'FLTMODE_GCSBLOCK'):
                link.mav.param_request_read_send(*target, name.encode(), -1)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    message = link.recv_match(type='PARAM_VALUE', blocking=True, timeout=.2)
                    if message and message.param_id == name:
                        if abs(message.param_value - float(overrides[name])) > .01:
                            raise RuntimeError(f'параметр модели {name} не совпадает')
                        break
                else:
                    raise RuntimeError(f'нет параметра модели {name}')

            results = []
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                def stage(name, switch, expected, send_override=True):
                    """Сравнить команду пилота и БК в свежем RC_CHANNELS модели."""
                    print(f'[SITL] {name}', flush=True)
                    # Значения и назначение RC6 относятся исключительно к модели.
                    channels = [1400, 1500, 1000, 1500, 1100, switch, 1000, 1000]
                    packet = struct.pack('<8H', *channels)
                    deadline = time.monotonic() + 8
                    next_send = 0.0
                    matches = 0
                    while time.monotonic() < deadline:
                        now = time.monotonic()
                        if now >= next_send:
                            if sim.poll() is not None or not owned_udp(sim.pid, udp_port):
                                raise RuntimeError('порт приёмника больше не принадлежит модели')
                            receiver.sendto(packet, ('127.0.0.1', udp_port))
                            link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                                    mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
                            if send_override:
                                # Пилот = 1400, БК = 1600; RC6=1900 также проверяет
                                # что виртуальная команда не подменяет тумблер пилота.
                                link.mav.rc_channels_override_send(*target, 1600, 65535, 65535,
                                                                   65535, 65535, 1900, 65535, 65535)
                            link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                                       0, 65, 0, 0, 0, 0, 0, 0)
                            next_send = now + .15
                        message = link.recv_match(blocking=True, timeout=.1)
                        if message is None or (message.get_srcSystem(), message.get_srcComponent()) != target:
                            continue
                        if (message.get_type() == 'HEARTBEAT' and
                                message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
                            raise RuntimeError('модель неожиданно вооружена')
                        if message.get_type() == 'RC_CHANNELS':
                            matches = matches + 1 if message.chan1_raw == expected and message.chan6_raw == switch else 0
                            if matches >= 3:
                                results.append({'stage': name, 'pilot_ch1': 1400,
                                                'companion_ch1': 1600 if send_override else None,
                                                'switch_ch6': switch, 'observed_ch1': message.chan1_raw,
                                                'observed_ch6': message.chan6_raw, 'matches': matches})
                                print(f'[SITL] подтверждено: RC1={message.chan1_raw}, RC6={message.chan6_raw}', flush=True)
                                return
                    raise RuntimeError(f'{name}: ожидаемые свежие RC_CHANNELS не получены')

                stage('Пилот SF высокий, БК пытается управлять', 1900, 1400)
                stage('Авто SF низкий: RC override блокируется', 1000, 1400)
                print('[SITL] Выбор GUIDED переключателем в DISARM', flush=True)
                packet = struct.pack('<8H', 1400, 1500, 1000, 1500, 1100, 1000, 1000, 1000)
                settle = time.monotonic() + 1.5
                while time.monotonic() < settle:
                    receiver.sendto(packet, ('127.0.0.1', udp_port))
                    link.recv_match(blocking=True, timeout=.1)
                deadline = time.monotonic() + 30
                guided = False
                last = 0.0
                while time.monotonic() < deadline:
                    if time.monotonic() - last > .2:
                        if not owned_udp(sim.pid, udp_port):
                            raise RuntimeError('порт не принадлежит модели')
                        receiver.sendto(packet, ('127.0.0.1', udp_port))
                        link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS, mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
                        # GUIDED выбирает только виртуальный физический переключатель.
                        last = time.monotonic()
                    msg = link.recv_match(type='HEARTBEAT', blocking=True, timeout=.2)
                    if msg and msg.custom_mode == 4 and not msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                        guided = True
                        print('[SITL] GUIDED подтверждён', flush=True)
                        break
                if not guided:
                    raise RuntimeError('GUIDED не подтвердился')
                print('[SITL] Проверка приёма малой цели скорости в DISARM', flush=True)
                deadline = time.monotonic() + 4
                seen_target = False
                last = 0.0
                while time.monotonic() < deadline:
                    if time.monotonic() - last > .2:
                        if not owned_udp(sim.pid, udp_port):
                            raise RuntimeError('порт не принадлежит модели')
                        receiver.sendto(packet, ('127.0.0.1', udp_port))
                        link.mav.set_position_target_local_ned_send(0, *target, mavutil.mavlink.MAV_FRAME_LOCAL_NED,
                            3527, 0,0,0, .2,0,0, 0,0,0, 0,0)
                        link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,0,85,0,0,0,0,0,0)
                        last = time.monotonic()
                    msg = link.recv_match(type=['POSITION_TARGET_LOCAL_NED','HEARTBEAT'], blocking=True, timeout=.1)
                    if msg and msg.get_type() == 'HEARTBEAT' and msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                        raise RuntimeError('модель неожиданно вооружена')
                    if msg and msg.get_type() == 'POSITION_TARGET_LOCAL_NED' and abs(msg.vx-.2) < .02:
                        print('[SITL] Модель подтвердила цель скорости', msg.vx, flush=True)
                        seen_target = True
                        break
                if not seen_target:
                    raise RuntimeError('модель не подтвердила цель скорости в DISARM')
                stage('Промежуточный уровень SF', 1500, 1400)
                deadline = time.monotonic() + 4
                midpoint_manual = False
                while time.monotonic() < deadline:
                    receiver.sendto(struct.pack('<8H', 1400,1500,1000,1500,1100,1500,1000,1000), ('127.0.0.1', udp_port))
                    msg = link.recv_match(type='HEARTBEAT', blocking=True, timeout=.2)
                    if msg and msg.custom_mode == 0:
                        midpoint_manual = True
                        print('[SITL] Промежуточное SF: STABILIZE подтверждён', flush=True)
                        break
                if not midpoint_manual:
                    raise RuntimeError('промежуточное SF не вернуло STABILIZE')
                stage('Перехват SF высокий при командах БК', 1900, 1400)
                deadline = time.monotonic() + 4
                stable = False
                while time.monotonic() < deadline:
                    receiver.sendto(struct.pack('<8H', 1400,1500,1000,1500,1100,1900,1000,1000), ('127.0.0.1', udp_port))
                    msg = link.recv_match(type=['HEARTBEAT', 'RC_CHANNELS', 'STATUSTEXT'], blocking=True, timeout=.2)
                    if msg and msg.get_type() == 'HEARTBEAT': print('[SITL] mode', msg.custom_mode, flush=True)
                    if msg and msg.get_type() == 'STATUSTEXT': print('[SITL] notice', msg.text, flush=True)
                    if msg and msg.get_type() == 'HEARTBEAT' and msg.custom_mode == 0:
                        stable = True
                        print('[SITL] Переход на STABILIZE подтверждён', flush=True)
                        break
                if not stable:
                    raise RuntimeError('STABILIZE после перехвата не подтверждён')
                print('[SITL] Проверка повторного запроса GUIDED при SF ручное', flush=True)
                deadline = time.monotonic() + 4
                last = 0.0
                mode_guided = False
                while time.monotonic() < deadline:
                    if time.monotonic() - last > .2:
                        receiver.sendto(struct.pack('<8H', 1400,1500,1000,1500,1100,1900,1000,1000), ('127.0.0.1', udp_port))
                        link.mav.set_mode_send(target[0], mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 4)
                        last = time.monotonic()
                    msg = link.recv_match(type='HEARTBEAT', blocking=True, timeout=.1)
                    if msg and msg.custom_mode == 4:
                        mode_guided = True
                        print('[SITL] ОПАСНО: GUIDED включён при ручном SF', flush=True)
                        break
                if mode_guided:
                    raise RuntimeError('ручной SF не блокирует команды смены режима')
                stage('Пилот после прекращения команд БК', 1900, 1400, send_override=False)
            result = {'source': 'isolated_sitl_4.7.1', 'armed': False,
                      'flight_authorized': False, 'real_controller_tested': False,
                      'guided_mode_tested': True, 'gcs_guided_reentry_blocked': True, 'midpoint_manual_confirmed': True, 'guided_target_in_disarm': True, 'mission_tested': False, 'single_sf_channel': 6, 'stages': results}
            (folder / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
            print(f'[SITL] Результат: {folder / "result.json"}', flush=True)
            print('[SITL] Проверка режимов и RC в DISARM; не полёт и не проверка реального дрона.', flush=True)
            return 0
        finally:
            if link is not None:
                link.close()
            sim.terminate()
            try:
                sim.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sim.kill()
                sim.wait(timeout=5)


def main():
    """Запустить изолированный опыт и понятным образом сообщить об ошибке."""
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        return simulate()
    except (OSError, RuntimeError, ValueError, ImportError) as error:
        print(f'[ОШИБКА] SITL: {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
