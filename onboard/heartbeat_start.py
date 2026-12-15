#!/usr/bin/env python3
"""Запустить ограниченный стендовый heartbeat на Orange Pi через SSH."""

import argparse
import base64
from pathlib import Path
import shlex
import subprocess
import sys

from pilot import orange_target


ROOT = Path(__file__).resolve().parent.parent


def start(seconds):
    """Запустить код на Orange и закрыть только созданное SSH-соединение."""
    helper = base64.b64encode((ROOT / 'onboard/fc_snapshot.py').read_bytes()).decode('ascii')
    program = base64.b64encode((ROOT / 'onboard/heartbeat.py').read_bytes()).decode('ascii')
    code = (f'import sys,types,base64; m=types.ModuleType("fc_snapshot"); '
            f'exec(compile(base64.b64decode({helper!r}),"fc_snapshot.py","exec"),m.__dict__); '
            f'sys.modules["fc_snapshot"]=m; '
            f'exec(compile(base64.b64decode({program!r}),"heartbeat.py","exec"))')
    python = '/home/work/AI_Video_Map1/tmp/venv/bin/python3'
    remote = shlex.join([python, '-B', '-u', '-c', code, '--bench', '--seconds', str(seconds), '--watch-parent'])
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
               '-o', 'StrictHostKeyChecking=yes', '-o', 'ServerAliveInterval=3',
               '-o', 'ServerAliveCountMax=1', orange_target(), remote]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True)
    try:
        return process.wait(timeout=45)
    except KeyboardInterrupt:
        print('[БК] Остановка стендового heartbeat.', flush=True)
        return 130
    except subprocess.TimeoutExpired:
        print('[БК] Время запуска истекло.', file=sys.stderr, flush=True)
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
    """Принять длительность проверки и обработать ошибки SSH."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=float, default=10, help='Длительность 1–20 секунд')
    args = parser.parse_args()
    if not 1 <= args.seconds <= 20:
        parser.error('длительность должна быть 1–20 секунд')
    print('[БК] Только стенд: аккумулятор отключён, пропеллеры сняты. '
          'Навигация не контролируется. '
          'После окончания heartbeat полётник может сообщить GCS failsafe.', flush=True)
    try:
        return start(args.seconds)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
