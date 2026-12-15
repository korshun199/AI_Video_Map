#!/usr/bin/env python3
"""Вернуть прежние параметры стенда из явно указанного снимка."""

import argparse
import base64
import json
from pathlib import Path
import shlex
import subprocess
import sys

from pilot import orange_target


ROOT = Path(__file__).resolve().parent.parent


def restore(snapshot):
    """Выполнить проверяемое восстановление на Orange без хранения там файлов."""
    path = Path(snapshot).resolve(strict=True)
    if path.parent != (ROOT / 'saves').resolve() or not path.name.startswith('arm-bench-before-'):
        raise RuntimeError('нужен снимок arm-bench-before-*.json из каталога saves')
    saved = path.read_bytes()
    data = json.loads(saved)
    if data.get('armed') is not False or data.get('target') != [1, 1]:
        raise RuntimeError('снимок не содержит подтверждённого DISARM')
    helper = base64.b64encode((ROOT / 'onboard/fc_snapshot.py').read_bytes()).decode('ascii')
    program = base64.b64encode((ROOT / 'onboard/arm_bench_remote.py').read_bytes()).decode('ascii')
    encoded = base64.b64encode(saved).decode('ascii')
    code = (f'import sys,types,base64; m=types.ModuleType("fc_snapshot"); '
            f'exec(compile(base64.b64decode({helper!r}),"fc_snapshot.py","exec"),m.__dict__); '
            f'sys.modules["fc_snapshot"]=m; '
            f'exec(compile(base64.b64decode({program!r}),"arm_bench_remote.py","exec"))')
    python = '/home/work/AI_Video_Map1/tmp/venv/bin/python3'
    remote = shlex.join([python, '-B', '-u', '-c', code, 'restore', encoded])
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                             '-o', 'StrictHostKeyChecking=yes', orange_target(), remote], timeout=55)
    if result.returncode:
        raise RuntimeError('возврат не подтверждён; проверить состояние до повторения')


def main():
    """Принять путь к снимку и сообщить об ошибке восстановления."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', help='путь к исходному снимку в saves')
    args = parser.parse_args()
    try:
        restore(args.snapshot)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        return 1
    print('[ГОТОВО] Прежние параметры прочитаны повторно.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
