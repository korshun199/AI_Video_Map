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

# На MiniBook держим только свой плеер. EOF на канале SSH означает конец запуска.
PLAYER_SCRIPT = """
import os
import select
import subprocess
import sys

env = dict(os.environ, DISPLAY=':0', XAUTHORITY=f'/run/user/{os.getuid()}/gdm/Xauthority')
prepare_display(env)
player = subprocess.Popen(
    ['ffplay', '-hide_banner', '-loglevel', 'error', '-an', '-fs', '-loop', '0',
     '-window_title', 'AI_Video_Map_Source', sys.argv[1]],
    env=env, stdin=subprocess.DEVNULL,
)
try:
    while player.poll() is None:
        readable, _, _ = select.select([0], [], [], 0.25)
        if readable and not os.read(0, 4096):
            break
    else:
        sys.exit(player.returncode)
finally:
    if player.poll() is None:
        player.terminate()
        try:
            player.wait(timeout=3)
        except subprocess.TimeoutExpired:
            player.kill()
            player.wait()
"""


def mini_target():
    """Получить SSH-адрес MiniBook из пользовательского алиаса bash."""
    result = subprocess.run(['bash', '-ic', 'alias ssh_mini_linux'], capture_output=True,
                            text=True, timeout=5, check=True)
    match = re.fullmatch(r"alias ssh_mini_linux='ssh ([A-Za-z0-9._-]+@[A-Za-z0-9._-]+)'\s*", result.stdout)
    if not match:
        raise RuntimeError('Не удалось разобрать алиас ssh_mini_linux в ~/.bashrc')
    return match.group(1)


def finish(process, label, timeout, stop_signal=None):
    """Корректно остановить только процесс, созданный текущим запуском."""
    if process is None or process.poll() is not None:
        return
    if stop_signal is not None:
        process.send_signal(stop_signal)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f'[Старт] {label} не завершилась вовремя; останавливаю процесс.', flush=True)
        process.kill()
        process.wait()


def main():
    """Запустить источник, затем окно; остановить источник при выходе из окна."""
    interrupted = False

    def request_stop(_signal, _frame):
        """Отметить остановку, не прерывая запуск или завершение дочерних процессов."""
        nonlocal interrupted
        interrupted = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    parser = argparse.ArgumentParser(description='Единый запуск видеостенда')
    parser.add_argument('filename', nargs='?', default='AvatarG0007.mp4',
                        help='Имя видео в /home/work/video на MiniBook')
    parser.add_argument('--device', help='Путь к видеовходу V4L2 на ноутбуке')
    parser.add_argument('--seconds', type=float, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.filename in ('', '.', '..') or os.path.basename(args.filename) != args.filename:
        parser.error('укажите только имя файла из /home/work/video на MiniBook')
    video_path = f'/home/work/video/{args.filename}'
    if not os.environ.get('DISPLAY'):
        raise RuntimeError('Для запуска необходимо открыть графический сеанс на ноутбуке')
    target = mini_target()
    ssh = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', target]
    video = shlex.quote(video_path)
    check = (f'test -f {video} && test -r {video} && command -v ffplay >/dev/null '
             '&& command -v python3 >/dev/null && test -r /run/user/$(id -u)/gdm/Xauthority')
    preflight = subprocess.run(ssh + [check], timeout=12, check=False)
    if interrupted:
        return 130
    if preflight.returncode != 0:
        raise RuntimeError('Проверьте доступ к MiniBook, видео, ffplay, python3 и графический сеанс')
    display_helper = (ROOT / 'source_display.py').read_text(encoding='utf-8')
    remote = 'exec ' + shlex.join(['python3', '-u', '-c',
                                   display_helper + '\n' + PLAYER_SCRIPT, video_path])
    source = viewer = None
    try:
        print(f'[Старт] Запускаю видео на MiniBook: {video_path}', flush=True)
        source = subprocess.Popen(ssh + [remote], stdin=subprocess.PIPE,
                                  start_new_session=True)
        time.sleep(2)
        if interrupted:
            return 130
        if source.poll() is not None:
            raise RuntimeError(f'Видеоплеер MiniBook завершился: {source.returncode}')
        cmd = [sys.executable, '-u', str(ROOT / 'live.py'), '--fc']
        if args.device:
            cmd += ['--device', args.device]
        if args.seconds > 0:
            cmd += ['--seconds', str(args.seconds)]
        print('[Старт] Открываю навигацию на мониторе; Q или Esc — выход.', flush=True)
        viewer = subprocess.Popen(cmd, cwd=ROOT, start_new_session=True)
        while not interrupted and viewer.poll() is None:
            if source.poll() is not None:
                print('[Старт] Видеоплеер или SSH завершился.', file=sys.stderr, flush=True)
                return 1
            time.sleep(0.25)
        return 130 if interrupted else viewer.returncode
    finally:
        # Отправляем EOF сразу: плеер завершится, пока навигация ждёт текущий расчёт.
        if source is not None:
            source.stdin.close()
        try:
            finish(viewer, 'навигация', 25, signal.SIGINT)
        finally:
            finish(source, 'видеоплеер', 5)
        if interrupted:
            print('[Старт] Остановлено пользователем.', flush=True)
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
