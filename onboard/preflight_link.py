#!/usr/bin/env python3
"""Запустить ограниченный диагностический опрос на Orange по SSH."""

import base64
import json
from pathlib import Path
import shlex
import subprocess
from pilot import orange_target

ROOT = Path(__file__).resolve().parent.parent


def fetch():
    """Вернуть ответ Orange, не устанавливая файлы на плате."""
    modules = {name: base64.b64encode((ROOT / 'onboard' / (name + '.py')).read_bytes()).decode('ascii')
               for name in ('fc_snapshot', 'heartbeat', 'preflight_scan')}
    code = ('import os; os.environ["MAVLINK20"]="1"; import sys,types,base64; '
            + '; '.join(f'm=types.ModuleType({name!r}); '
                        f'exec(compile(base64.b64decode({modules[name]!r}),{name!r},"exec"),m.__dict__); '
                        f'sys.modules[{name!r}]=m' for name in ('fc_snapshot', 'heartbeat'))
            + f'; exec(compile(base64.b64decode({modules["preflight_scan"]!r}),"preflight_scan.py","exec"))')
    command = ['/home/work/AI_Video_Map1/tmp/venv/bin/python3', '-B', '-u', '-c', code]
    try:
        result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                                 '-o', 'StrictHostKeyChecking=yes', orange_target(), shlex.join(command)],
                                capture_output=True, text=True, timeout=35)
    except subprocess.SubprocessError as error:
        raise RuntimeError('не удалось завершить SSH-опрос Orange') from error
    try:
        data = json.loads(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError('нет корректного ответа Orange по SSH') from error
    if not isinstance(data, dict) or not data.get('ok') or result.returncode:
        raise RuntimeError(str(data.get('error', 'ошибка опроса Orange')) if isinstance(data, dict) else 'неполный ответ Orange')
    return data
