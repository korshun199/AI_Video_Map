#!/usr/bin/env python3
"""Запустить проверку выходов Orange только при отключённом аккумуляторе."""

import argparse
import base64
from pathlib import Path
import shlex
import subprocess
import sys
from pilot import orange_target

ROOT = Path(__file__).resolve().parent.parent


def start():
    """Выполнить код в памяти БК и следить за SSH-каналом запуска."""
    modules = {name: base64.b64encode((ROOT / 'onboard' / (name + '.py')).read_bytes()).decode('ascii')
               for name in ('fc_snapshot', 'heartbeat', 'bench_guard', 'yaw_bench')}
    code = ('import os; os.environ["MAVLINK20"]="1"; import sys,types,base64; '
            + '; '.join(f'm=types.ModuleType({name!r}); '
                        f'exec(compile(base64.b64decode({modules[name]!r}),{name!r},"exec"),m.__dict__); '
                        f'sys.modules[{name!r}]=m' for name in ('fc_snapshot', 'heartbeat', 'bench_guard'))
            + f'; exec(compile(base64.b64decode({modules["yaw_bench"]!r}),"yaw_bench.py","exec"))')
    python = '/home/work/AI_Video_Map1/tmp/venv/bin/python3'
    remote = shlex.join([python, '-B', '-u', '-c', code, '--watch-parent', '--no-battery'])
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
               '-o', 'StrictHostKeyChecking=yes', '-o', 'ServerAliveInterval=3',
               '-o', 'ServerAliveCountMax=1', orange_target(), remote]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True)
    try:
        return process.wait(timeout=150)
    except KeyboardInterrupt:
        print('[БК] Остановка теста; проверка DISARM обязательна.', flush=True)
        return 130
    except subprocess.TimeoutExpired:
        print('[БК] Время теста истекло; проверка DISARM обязательна.', flush=True)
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
    """Требовать подтверждённое отключение силового аккумулятора."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-battery', action='store_true', required=True,
                        help='владелец отключил аккумулятор, пропеллеры сняты')
    parser.parse_args()
    print('[БК] Проверка выходов без аккумулятора; реальные моторы не проверяются.', flush=True)
    try:
        return start()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
