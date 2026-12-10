#!/usr/bin/env python3
"""Запустить видеоиcточник MiniBook и стендовую навигацию одной командой."""

import argparse
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent


def mini_target():
    """Получить SSH-адрес MiniBook из пользовательского алиаса bash."""
    result = subprocess.run(['bash', '-ic', 'alias ssh_mini_linux'], capture_output=True,
                            text=True, timeout=5, check=True)
    match = re.fullmatch(r"alias ssh_mini_linux='ssh ([A-Za-z0-9._-]+@[A-Za-z0-9._-]+)'\s*", result.stdout)
    if not match:
        raise RuntimeError('Не удалось разобрать алиас ssh_mini_linux в ~/.bashrc')
    return match.group(1)


def finish(process, label, timeout):
    """Корректно остановить только процесс, созданный текущим запуском."""
    if process is None or process.poll() is not None:
        return
    process.send_signal(signal.SIGINT if label == 'навигация' else signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f'[Старт] {label} не завершилась вовремя; останавливаю процесс.', flush=True)
        process.kill()
        process.wait()


def main():
    """Запустить источник, затем окно; остановить источник при выходе из окна."""
    def stop_on_term(_signal, _frame):
        """Направить внешнее завершение через общую очистку процессов."""
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_on_term)
    parser = argparse.ArgumentParser(description='Единый запуск видеостенда')
    parser.add_argument('filename', nargs='?', default='AvatarG0007.mp4',
                        help='Имя видео в /home/work/video на MiniBook')
    parser.add_argument('--seconds', type=float, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.filename in ('', '.', '..') or os.path.basename(args.filename) != args.filename:
        parser.error('укажите только имя файла из /home/work/video на MiniBook')
    video_path = f'/home/work/video/{args.filename}'
    if not os.environ.get('DISPLAY'):
        raise RuntimeError('Для запуска необходимо открыть графический сеанс на ноутбуке')
    target = mini_target()
    ssh = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', target]
    video = shlex.quote(video_path)
    check = f'test -r {video} && command -v ffplay >/dev/null && test -r /run/user/$(id -u)/gdm/Xauthority'
    preflight = subprocess.run(ssh + [check], timeout=12, check=False)
    if preflight.returncode != 0:
        raise RuntimeError('MiniBook недоступен либо на нём нет видео, ffplay или графического сеанса')
    # Виртуальный терминал привязывает плеер к SSH: закрытие SSH завершает плеер.
    remote = (f'exec env DISPLAY=:0 XAUTHORITY=/run/user/$(id -u)/gdm/Xauthority '
              f'ffplay -hide_banner -loglevel error -an -fs -loop 0 '
              f'-window_title AI_Video_Map_Source {video}')
    source = viewer = None
    try:
        print(f'[Старт] Запускаю видео на MiniBook: {video_path}', flush=True)
        source = subprocess.Popen(ssh[:-1] + ['-tt', target, remote], stdin=subprocess.DEVNULL,
                                  start_new_session=True)
        time.sleep(2)
        if source.poll() is not None:
            raise RuntimeError(f'Видеоплеер MiniBook завершился: {source.returncode}')
        cmd = [sys.executable, '-u', str(ROOT / 'live.py')]
        if args.seconds > 0:
            cmd += ['--seconds', str(args.seconds)]
        print('[Старт] Открываю навигацию на мониторе; Q или Esc — выход.', flush=True)
        viewer = subprocess.Popen(cmd, cwd=ROOT, start_new_session=True)
        while viewer.poll() is None:
            if source.poll() is not None:
                print('[Старт] Видеоплеер или SSH завершился.', file=sys.stderr, flush=True)
                return 1
            time.sleep(0.25)
        return viewer.returncode
    finally:
        finish(viewer, 'навигация', 25)
        finish(source, 'видеоплеер', 5)
        print('[Старт] Остановлены процессы этого запуска.', flush=True)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('[Старт] Остановлено пользователем.', flush=True)
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'[Старт] Ошибка: {error}', file=sys.stderr, flush=True)
        sys.exit(1)
