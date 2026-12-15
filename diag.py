#!/usr/bin/env python3
"""Окно управления воспроизведением диагностической записи на стенде."""

import argparse
import json
from pathlib import Path
from queue import Empty, SimpleQueue
import shlex
import signal
import subprocess
import sys
from threading import Thread
import time
import tkinter as tk
from tkinter import ttk

from start import ROOT, mini_target


class DiagnosticWindow:
    """Связать кнопки с собственным плеером MiniBook и окном наблюдения."""

    def __init__(self, root, filename):
        self.root = root
        self.source = self.viewer = None
        self.events = SimpleQueue()
        self.state = 'idle'
        self.closing = False
        self.stop_message = ''
        self.deadline = 0.0
        self.paused_frame = None
        self.analysis_pending = False
        self.pause_message = ''
        self.filename = tk.StringVar(value=filename)
        self.message = tk.StringVar(value='Готово к запуску')

        root.title('AI Video Map — диагностика')
        root.geometry('620x226+36+64')
        root.resizable(False, False)
        root.protocol('WM_DELETE_WINDOW', self.request_close)
        panel = ttk.Frame(root, padding=18)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='Видео на MiniBook', font=('DejaVu Sans', 16, 'bold')).pack(anchor='w')
        self.entry = ttk.Entry(panel, textvariable=self.filename)
        self.entry.pack(fill='x', pady=(8, 14), ipady=3)
        controls = ttk.Frame(panel)
        controls.pack(fill='x')
        self.start_button = ttk.Button(controls, text='Старт', command=self.start)
        self.stop_button = ttk.Button(controls, text='Стоп', command=self.stop)
        self.pause_button = ttk.Button(controls, text='Пауза', command=self.toggle)
        self.prev_button = ttk.Button(controls, text='◀ Кадр', command=lambda: self.send('prev'))
        self.next_button = ttk.Button(controls, text='Кадр ▶', command=lambda: self.send('next'))
        for button in (self.start_button, self.stop_button, self.pause_button,
                       self.prev_button, self.next_button):
            button.pack(side='left', padx=(0, 7))
        ttk.Label(panel, textvariable=self.message, wraplength=560).pack(anchor='w', pady=(14, 0))
        self.update_buttons()
        root.after(80, self.poll)

    def status(self, message):
        """Показать сообщение в окне и продублировать его в журнал."""
        self.message.set(message)
        print(f'[Диагностика] {message}', flush=True)

    def update_buttons(self):
        """Предлагать только кнопки, для которых открыт канал проигрывателя."""
        idle = self.state == 'idle'
        ready = self.state in ('playing', 'paused')
        self.start_button.configure(state='normal' if idle else 'disabled')
        self.entry.configure(state='normal' if idle else 'disabled')
        self.stop_button.configure(state='disabled' if self.state in ('idle', 'stopping') else 'normal')
        self.pause_button.configure(text='Продолжить' if self.state == 'paused' else 'Пауза')
        self.pause_button.configure(state='normal' if ready else 'disabled')
        for button in (self.prev_button, self.next_button):
            button.configure(state='normal' if ready and not self.analysis_pending else 'disabled')

    def start(self):
        """Открыть файл на MiniBook и дождаться подтверждения от плеера."""
        if self.state != 'idle':
            return
        filename = self.filename.get()
        if filename in ('', '.', '..') or Path(filename).name != filename:
            self.status('Укажи имя файла из /home/work/video на MiniBook')
            return
        try:
            helper = (ROOT / 'source_display.py').read_text(encoding='utf-8')
            helper += '\nimport os\nprepare_display(os.environ)\n'
            helper += (ROOT / 'diag_video.py').read_text(encoding='utf-8')
            command = 'exec env DISPLAY=:0 XAUTHORITY="/run/user/$(id -u)/gdm/Xauthority" '
            command += shlex.join(['python3', '-u', '-c', helper, f'/home/work/video/{filename}'])
            ssh = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', mini_target(), command]
            self.source = subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           text=True, start_new_session=True)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self.status(f'Ошибка запуска: {error}')
            return
        self.state = 'starting'
        self.deadline = time.monotonic() + 30
        self.status(f'Открываю {filename} на MiniBook…')
        self.update_buttons()
        Thread(target=self.read_source, args=(self.source,), daemon=True).start()

    def read_source(self, source):
        """Прочитать подтверждения MiniBook вне графического потока."""
        with source.stdout:
            for line in source.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    print(line.rstrip(), flush=True)
                    continue
                self.events.put((source, message))
        self.events.put((source, {'state': 'closed'}))

    def read_viewer(self, viewer):
        """Сохранять обычный журнал и передавать в окно подтверждение анализа."""
        with viewer.stdout:
            for line in viewer.stdout:
                marker, _, value = line.strip().partition(' ')
                if marker == 'DIAG_FRAME_DONE' and value.isdecimal():
                    self.events.put((viewer, {'frame': int(value)}))
                else:
                    print(line.rstrip(), flush=True)

    def send_viewer(self, command):
        """Передать режим наблюдения через отдельный канал дочерней программы."""
        try:
            self.viewer.stdin.write(command + '\n')
            self.viewer.stdin.flush()
        except OSError:
            self.stop('Потеряна связь с окном карты')
            return False
        return True

    def update_from_source(self, message):
        """Применить подтверждённое состояние и открыть окно с картой."""
        state = message['state']
        if state == 'error':
            self.stop(f'Ошибка видеоплеера: {message["message"]}')
            return
        if state == 'closed':
            self.stop('Связь с плеером завершилась')
            return
        if self.viewer is None:
            try:
                self.viewer = subprocess.Popen(
                    [sys.executable, '-u', str(ROOT / 'live.py'), '--diagnostic-control', '--fc'],
                    cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, start_new_session=True,
                )
            except OSError as error:
                self.stop(f'Не удалось открыть карту: {error}')
                return
            Thread(target=self.read_viewer, args=(self.viewer,), daemon=True).start()
        self.state = state
        if state == 'paused':
            frame = message['frame']
            if frame != self.paused_frame:
                if not self.send_viewer(f'paused {frame}'):
                    return
                self.paused_frame = frame
                self.analysis_pending = True
            self.pause_message = f'Пауза · кадр {frame} из {message["count"]}'
            self.status(self.pause_message + (' · идёт поиск' if self.analysis_pending else ''))
        else:
            if not self.send_viewer('playing'):
                return
            self.paused_frame = None
            self.analysis_pending = False
            self.status('Воспроизведение')
        self.update_buttons()

    def toggle(self):
        """Выполнить паузу или продолжить показ по одной кнопке."""
        self.send('play' if self.state == 'paused' else 'pause')

    def send(self, command):
        """Отправить кнопку и дождаться подтверждения видеоплеера."""
        if self.state not in ('playing', 'paused'):
            return
        if self.state == 'playing' and not self.send_viewer('hold'):
            return
        try:
            self.source.stdin.write(command + '\n')
            self.source.stdin.flush()
        except OSError:
            self.stop('Потеряна связь с плеером')
            return
        self.state = 'pending'
        self.deadline = time.monotonic() + 10
        self.update_buttons()

    def stop(self, message='Стенд остановлен'):
        """Закрыть канал своего плеера и попросить карту завершиться."""
        if self.state in ('idle', 'stopping'):
            return
        self.stop_message = message
        self.state = 'stopping'
        self.deadline = time.monotonic() + 25
        for process in (self.source, self.viewer):
            if process is not None:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
        if self.viewer is not None and self.viewer.poll() is None:
            self.viewer.send_signal(signal.SIGINT)
        self.status('Останавливаю стенд…')
        self.update_buttons()

    def request_close(self, *_args):
        """Закрыть окно после завершения запущенных им процессов."""
        self.closing = True

    def poll(self):
        """Обновлять интерфейс и следить за завершением дочерних процессов."""
        if self.closing:
            if self.state == 'idle':
                self.root.destroy()
                return
            self.stop()
        while True:
            try:
                source, message = self.events.get_nowait()
            except Empty:
                break
            if source is self.source and self.state not in ('idle', 'stopping'):
                self.update_from_source(message)
            elif (source is self.viewer and self.state == 'paused'
                  and message['frame'] == self.paused_frame):
                self.analysis_pending = False
                self.message.set(self.pause_message)
                self.update_buttons()
        now = time.monotonic()
        if self.state == 'stopping':
            active = [p for p in (self.source, self.viewer) if p is not None and p.poll() is None]
            if active and now >= self.deadline:
                for process in active:
                    process.kill()
            if not active:
                self.source = self.viewer = None
                self.state = 'idle'
                self.paused_frame = None
                self.analysis_pending = False
                self.status(self.stop_message)
                self.update_buttons()
        elif self.viewer is not None and self.viewer.poll() is not None:
            code = self.viewer.returncode
            self.stop(f'Окно карты завершилось с кодом {code}' if code not in (0, 130) else 'Стенд остановлен')
        elif self.state in ('starting', 'pending') and now >= self.deadline:
            self.stop('MiniBook не подтвердил операцию вовремя')
        self.root.after(80, self.poll)


def main():
    """Открыть панель и запустить стенд с указанным роликом."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('filename', nargs='?', default='AvatarG0007.mp4')
    args = parser.parse_args()
    try:
        root = tk.Tk()
    except tk.TclError as error:
        print(f'[Диагностика] Не удалось открыть окно: {error}', file=sys.stderr)
        return 1
    window = DiagnosticWindow(root, args.filename)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, window.request_close)
    root.after_idle(window.start)
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
