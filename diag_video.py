#!/usr/bin/env python3
"""Показать запись на MiniBook и принимать кнопки диагностики по SSH."""

from bisect import bisect_left
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst, Gtk


def send(state, **fields):
    """Вернуть состояние плеера в окно диагностики."""
    print(json.dumps(dict(state=state, **fields), ensure_ascii=False), flush=True)


def frame_times(path):
    """Прочитать метки показа кадров, сохранив порядок воспроизведения."""
    probe = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
         'stream=time_base,start_pts:packet=pts', '-of', 'json', str(path)],
        capture_output=True, text=True, timeout=15, check=True,
    )
    info = json.loads(probe.stdout)
    stream = info['streams'][0]
    scale = Fraction(stream['time_base']) * Gst.SECOND
    origin = int(stream.get('start_pts', 0))
    frames = sorted({int((int(packet['pts']) - origin) * scale)
                     for packet in info['packets'] if 'pts' in packet and int(packet['pts']) >= origin})
    if not frames:
        raise RuntimeError('У записи нет меток времени видеокадров')
    return frames


class VideoSource:
    """Показать видео и подтверждать указанный кадр после перемотки."""

    def __init__(self, path):
        self.frames = frame_times(path)
        self.player = Gst.ElementFactory.make('playbin')
        self.sink = Gst.ElementFactory.make('gtksink')
        audio = Gst.ElementFactory.make('fakesink')
        if self.player is None or self.sink is None or audio is None:
            raise RuntimeError('На MiniBook нужны плагины GStreamer playbin и gtksink')
        self.player.set_property('uri', path.as_uri())
        self.player.set_property('video-sink', self.sink)
        self.player.set_property('audio-sink', audio)
        self.window = Gtk.Window(title='AI Video Map — диагностическое видео')
        self.window.add(self.sink.get_property('widget'))
        screen = self.window.get_screen()
        monitor = screen.get_primary_monitor()
        geometry = screen.get_monitor_geometry(monitor)
        # Openbox выбирает экран по фактической позиции уже показанного окна.
        self.window.move(geometry.x + 50, geometry.y + 50)
        self.window.connect('destroy', lambda _window: Gtk.main_quit())
        self.window.show_all()

        def show_fullscreen():
            """Развернуть окно после применения начальной позиции."""
            self.window.fullscreen_on_monitor(screen, monitor)
            return False

        GLib.timeout_add(200, show_fullscreen)

        self.bus = self.player.get_bus()
        self.bus.add_signal_watch()
        self.bus.connect('message', self.on_bus_message)
        self.pending = 'play'
        self.deadline = time.monotonic() + 8
        self.target = None
        self.ended = False
        self.error = False
        self.input_buffer = b''

    def shown_frame(self):
        """Найти номер последнего кадра, который получил видеовыход."""
        sample = self.sink.get_property('last-sample')
        if sample is None:
            return None
        pts = sample.get_segment().to_stream_time(Gst.Format.TIME, sample.get_buffer().pts)
        pivot = bisect_left(self.frames, pts)
        candidates = [i for i in (pivot - 1, pivot) if 0 <= i < len(self.frames)]
        index = min(candidates, key=lambda i: abs(self.frames[i] - pts))
        return index if abs(self.frames[index] - pts) <= Gst.MSECOND else None

    def set_state(self, state):
        """Перевести плеер в требуемый режим и проверить ответ GStreamer."""
        if self.player.set_state(state) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError('Плеер не принял команду')

    def seek(self, index):
        """Запросить точную перемотку к метке выбранного кадра."""
        flags = Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE
        if not self.player.seek_simple(Gst.Format.TIME, flags, self.frames[index]):
            raise RuntimeError('GStreamer отклонил перемотку')

    def command(self, action):
        """Переключить воспроизведение или поставить на паузу для шага."""
        if self.pending is not None or action not in ('play', 'pause', 'next', 'prev'):
            return
        self.pending = action
        self.deadline = time.monotonic() + 8
        if action == 'play':
            if self.ended:
                self.seek(0)
                self.ended = False
            self.set_state(Gst.State.PLAYING)
        else:
            self.set_state(Gst.State.PAUSED)

    def on_input(self, descriptor, _condition):
        """Прочитать кнопки, а при закрытии SSH завершить свой плеер."""
        chunk = os.read(descriptor, 4096)
        if not chunk:
            Gtk.main_quit()
            return False
        self.input_buffer += chunk
        try:
            while b'\n' in self.input_buffer:
                action, self.input_buffer = self.input_buffer.split(b'\n', 1)
                self.command(action.decode('ascii'))
        except (RuntimeError, ValueError) as error:
            self.fail(str(error))
            return False
        return True

    def on_bus_message(self, _bus, message):
        """Сообщить ошибку декодирования или состояние конца записи."""
        if message.type == Gst.MessageType.ERROR:
            error, _detail = message.parse_error()
            self.fail(error.message)
        elif message.type == Gst.MessageType.EOS:
            self.ended = True
            self.pending = 'pause'
            self.deadline = time.monotonic() + 8
            self.set_state(Gst.State.PAUSED)

    def fail(self, message):
        """Передать понятную причину сбоя и закрыть воспроизведение."""
        self.error = True
        send('error', message=message)
        Gtk.main_quit()

    def check_player(self):
        """Дождаться кадра или перехода состояния до подтверждения кнопки."""
        if self.pending is None:
            return True
        try:
            if time.monotonic() > self.deadline:
                raise RuntimeError(f'Плеер не подтвердил операцию «{self.pending}»')
            _, state, transition = self.player.get_state(0)
            if transition != Gst.State.VOID_PENDING:
                return True
            frame = self.shown_frame()
            if self.pending == 'play' and state == Gst.State.PLAYING and frame is not None:
                self.pending = None
                send('playing', frame=frame + 1, count=len(self.frames))
            elif state == Gst.State.PAUSED and frame is not None:
                if self.pending in ('next', 'prev'):
                    offset = 1 if self.pending == 'next' else -1
                    self.target = min(max(frame + offset, 0), len(self.frames) - 1)
                    self.pending = 'seek'
                    if self.target != frame:
                        self.seek(self.target)
                        self.ended = False
                    return True
                if self.pending == 'pause' or (self.pending == 'seek' and frame == self.target):
                    self.pending = None
                    send('paused', frame=frame + 1, count=len(self.frames))
        except RuntimeError as error:
            self.fail(str(error))
            return False
        return True

    def run(self):
        """Запустить показ и освободить видеоресурсы при завершении."""
        try:
            self.set_state(Gst.State.PLAYING)
            GLib.io_add_watch(sys.stdin.fileno(), GLib.PRIORITY_DEFAULT,
                              GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.on_input)
            GLib.timeout_add(40, self.check_player)
            Gtk.main()
        finally:
            self.player.set_state(Gst.State.NULL)
        return int(self.error)


def main():
    """Запустить единственный ролик с настройками графического сеанса MiniBook."""
    try:
        Gst.init(None)
        path = Path(sys.argv[1])
        if not path.is_file():
            raise FileNotFoundError(f'На MiniBook нет файла {path}')
        return VideoSource(path).run()
    except (OSError, ValueError, IndexError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        send('error', message=str(error))
        return 1


if __name__ == '__main__':
    sys.exit(main())
