#!/usr/bin/env python3
"""Запустить бортовой тест и наблюдать его через временное SSH-подключение."""

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

from pilot import orange_target
import preflight_report

ROOT = Path(__file__).resolve().parent.parent
REMOTE = '/home/work/AI_Video_Map1'
PYTHON = REMOTE + '/tmp/venv/bin/python3'
BOARD_APP = REMOTE + '/tmp/preflight/app'
FILES = ('fc_snapshot.py', 'heartbeat.py', 'bench_guard.py', 'yaw_bench.py',
         'motor_bench.py', 'preflight_scan.py', 'preflight_board.py')
SSH_OPTIONS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=yes']


def ssh(target, args, timeout=15):
    """Выполнить одну ограниченную команду на БК без изменения сети."""
    result = subprocess.run(['ssh', *SSH_OPTIONS, target, shlex.join(args)],
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'ошибка SSH')
    return result.stdout


def deploy(target):
    """Передать только файлы стендовой программы и проверить их содержимое."""
    directory = BOARD_APP
    expected = {name: hashlib.sha256((ROOT / 'onboard' / name).read_bytes()).hexdigest()
                for name in FILES}
    # Одна SSH-сессия проверяет блокировку и содержимое уже установленной программы.
    inspect = '''import fcntl,hashlib,json,os,sys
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

    def installed_hashes():
        """Прочитать контрольные суммы только при свободной блокировке теста."""
        output = ssh(target, ['python3', '-c', inspect, directory,
                              REMOTE + '/tmp/preflight/board.lock', *FILES], timeout=25)
        try:
            hashes = json.loads(output)
        except ValueError as error:
            raise RuntimeError('неполный ответ проверки файлов Orange') from error
        if not isinstance(hashes, dict) or set(hashes) != set(FILES):
            raise RuntimeError('неполный список файлов на Orange')
        return hashes

    if installed_hashes() == expected:
        print('[БК] Бортовая программа уже совпадает; повторное копирование не требуется.', flush=True)
        return
    command = ['scp', *SSH_OPTIONS, *(str(ROOT / 'onboard' / name) for name in FILES), target + ':' + directory + '/']
    result = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'ошибка копирования на Orange')
    actual = installed_hashes()
    for name, digest in expected.items():
        if actual[name] != digest:
            raise RuntimeError('файл на Orange отличается: ' + name)
    print('[БК] Бортовая программа записана и сверена.', flush=True)


def launch(target, run_id, after_motors=False):
    """Отделить бортовой процесс от SSH, сохранив журнал и код завершения."""
    folder = REMOTE + '/tmp/preflight/'
    args = [PYTHON, '-B', '-u', BOARD_APP + '/preflight_board.py', '--run', '--id', run_id]
    if after_motors:
        args.append('--after-motors')
    script = shlex.join(args)
    rcfile = shlex.quote(folder + run_id + '.rc')
    logfile = shlex.quote(folder + run_id + '.log')
    # Вложенная оболочка записывает код только после завершения бортового процесса.
    shell = f'{script}; code=$?; printf "%s\\n" "$code" > {rcfile}'
    command = f'nohup sh -c {shlex.quote(shell)} > {logfile} 2>&1 < /dev/null & echo $!'
    result = subprocess.run(['ssh', *SSH_OPTIONS, target, command], capture_output=True, text=True, timeout=15)
    if result.returncode or not result.stdout.strip().isdigit():
        raise RuntimeError('не удалось запустить бортовой процесс: ' + result.stderr.strip())
    print(f'[БК] Тест запущен на Orange; номер {run_id}.', flush=True)


def poll(target, run_id, offset):
    """Получить новые строки и состояние, не управляя бортовым циклом."""
    code = '''import json,os,sys
base='/home/work/AI_Video_Map1/tmp/preflight/'
run,offset=sys.argv[1],int(sys.argv[2])
out={'text':'','offset':offset,'state':None,'rc':None}
try:
 with open(base+run+'.log','rb') as f:
  f.seek(offset); data=f.read(); out['offset']=f.tell(); out['text']=data.decode('utf-8','replace')
except FileNotFoundError: pass
try:
 with open(base+'board-status.json') as f: out['state']=json.load(f)
except FileNotFoundError: pass
try:
 with open(base+run+'.rc') as f: out['rc']=int(f.read().strip())
except FileNotFoundError: pass
print(json.dumps(out,ensure_ascii=False))'''
    result = ssh(target, ['python3', '-c', code, run_id, str(offset)])
    return json.loads(result)


def watch(target, run_id):
    """Показывать журнал и передавать наблюдения владельца в текущий этап."""
    offset = 0
    answered = set()
    startup_deadline = time.monotonic() + 30
    seen = False
    log_parts = []
    while True:
        result = poll(target, run_id, offset)
        offset = result['offset']
        if result['text']:
            log_parts.append(result['text'])
            print(result['text'], end='', flush=True)
        state = result.get('state')
        if isinstance(state, dict) and state.get('run_id') == run_id:
            seen = True
            token = state.get('token')
            if state.get('phase') == 'waiting' and token and token not in answered:
                answer = input(state.get('prompt', 'Наблюдение') + ' ')
                ssh(target, [PYTHON, '-B', BOARD_APP + '/preflight_board.py', '--confirm', token, answer])
                answered.add(token)
        if result.get('rc') is not None:
            if state and state.get('phase') != 'complete':
                print('[БК] Тест завершён без полного успеха; проверь журнал и DISARM.', flush=True)
            if result['rc'] != 0 and state and state.get('phase') == 'arm_throttle_yaw':
                print('[ЗАЩИТА] Дождись подтверждения DISARM; если моторы продолжают вращаться, отключи аккумулятор.', flush=True)
                deadline = time.monotonic() + 15
                tail = result['text']
                while time.monotonic() < deadline and 'Полётник подтвердил DISARM' not in tail:
                    time.sleep(1)
                    extra = poll(target, run_id, offset)
                    offset = extra['offset']
                    tail += extra['text']
                    if extra['text']:
                        log_parts.append(extra['text'])
                        print(extra['text'], end='', flush=True)
                if 'Полётник подтвердил DISARM' not in tail:
                    print('[ЗАЩИТА] DISARM не подтверждён: отключи аккумулятор.', flush=True)
            report = preflight_report.parse(''.join(log_parts))
            preflight_report.render_pilot(report, result['rc'], run_id)
            return result['rc']
        if not seen and time.monotonic() > startup_deadline:
            raise RuntimeError('бортовой процесс не сообщил о запуске')
        time.sleep(1)


def main(argv=None):
    """Принять стендовые условия и запустить один бортовой сценарий."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--resume', help='продолжить просмотр по номеру запуска')
    parser.add_argument('--after-motors', action='store_true', help='не повторять отдельные тесты моторов')
    args = parser.parse_args(argv)
    try:
        if not sys.stdin.isatty():
            raise RuntimeError('нужен терминал для наблюдений владельца')
        target = orange_target()
        if args.resume:
            if args.after_motors:
                raise RuntimeError('--after-motors задаётся только при новом запуске')
            run_id = args.resume
            if len(run_id) != 32 or any(ch not in '0123456789abcdef' for ch in run_id):
                raise RuntimeError('неверный номер запуска')
        else:
            answer = input('Винты сняты, аккумулятор подключён, дрон закреплён и разъём доступен; наблюдаешь? Введи готово: ')
            if answer.strip().lower() != 'готово':
                raise RuntimeError('нет подтверждения стендовых условий')
            preparation_started = time.monotonic()
            deploy(target)
            print(f'[Время] Подготовка файлов: {time.monotonic() - preparation_started:.1f} с.', flush=True)
            run_id = uuid.uuid4().hex
            launch(target, run_id, args.after_motors)
        return watch(target, run_id)
    except (EOFError, KeyboardInterrupt, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        print('[БК] Потеря просмотра не останавливает бортовой процесс. При необходимости отключи аккумулятор.', flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
