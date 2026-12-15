#!/usr/bin/env python3
"""Запустить с ноутбука один ограниченный тест на Orange Pi."""

import argparse
import base64
from pathlib import Path
import shlex
import subprocess
import sys

from pilot import orange_target

ROOT = Path(__file__).resolve().parent.parent


def start(execute, motor=1, observe=False):
    """Выполнить тест в памяти Orange и следить за каналом запуска."""
    modules = {}
    for name in ('fc_snapshot', 'heartbeat', 'motor_bench'):
        modules[name] = base64.b64encode((ROOT / 'onboard' / (name + '.py')).read_bytes()).decode('ascii')
    code = (('import os; os.environ["MAVLINK20"]="1"; ' if observe else '') + 'import sys,types,base64; '
            + '; '.join(f'm=types.ModuleType({name!r}); '
                        f'exec(compile(base64.b64decode({modules[name]!r}),{name!r},"exec"),m.__dict__); '
                        f'sys.modules[{name!r}]=m' for name in ('fc_snapshot', 'heartbeat'))
            + f'; exec(compile(base64.b64decode({modules["motor_bench"]!r}),"motor_bench.py","exec"))')
    python = '/home/work/AI_Video_Map1/tmp/venv/bin/python3'
    args = [python, '-B', '-u', '-c', code, '--watch-parent', '--motor', str(motor)]
    if execute:
        args.append('--execute')
    if observe:
        args.append('--observe')
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
               '-o', 'StrictHostKeyChecking=yes', '-o', 'ServerAliveInterval=3',
               '-o', 'ServerAliveCountMax=1', orange_target(), shlex.join(args)]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True)
    try:
        return process.wait(timeout=55)
    except KeyboardInterrupt:
        print('[БК] Остановка связи стендового теста.', flush=True)
        return 130
    except subprocess.TimeoutExpired:
        print('[БК] Время проверки истекло.', flush=True)
        return 1
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main():
    """По умолчанию запускать только диагностику без вращения."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true', help='один мотор 5%% на 3 секунды')
    parser.add_argument('--motor', type=int, choices=range(1, 5), default=1, help='номер теста двигателя 1–4')
    parser.add_argument('--observe', action='store_true', help='запросить выходы и телеметрию ESC')
    args = parser.parse_args()
    print('[БК] Стенд, винты сняты; пульт не требуется. '
          'По завершении heartbeat остановится.', flush=True)
    try:
        return start(args.execute, args.motor, args.observe)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
