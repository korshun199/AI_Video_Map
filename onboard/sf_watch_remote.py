#!/usr/bin/env python3
"""Подготовленный запуск наблюдения SF на Orange по SSH без записи параметров."""

import base64
from pathlib import Path
import shlex
import subprocess
import sys
from pilot import orange_target


def main():
    """Передать только наблюдатель в память Orange и показать его вывод."""
    folder = Path(__file__).resolve().parent
    audit = base64.b64encode((folder / 'sf_audit.py').read_bytes()).decode('ascii')
    watch = base64.b64encode((folder / 'sf_watch.py').read_bytes()).decode('ascii')
    code = '''import base64,glob,subprocess,sys,types
paths=glob.glob('/dev/serial/by-id/usb-ArduPilot_AIVM-TBF81-QMC-OSD_*-if00')
if len(paths)!=1: raise SystemExit('полётник не определён однозначно')
port=paths[0]
busy=subprocess.run(['fuser',port],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
if busy.returncode not in (0,1): raise SystemExit('не удалось проверить занятость порта')
if busy.returncode==0: raise SystemExit('порт занят; наблюдение остановлено')
m=types.ModuleType('sf_audit')
exec(compile(base64.b64decode(AUDIT),'sf_audit.py','exec'),m.__dict__)
sys.modules['sf_audit']=m
sys.argv=['sf_watch','--port',port,'--logs','/home/work/AI_Video_Map1/tmp/sf-profile','--seconds','30']
exec(compile(base64.b64decode(WATCH),'sf_watch.py','exec'),{'__name__':'__main__'})'''
    code = code.replace('AUDIT', repr(audit)).replace('WATCH', repr(watch))
    command = shlex.join(['/home/work/AI_Video_Map1/tmp/venv/bin/python3', '-B', '-u', '-c', code])
    return subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                           '-o', 'StrictHostKeyChecking=yes', orange_target(), command],
                          check=False).returncode


if __name__ == '__main__':
    sys.exit(main())
