#!/usr/bin/env python3
"""Отдельный стендовый тест Orange Pi ↔ TBF81 по UART4/MAVLink."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

import check

ROOT = Path(__file__).resolve().parent.parent
REMOTE = '/home/work/AI_Video_Map1'
FOLDER = Path(REMOTE) / 'tmp' / 'check-uart'
DEVICE = '/dev/ttyS4'
NODE = Path('/proc/device-tree/serial@feb70000')
PIN_GROUP = Path('/proc/device-tree/pinctrl/uart4/uart4m0-xfer/phandle')
TTY_NODE = Path('/sys/class/tty/ttyS4/device/of_node')
BAUD = 57600
FILES = (*check.FILES, 'check_uart.py')
EXPECTED = {'SERIAL1_PROTOCOL': 2, 'SERIAL1_BAUD': 57, 'SERIAL1_OPTIONS': 0}


def uart_yaw_step(deadzone, maximum):
    """Выбрать минимальное разрешённое отклонение yaw только для UART-стенда."""
    if (isinstance(deadzone, bool) or not isinstance(deadzone, int) or
            isinstance(maximum, bool) or not isinstance(maximum, int) or
            deadzone < 0 or maximum < 10 or deadzone >= maximum):
        raise RuntimeError('небезопасная или недоступная мёртвая зона yaw')
    step = max(10, deadzone + 1)
    if step > maximum:
        raise RuntimeError('минимальный шаг yaw выходит за разрешённый диапазон')
    print(f'[Стенд] Yaw: мёртвая зона={deadzone}, шаг={step}, предел шага={maximum}.', flush=True)
    return step


def verify_binding(node=NODE, group=PIN_GROUP, tty_node=TTY_NODE):
    """Проверить, что активный ttyS4 относится к UART4 с назначением M0."""
    try:
        if (node / 'status').read_bytes().rstrip(b'\0') not in (b'okay', b'ok'):
            raise RuntimeError('UART4 выключен; overlay uart4-m0 ещё не включён')
        selected = (node / 'pinctrl-0').read_bytes()
        phandle = group.read_bytes()
        if (len(phandle) != 4 or len(selected) % 4 != 0 or
                phandle not in [selected[i:i + 4] for i in range(0, len(selected), 4)]):
            raise RuntimeError('у UART4 не подтверждён набор контактов M0')
        if tty_node.resolve(strict=True) != node.resolve(strict=True):
            raise RuntimeError('ttyS4 указывает на другой контроллер')
    except OSError as error:
        raise RuntimeError('не удалось проверить устройство и назначение UART4') from error


def find_uart():
    """Найти единственный предусмотренный UART4 и не занимать UART ESP32."""
    port = Path(DEVICE)
    if not port.is_char_device():
        raise RuntimeError('нет /dev/ttyS4: UART4 пока не включён')
    verify_binding()
    if not os.access(DEVICE, os.R_OK | os.W_OK):
        raise RuntimeError('нет доступа к /dev/ttyS4')
    try:
        used = subprocess.run(['fuser', DEVICE], capture_output=True, timeout=2)
        getty = subprocess.run(['systemctl', 'is-active', '--quiet', 'serial-getty@ttyS4.service'],
                               capture_output=True, timeout=3)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError('не удалось проверить занятость UART4') from error
    if used.returncode != 1:
        raise RuntimeError('UART4 занят или его занятость не определена')
    if getty.returncode not in (3, 4):
        raise RuntimeError('UART4 занят системной консолью или её состояние неизвестно')
    return DEVICE


def verify_uart_params(connection, target, mavutil):
    """Проверить двусторонний обмен и настройки UART1 без записи параметров."""
    import preflight_scan

    values = {}
    for name, expected in EXPECTED.items():
        for _ in range(3):
            connection.mav.param_request_read_send(*target, name.encode('ascii'), -1)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                # В полном тесте эта функция также контролирует зелёный сигнал.
                preflight_scan.temperature()
                message = connection.recv_match(blocking=True, timeout=.1)
                if message is None or (message.get_srcSystem(), message.get_srcComponent()) != target:
                    continue
                if (message.get_type() == 'HEARTBEAT' and
                        message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
                    raise RuntimeError('полётник вооружён до проверки UART')
                if message.get_type() == 'PARAM_VALUE' and message.param_id == name:
                    value = message.param_value
                    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                            not math.isfinite(value) or value != expected):
                        raise RuntimeError(f'{name}: получено {value}, ожидалось {expected}')
                    values[name] = value
                    break
            if name in values:
                break
        if name not in values:
            raise RuntimeError(f'нет ответа на запрос {name} по UART4')
    print('[UART] Ответы получены: MAVLink2, 57600 бод, SERIAL1_OPTIONS=0.', flush=True)
    return values


@contextlib.contextmanager
def uart_transport():
    """Подменить транспорт только в процессе отдельного UART-теста."""
    import preflight_scan
    import yaw_bench_v2
    from pymavlink import mavutil

    original_connection = mavutil.mavlink_connection
    original_scan_port, original_yaw_port = preflight_scan.find_port, yaw_bench_v2.find_port
    original_scan_profile = preflight_scan.read_profile
    original_yaw_profile = yaw_bench_v2.read_profile
    original_yaw_step = yaw_bench_v2.powered_yaw_step

    def connect_uart(device, *args, **kwargs):
        """Открыть UART4 и объявить БК до ожидания ответа полётника."""
        if str(device) != DEVICE or args:
            raise RuntimeError('запрещено открывать другой порт через UART-адаптер')
        if kwargs.get('baud') not in (115200, BAUD):
            raise RuntimeError('неожиданная скорость UART')
        kwargs['baud'] = BAUD
        kwargs.setdefault('source_component', mavutil.mavlink.MAV_COMP_ID_ONBOARD_COMPUTER)
        connection = original_connection(device, **kwargs)

        def announce():
            """Объявить БК без команд управления и изменения параметров."""
            connection.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_ONBOARD_CONTROLLER,
                                          mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                                          mavutil.mavlink.MAV_STATE_ACTIVE)

        try:
            # Некоторые сборки начинают передачу только после входящего MAVLink.
            announce()
            original_wait = connection.wait_heartbeat

            def wait_heartbeat(blocking=True, timeout=None):
                """Повторять объявление, пока полётник запускается, в пределах тайм-аута."""
                if not blocking:
                    return original_wait(blocking=False, timeout=timeout)
                deadline = None if timeout is None else time.monotonic() + max(0, timeout)
                while deadline is None or time.monotonic() < deadline:
                    announce()
                    remaining = 1.0 if deadline is None else min(1.0, max(0, deadline - time.monotonic()))
                    result = original_wait(blocking=True, timeout=remaining)
                    if result is not None:
                        return result
                return None

            connection.wait_heartbeat = wait_heartbeat
        except BaseException:
            connection.close()
            raise
        return connection

    def checked_profile(original):
        """Сохранить прежние проверки и дополнить их проверкой UART1."""
        def read(connection, target, mavlink):
            profile = original(connection, target, mavlink)
            verify_uart_params(connection, target, mavlink)
            return profile
        return read

    try:
        preflight_scan.find_port = find_uart
        yaw_bench_v2.find_port = find_uart
        preflight_scan.read_profile = checked_profile(original_scan_profile)
        yaw_bench_v2.read_profile = checked_profile(original_yaw_profile)
        yaw_bench_v2.powered_yaw_step = uart_yaw_step
        mavutil.mavlink_connection = connect_uart
        yield
    finally:
        preflight_scan.find_port = original_scan_port
        yaw_bench_v2.find_port = original_yaw_port
        preflight_scan.read_profile = original_scan_profile
        yaw_bench_v2.read_profile = original_yaw_profile
        yaw_bench_v2.powered_yaw_step = original_yaw_step
        mavutil.mavlink_connection = original_connection


def board_run(run_id, inspect_only):
    """Выполнить существующий цикл в отдельном каталоге с UART-адаптером."""
    original_folder = check.FOLDER
    try:
        check.FOLDER = FOLDER
        with uart_transport():
            return check.board_run(run_id, inspect_only=inspect_only)
    finally:
        check.FOLDER = original_folder


def deploy(target):
    """Передать отдельную копию UART-сценария и сверить её файлы."""
    expected = {name: hashlib.sha256((ROOT / 'onboard' / name).read_bytes()).hexdigest()
                for name in FILES}
    fingerprint = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()[:16]
    directory = str(FOLDER / ('app-' + fingerprint))
    code = '''import fcntl,hashlib,json,os,sys
folder,lock,*names=sys.argv[1:]
os.makedirs(folder,exist_ok=True)
os.makedirs(os.path.dirname(lock),exist_ok=True)
with open(lock,'a') as guard:
 fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
 hashes={}
 for name in names:
  try:
   with open(os.path.join(folder,name),'rb') as f: hashes[name]=hashlib.sha256(f.read()).hexdigest()
  except FileNotFoundError: hashes[name]=None
 print(json.dumps(hashes))'''

    def installed():
        """Получить контрольные суммы только при свободной блокировке стенда."""
        try:
            data = json.loads(check.ssh(target, ['python3', '-c', code, directory, str(check.LOCK), *FILES],
                                        timeout=25))
        except ValueError as error:
            raise RuntimeError('неполный ответ проверки файлов Orange') from error
        if not isinstance(data, dict) or set(data) != set(FILES):
            raise RuntimeError('неполный список UART-файлов Orange')
        return data

    if installed() != expected:
        result = subprocess.run(['scp', *check.SSH_OPTIONS, *(str(ROOT / 'onboard' / name) for name in FILES),
                                 target + ':' + directory + '/'],
                                capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or 'ошибка копирования UART-сценария')
        if installed() != expected:
            raise RuntimeError('UART-сценарий после копирования отличается от исходного')
        print(check.colorize_line('[БК] Отдельный UART-сценарий записан и сверен.'), flush=True)
    else:
        print(check.colorize_line('[БК] UART-сценарий уже сверен.'), flush=True)
    return directory


def launch(target, directory, run_id):
    """Запустить UART-тест на БК независимо от SSH-сеанса."""
    logfile = shlex.quote(str(FOLDER / (run_id + '.log')))
    rcfile = shlex.quote(str(FOLDER / (run_id + '.rc')))
    args = [check.PYTHON, '-B', '-u', directory + '/check_uart.py', '--board', run_id]
    shell = f'{shlex.join(args)}; code=$?; printf "%s\\n" "$code" > {rcfile}'
    command = f'nohup sh -c {shlex.quote(shell)} > {logfile} 2>&1 < /dev/null & echo $!'
    result = subprocess.run(['ssh', *check.SSH_OPTIONS, target, command],
                            capture_output=True, text=True, timeout=15)
    if result.returncode or not result.stdout.strip().isdigit():
        raise RuntimeError('запуск UART-теста не подтверждён: ' + result.stderr.strip())


def probe(target, directory, run_id):
    """Удалённо выполнить опрос UART без ARM и двигателей."""
    args = [check.PYTHON, '-B', '-u', directory + '/check_uart.py', '--board-probe', run_id]
    process = subprocess.Popen(['ssh', *check.SSH_OPTIONS, target, shlex.join(args)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.monotonic() + 110
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if time.monotonic() > deadline:
                process.kill()
                raise subprocess.TimeoutExpired(process.args, 110)
            print(check.colorize_chunk(line), end='', flush=True)
        return process.wait(timeout=max(1.0, deadline - time.monotonic()))
    except BaseException:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise


def main(argv=None):
    """Выбрать проверку связи, единый тест или просмотр его журнала."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--probe', action='store_true', help='опросить UART без ARM')
    mode.add_argument('--run', action='store_true', help='один стендовый тест с ARM')
    mode.add_argument('--resume', help='продолжить просмотр существующего запуска')
    mode.add_argument('--board', help=argparse.SUPPRESS)
    mode.add_argument('--board-probe', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    run_id = args.board or args.board_probe or args.resume
    if run_id and not check.valid_id(run_id):
        print('[ОШИБКА] Неверный номер запуска.', flush=True)
        return 1
    if args.board or args.board_probe:
        try:
            return board_run(run_id, inspect_only=bool(args.board_probe))
        except (ImportError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
            print('[ОШИБКА] ' + str(error), flush=True)
            return 1
    started = False
    try:
        from pilot import orange_target
        target = orange_target()
        if args.run:
            if not sys.stdin.isatty():
                raise RuntimeError('нужен терминал для подтверждения условий стенда')
            answer = input(check.print_prompt('Винты сняты, аккумулятор подключён, дрон закреплён и ты рядом с разъёмом? Введи готово: '))
            if answer.strip().lower() != 'готово':
                raise RuntimeError('условия стенда не подтверждены')
        if args.resume:
            check.FOLDER = FOLDER
            started = True
            return check.watch(target, run_id)
        directory = deploy(target)
        run_id = uuid.uuid4().hex
        check.print_colored(f'[БК] Номер UART-запуска: {run_id}')
        if args.probe:
            return probe(target, directory, run_id)
        # При потере SSH-ответа команда запуска всё равно могла дойти до БК.
        started = True
        launch(target, directory, run_id)
        check.FOLDER = FOLDER
        return check.watch(target, run_id)
    except (EOFError, KeyboardInterrupt, ImportError, OSError, RuntimeError,
            subprocess.SubprocessError, TypeError, ValueError) as error:
        check.print_colored('[ОШИБКА] ' + str(error))
        if started and run_id:
            check.print_colored('[ВНИМАНИЕ] Бортовой процесс может продолжаться.')
            check.print_colored(f'[ВНИМАНИЕ] Возобновить: python3 -B onboard/check_uart.py --resume {run_id}')
            check.print_colored('[ВНИМАНИЕ] Если DISARM неизвестен или моторы не остановились, отключи аккумулятор.')
        return 1


if __name__ == '__main__':
    sys.exit(main())
