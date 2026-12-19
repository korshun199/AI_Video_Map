#!/usr/bin/env python3
"""Запустить пошаговую запись на Orange Pi с каналом команд оператора."""
import base64
from pathlib import Path
import shlex
import subprocess
import sys

from pilot import orange_target


def main():
    """Передать код по SSH и оставить stdin свободным для команд mark/finish."""
    path = Path(__file__).with_name('kalibr_guided.py')
    try:
        code = base64.b64encode(path.read_bytes()).decode('ascii')
        expression = f'import base64;exec(compile(base64.b64decode({code!r}),"kalibr_guided.py","exec"))'
        command = shlex.join(['/home/work/AI_Video_Map1/tmp/venv/bin/python3', '-B', '-u', '-c', expression])
        return subprocess.call(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                                '-o', 'StrictHostKeyChecking=yes', orange_target(), command])
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'[Ошибка] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
