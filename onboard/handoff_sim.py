#!/usr/bin/env python3
"""Проверить приоритет виртуального RC-пилота только в отдельном SITL."""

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
    overrides = {'FRAME_CLASS': '1', 'FRAME_TYPE': '12', 'RC_OPTIONS': '32',
                 'RC6_OPTION': '46', 'RC_OVERRIDE_TIME': '3', 'FS_THR_ENABLE': '1',
                 'MAV_GCS_SYSID': '255', 'MAV_GCS_SYSID_HI': '0',
                 'FLTMODE_CH': '5', 'FLTMODE1': '0'}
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
            for name in ('RC_OPTIONS', 'RC6_OPTION', 'RC_OVERRIDE_TIME'):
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

                stage('Пилот, БК пытается управлять', 1000, 1400)
                stage('Разрешение автоматических RC-команд', 1900, 1600)
                stage('Перехват: БК продолжает слать команды', 1000, 1400)
                stage('Пилот после прекращения команд БК', 1000, 1400, send_override=False)
            result = {'source': 'isolated_sitl_4.7.1', 'armed': False,
                      'flight_authorized': False, 'real_controller_tested': False,
                      'guided_mode_tested': False, 'mission_tested': False, 'stages': results}
            (folder / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
            print(f'[SITL] Результат: {folder / "result.json"}', flush=True)
            print('[SITL] Это проверка виртуальных RC-каналов в DISARM, не полёт и не проверка реального дрона.', flush=True)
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
