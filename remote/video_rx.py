#!/usr/bin/env python3
"""Фоновый UDP-приёмник видеопотока H.264/MPEG-TS для пульта пилота «Маша Т16».

Читает MPEG-TS из UDP-сокета через `ffmpeg` с минимальной буферизацией и выдаёт
раскодированные RGB-кадры `(width, height, rgb_bytes)` через потокобезопасный
буфер последнего кадра (zero-lag: старые кадры не копятся в очереди).
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import threading
import time
from typing import BinaryIO, Callable, Sequence


def build_ffmpeg_rx_cmd(bind_host: str, port: int) -> list[str]:
    """Собирает низкозадержечную команду `ffmpeg` для декодирования UDP MPEG-TS в PPM."""
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"Некорректный UDP-порт приёма: {port}")
    host = bind_host.strip() or "0.0.0.0"
    udp_url = f"udp://{host}:{int(port)}?fifo_size=65536&overrun_nonfatal=1"
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-fflags", "nobuffer",
        "-flags", "low_delay",
        "-strict", "experimental",
        "-analyzeduration", "250000",
        "-probesize", "65536",
        "-f", "mpegts",
        "-i", udp_url,
        "-an",
        "-f", "image2pipe",
        "-vcodec", "ppm",
        "pipe:1",
    ]


def _read_exact(stream: BinaryIO, size: int) -> bytes | None:
    """Читает ровно `size` байт из потока или возвращает `None` при EOF."""
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def read_ppm_frame(stream: BinaryIO) -> tuple[int, int, bytes] | None:
    """Читает один кадр формата P6 PPM из бинарного потока `ffmpeg`."""
    tokens: list[bytes] = []
    cur = bytearray()
    in_comment = False

    while len(tokens) < 4:
        ch = stream.read(1)
        if not ch:
            return None
        b = ch[0]
        if in_comment:
            if b == 10:
                in_comment = False
            continue
        if b == 35:  # '#'
            if cur:
                tokens.append(bytes(cur))
                cur.clear()
            in_comment = True
            continue
        if b in (9, 10, 13, 32):
            if cur:
                tokens.append(bytes(cur))
                cur.clear()
            continue
        cur.append(b)

    if tokens[0] != b"P6":
        raise ValueError(f"Ожидался формат P6 PPM, получено {tokens[0]!r}")
    width = int(tokens[1])
    height = int(tokens[2])
    maxval = int(tokens[3])
    if width <= 0 or height <= 0 or maxval != 255:
        raise ValueError(f"Некорректный заголовок PPM: {width}x{height} max={maxval}")

    payload = _read_exact(stream, width * height * 3)
    if payload is None:
        return None
    return width, height, payload


class UdpVideoReceiver:
    """Неблокирующий фоновый приёмник UDP MPEG-TS видеопотока."""

    def __init__(
        self,
        port: int = 14610,
        bind_host: str = "0.0.0.0",
        on_log: Callable[[str, str], None] | None = None,
    ) -> None:
        """Создаёт приёмник видео; для запуска нужно вызвать `start()`."""
        self.port = int(port)
        self.bind_host = bind_host
        self._on_log = on_log
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None

        self._latest_frame: tuple[int, int, bytes] | None = None
        self._frame_seq: int = 0
        self._last_frame_mono: float = 0.0
        self._last_error: str = ""

    def start(self) -> None:
        """Запускает фоновый поток чтения видеопотока."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, name="UdpVideoReceiver", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Останавливает `ffmpeg` и дожидается завершения фонового потока."""
        self._stop_evt.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.8)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=0.8)
                except subprocess.TimeoutExpired:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        self._proc = None

    def latest_frame(self) -> tuple[int, int, int, bytes] | None:
        """Возвращает `(seq, width, height, rgb_bytes)` последнего кадра или `None`."""
        with self._lock:
            if self._latest_frame is None:
                return None
            w, h, data = self._latest_frame
            return self._frame_seq, w, h, data

    def stats(self) -> tuple[int, float | None, str]:
        """Возвращает `(frames_rx, age_sec_or_none, last_error)` для статус-бара."""
        with self._lock:
            age = (time.monotonic() - self._last_frame_mono) if self._last_frame_mono > 0 else None
            return self._frame_seq, age, self._last_error

    def _emit_log(self, level: str, text: str) -> None:
        if self._on_log is not None:
            self._on_log(level, text)

    def _run_loop(self) -> None:
        """Цикл запуска и перезапуска декодера `ffmpeg` до сигнала остановки."""
        cmd = build_ffmpeg_rx_cmd(self.bind_host, self.port)
        while not self._stop_evt.is_set():
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self._proc = proc
                assert proc.stdout is not None
                while not self._stop_evt.is_set():
                    frame = read_ppm_frame(proc.stdout)
                    if frame is None:
                        break
                    with self._lock:
                        self._latest_frame = frame
                        self._frame_seq += 1
                        self._last_frame_mono = time.monotonic()
                        self._last_error = ""
                err_txt = ""
                if proc.stderr is not None and not self._stop_evt.is_set():
                    err_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()
                proc.wait(timeout=1.0)
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                if err_txt and not self._stop_evt.is_set():
                    with self._lock:
                        self._last_error = err_txt
                    self._emit_log("WARN", f"Видео RX ({self.port}): {err_txt}")
            except FileNotFoundError:
                with self._lock:
                    self._last_error = "ffmpeg не найден"
                self._emit_log("ERR", "Видео RX: не найден исполняемый файл ffmpeg")
                return
            except Exception as exc:
                if not self._stop_evt.is_set():
                    with self._lock:
                        self._last_error = str(exc)
            if not self._stop_evt.is_set():
                time.sleep(0.3)


def run_selftest() -> int:
    """Проверяет сборку команды `ffmpeg` и парсер PPM в памяти."""
    cmd = build_ffmpeg_rx_cmd("0.0.0.0", 14610)
    assert "mpegts" in cmd and "ppm" in cmd
    raw_ppm = b"P6\n# test\n2 2\n255\n" + bytes(range(12))
    parsed = read_ppm_frame(io.BytesIO(raw_ppm))
    assert parsed == (2, 2, bytes(range(12))), f"Неожиданный разбор PPM: {parsed}"
    print("VIDEO_RX_SELFTEST_OK")
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы CLI приёмника."""
    parser = argparse.ArgumentParser(description="UDP-приёмник видео MPEG-TS")
    parser.add_argument("--selftest", action="store_true", help="Самопроверка парсера PPM")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа для быстрой самопроверки `python3 -m remote.video_rx --selftest`."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()
    print("Используйте UdpVideoReceiver через remote.pilot_gui или --selftest.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
