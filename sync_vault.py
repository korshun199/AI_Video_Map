#!/usr/bin/env python3
"""Обновить копию проекта на SecureVault без каталогов Git."""

import argparse
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
MOUNT = Path('/media/oleg/SecureVault')
DEST = MOUNT / 'AI_Video_Map1'


def duration(seconds):
    """Показать время в часах, минутах и секундах."""
    seconds = max(0, int(seconds))
    return f'{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}'


def check_target():
    """Не писать в обычный каталог при отключённом зашифрованном томе."""
    if ROOT != Path('/home/work/AI_Video_Map1') or not (ROOT / 'PROJECT.md').is_file():
        raise RuntimeError('не подтверждён исходный каталог проекта')
    found = subprocess.run(['findmnt', '-n', '-o', 'TARGET', '--target', str(MOUNT)],
                           capture_output=True, text=True, check=True).stdout.strip()
    if found != str(MOUNT) or not MOUNT.is_mount():
        raise RuntimeError('SecureVault не смонтирован в ожидаемом месте')
    source = subprocess.run(['findmnt', '-n', '-o', 'SOURCE', '--target', str(MOUNT)],
                            capture_output=True, text=True, check=True).stdout.strip()
    if source != '/dev/mapper/my_vault':
        raise RuntimeError('вместо ожидаемого SecureVault подключён другой том')
    if DEST.is_symlink() or not DEST.is_dir() or DEST.resolve() != DEST:
        raise RuntimeError('каталог копии отсутствует или является ссылкой')
    if not os.access(DEST, os.W_OK):
        raise RuntimeError('нет доступа к записи в каталог копии')


def count_items(source):
    """Подсчитать файлы и каталоги для примерного прогресса проверки."""
    total = 1
    for folder, dirs, files in os.walk(source, followlinks=False):
        relative = Path(folder).relative_to(source)
        dirs[:] = [d for d in dirs if d != '.git' and not (relative == Path('.') and d == '.sync-history')]
        files = [f for f in files if f != '.git' and not (relative == Path('logs') and f == 'latest.log')]
        total += len(dirs) + len(files)
    return total


def sync(source, dest, *, quick=False):
    """Обновить зеркало, удаляя только лишние файлы внутри копии."""
    total = count_items(source)
    print(f'[Проверка] Объектов для сравнения: {total}', flush=True)
    cmd = ['rsync', '-aivv', '--no-owner', '--no-group', '--delete-delay',
           '--no-inc-recursive',
           '--info=progress2,stats2', '--human-readable',
           '--exclude=/logs/latest.log', '--exclude=.git', '--exclude=/.sync-history/',
           str(source) + '/', str(dest) + '/']
    if not quick:
        cmd.insert(2, '--checksum')
    start = time.monotonic()
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    percent = None
    checked = 0
    deleted = 0
    last_update = 0.0
    pending = b''
    while True:
        ready, _, _ = select.select([process.stdout], [], [], 1.0)
        if ready:
            data = os.read(process.stdout.fileno(), 65536)
            if data:
                pending += data
                while b'\r' in pending or b'\n' in pending:
                    r = pending.find(b'\r') if b'\r' in pending else len(pending)
                    n = pending.find(b'\n') if b'\n' in pending else len(pending)
                    idx = min(r, n)
                    line, pending = pending[:idx], pending[idx+1:]
                    text = line.decode('utf-8', 'replace').strip()
                    match = re.match(r'^[.<>ch*][fdLDS].{9}\s', text)
                    if text.startswith('*deleting '):
                        deleted += 1
                    elif match:
                        checked += 1
                        percent = min(99, int(checked * 100 / total))
                    elif re.search(r'(?<!\d)\d{1,3}%', text):
                        pass  # rsync считает только передачу; здесь важнее весь обход.
                    elif text.startswith(('[sender]', '[generator]', '[Receiver]')):
                        pass  # Служебные подробности не засоряют шкалу и журнал.
                    elif text:
                        print(text, flush=True)
            elif process.poll() is not None:
                break
        if process.poll() is not None and not ready:
            break
        now = time.monotonic()
        if now - last_update >= 2:
            elapsed = now - start
            eta = duration(elapsed * (100 - percent) / percent) if percent and 0 < percent < 100 else 'расчёт'
            bar = '?' * 20 if percent is None else '█' * (percent // 5) + '░' * (20 - percent // 5)
            progress = '?' if percent is None else str(percent)
            print(f'[Копирование] [{bar}] {progress}% | прошло {duration(elapsed)} | осталось ~{eta} | удалено {deleted}', flush=True)
            last_update = now
    if pending.strip():
        print(pending.decode('utf-8', 'replace').strip(), flush=True)
    rc = process.wait()
    process.stdout.close()
    if rc:
        raise RuntimeError(f'rsync завершился с кодом {rc}; сохранены уже скопированные файлы')
    print(f'[Очистка] Удалено лишних записей: {deleted}', flush=True)
    print('[Носитель] Сбрасываю данные на диск...', flush=True)
    subprocess.run(['sync', '-f', str(dest)], check=True)
    print(f'[Время] {duration(time.monotonic() - start)}', flush=True)
    return rc


def main():
    """Проверить носитель и запустить синхронизацию проекта."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--quick', action='store_true', help='сравнивать размер и время вместо полного чтения')
    args = parser.parse_args()
    try:
        check_target()
        print(f'[Источник] {ROOT}\n[Копия] {DEST}', flush=True)
        print('[Информация] .git исключён; лишние файлы копии удаляются; оценка времени приблизительная.', flush=True)
        if args.quick:
            print('[Информация] Быстрый режим: сравнение по размеру и времени файла.', flush=True)
        sync(ROOT, DEST, quick=args.quick)
        print('[ГОТОВО] Зеркальная копия обновлена.', flush=True)
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
        print(f'[ОШИБКА] {err}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
