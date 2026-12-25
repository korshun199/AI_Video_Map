"""Изолированный видео-мост `14610/UDP` для веб-пульта `vd`.

Принимает входящий поток H.264/MPEG-TS через `ffmpeg` с минимальной задержкой,
выделяет готовые JPEG-кадры, будит подписчиков (MJPEG / WebSocket) через Condition
без накопления очереди и сохраняет скриншоты в каталог `data/screenshots/` + SQLite.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, BinaryIO, Callable, Iterator

from vd.db import DEFAULT_SHOTS_DIR, VdDatabase

# Защитный предел размера одного JPEG-кадра (2 МБ).
MAX_JPEG_FRAME_BYTES = 2 * 1024 * 1024
# Порог свежести последнего кадра для индикации активного видео (мс).
VIDEO_ACTIVE_STALE_MS = 2500


def build_ffmpeg_mjpeg_cmd(
    bind_host: str,
    port: int,
    quality: int = 3,
    ffmpeg_bin: str = "ffmpeg",
    fifo_size: int = 262144,
    probesize: int = 131072,
    analyzeduration: int = 350000,
) -> list[str]:
    """Собирает команду `ffmpeg` для низкозадержечного декодирования UDP MPEG-TS в JPEG.

    quality=3 даёт заметно более чёткую картинку на мелком тексте и горизонте,
    а fifo_size=262144 бережёт пиковые пакеты профиля HD (600 кбит/с).
    """
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"Некорректный UDP-порт приёма видео: {port}")
    q = max(2, min(31, int(quality)))
    fifo = max(32768, min(2097152, int(fifo_size)))
    probe = max(32768, min(1048576, int(probesize)))
    analyze = max(100000, min(2000000, int(analyzeduration)))
    host = bind_host.strip() or "0.0.0.0"
    udp_url = f"udp://{host}:{int(port)}?fifo_size={fifo}&overrun_nonfatal=1"
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-fflags", "nobuffer",
        "-flags", "low_delay",
        "-strict", "experimental",
        "-analyzeduration", str(analyze),
        "-probesize", str(probe),
        "-f", "mpegts",
        "-i", udp_url,
        "-an",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-q:v", str(q),
        "pipe:1",
    ]


def iter_jpeg_frames(stream: BinaryIO, chunk_size: int = 8192) -> Iterator[bytes]:
    """Потоково извлекает целые JPEG-кадры (SOI -> SOS -> EOI) из `ffmpeg image2pipe`.

    Поиск EOI (`0xFF 0xD9`) выполняется строго после маркера `SOS` (`0xFF 0xDA`),
    чтобы случайные байты в заголовках/таблицах квантования до сжатых данных не обрезали кадр.
    """
    buf = bytearray()
    step_size = max(64, int(chunk_size))

    while True:
        chunk = stream.read(step_size)
        if not chunk:
            break
        buf.extend(chunk)

        while True:
            soi = buf.find(b"\xff\xd8")
            if soi < 0:
                # Оставляем 1 хвостовой байт на случай границы `0xFF` | `0xD8`.
                if len(buf) > 1:
                    del buf[:-1]
                break
            if soi > 0:
                del buf[:soi]

            if len(buf) > MAX_JPEG_FRAME_BYTES:
                # Защита от битого потока без EOI: ищем следующий SOI.
                next_soi = buf.find(b"\xff\xd8", 2)
                if next_soi > 0:
                    del buf[:next_soi]
                    continue
                buf.clear()
                break

            sos = buf.find(b"\xff\xda", 2)
            if sos < 0:
                break
            eoi = buf.find(b"\xff\xd9", sos + 2)
            if eoi < 0:
                break

            end = eoi + 2
            frame = bytes(buf[:end])
            del buf[:end]
            yield frame


class VideoBridge:
    """Фоновый приёмник UDP-видеопотока и менеджер снимков экрана для веб-пульта."""

    def __init__(
        self,
        db: VdDatabase,
        shots_dir: Path | str | None = None,
        bind_host: str | None = None,
        ffmpeg_bin: str = "ffmpeg",
        on_log: Callable[[str, str], None] | None = None,
    ) -> None:
        """Создаёт видео-мост в остановленном состоянии (запускается при подключении)."""
        self.db = db
        self.shots_dir = Path(shots_dir or DEFAULT_SHOTS_DIR)
        self.bind_host = (bind_host or os.environ.get("VD_VIDEO_BIND_HOST") or "0.0.0.0").strip()
        self.ffmpeg_bin = ffmpeg_bin
        self._on_log = on_log

        self._cond = threading.Condition()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None

        self._running = False
        self._port = int(db.get_settings().get("video_port", 14610))
        self._latest_jpeg: bytes | None = None
        self._frame_seq = 0
        self._last_frame_mono = 0.0
        self._frame_times: deque[float] = deque(maxlen=30)
        self._last_error = ""

    def _emit_log(self, level: str, message: str) -> None:
        """Пишет сообщение в SQLite-журнал и опциональный коллбэк."""
        self.db.add_event(level, "video", message)
        if self._on_log is not None:
            try:
                self._on_log(level, message)
            except Exception:
                pass

    def start(self, port: int | None = None, bind_host: str | None = None) -> None:
        """Запускает фоновый процесс `ffmpeg` на заданном UDP-порту."""
        with self._cond:
            target_port = int(port if port is not None else self.db.get_settings().get("video_port", 14610))
            if not (1 <= target_port <= 65535):
                raise ValueError(f"Некорректный порт видео: {target_port}")
            target_host = (bind_host or self.bind_host).strip() or "0.0.0.0"

            if self._running and self._port == target_port and self.bind_host == target_host:
                return

        self.stop()
        with self._cond:
            self._port = target_port
            self.bind_host = target_host
            self._latest_jpeg = None
            self._frame_seq = 0
            self._last_frame_mono = 0.0
            self._frame_times.clear()
            self._last_error = ""
            self._stop_evt.clear()
            self._running = True
            self._thread = threading.Thread(target=self._run_loop, name="vd-video-bridge", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Останавливает процесс `ffmpeg` и будит всех ожидающих видеопотока клиентов."""
        self._stop_evt.set()
        with self._cond:
            self._running = False
            proc = self._proc
            thread = self._thread
            self._cond.notify_all()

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

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)

        if proc is not None:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        with self._cond:
            self._proc = None
            self._thread = None
            self._latest_jpeg = None
            self._cond.notify_all()

    def close(self) -> None:
        """Алиас `stop()` для симметрии с остальными компонентами."""
        self.stop()

    def latest_frame(self) -> tuple[int, bytes] | None:
        """Возвращает `(seq, jpeg_bytes)` последнего кадра или None."""
        with self._cond:
            if self._latest_jpeg is None:
                return None
            return self._frame_seq, self._latest_jpeg

    def wait_for_frame(self, last_seq: int, timeout: float = 0.5) -> tuple[int, bytes] | None:
        """Блокирующе ждёт кадр новее `last_seq` (для мгновенной отдачи в MJPEG/WS)."""
        deadline = time.monotonic() + max(0.01, float(timeout))
        with self._cond:
            while self._running and not self._stop_evt.is_set():
                if self._latest_jpeg is not None and self._frame_seq > last_seq:
                    return self._frame_seq, self._latest_jpeg
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(timeout=left)
            return None

    def save_screenshot(
        self,
        mode_name: str = "STABILIZE",
        armed: bool = False,
        batt_v: float = 0.0,
        note: str = "",
    ) -> dict[str, Any]:
        """Сохраняет текущий JPEG-кадр в `shots_dir` и регистрирует запись в SQLite."""
        latest = self.latest_frame()
        if latest is None:
            raise RuntimeError("Нет активного видеокадра для сохранения скриншота")
        _seq, jpeg_bytes = latest

        self.shots_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.shots_dir, 0o700)
        except OSError:
            pass

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        candidate = f"shot_{stamp}.jpg"
        out_path = self.shots_dir / candidate
        idx = 1
        while out_path.exists():
            candidate = f"shot_{stamp}_{idx}.jpg"
            out_path = self.shots_dir / candidate
            idx += 1

        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(jpeg_bytes)

        rec = self.db.add_screenshot(
            filename=candidate,
            mode_name=mode_name,
            armed=armed,
            batt_v=batt_v,
            note=note,
        )
        self._emit_log("OK", f"Скриншот сохранён: {candidate} ({len(jpeg_bytes)} Б).")
        return rec

    def get_screenshot_bytes(self, shot_id: int) -> tuple[dict[str, Any], bytes] | None:
        """Безопасно считывает файл сохранённого скриншота по ID из SQLite."""
        rec = self.db.get_screenshot(shot_id)
        if rec is None:
            return None
        safe_name = Path(str(rec["filename"])).name
        file_path = self.shots_dir / safe_name
        if not file_path.is_file():
            return None
        return rec, file_path.read_bytes()

    def stats(self) -> dict[str, Any]:
        """Возвращает метрики видео-моста для статус-бара веб-пульта."""
        now = time.monotonic()
        with self._cond:
            age_ms: int | None = None
            if self._last_frame_mono > 0:
                age_ms = max(0, int((now - self._last_frame_mono) * 1000.0))
            fps = 0.0
            if len(self._frame_times) >= 2:
                span = self._frame_times[-1] - self._frame_times[0]
                if span > 0.05:
                    fps = round((len(self._frame_times) - 1) / span, 1)
            active = bool(self._running and age_ms is not None and age_ms <= VIDEO_ACTIVE_STALE_MS)
            return {
                "running": self._running,
                "active": active,
                "port": self._port,
                "frames_rx": self._frame_seq,
                "age_ms": age_ms,
                "fps": fps,
                "last_error": self._last_error,
            }

    def restart_if_running(self) -> bool:
        """Перезапускает `ffmpeg` с новыми настройками качества/буфера, если приём активен."""
        with self._cond:
            if not self._running:
                return False
            port = self._port
            host = self.bind_host
        self.stop()
        self.start(port=port, bind_host=host)
        return True

    def _run_loop(self) -> None:
        """Запускает и при сбоях аккуратно перезапускает декодер `ffmpeg`."""
        while not self._stop_evt.is_set():
            cfg = self.db.get_settings()
            q = int(cfg.get("video_quality", 3))
            fifo = int(cfg.get("video_fifo_size", 262144))
            probe = int(cfg.get("video_probesize", 131072))
            with self._cond:
                cmd = build_ffmpeg_mjpeg_cmd(
                    self.bind_host,
                    self._port,
                    quality=q,
                    ffmpeg_bin=self.ffmpeg_bin,
                    fifo_size=fifo,
                    probesize=probe,
                )
            proc: subprocess.Popen[bytes] | None = None
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                with self._cond:
                    self._proc = proc
                assert proc.stdout is not None
                for frame in iter_jpeg_frames(proc.stdout):
                    if self._stop_evt.is_set():
                        break
                    now = time.monotonic()
                    with self._cond:
                        self._latest_jpeg = frame
                        self._frame_seq += 1
                        self._last_frame_mono = now
                        self._frame_times.append(now)
                        self._last_error = ""
                        self._cond.notify_all()

                err_txt = ""
                if proc.stderr is not None and not self._stop_evt.is_set():
                    err_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()
                proc.wait(timeout=1.0)
                if err_txt and not self._stop_evt.is_set():
                    with self._cond:
                        self._last_error = err_txt[:240]
                    self._emit_log("WARN", f"Видео RX (:{self._port}): {err_txt[:200]}")
            except FileNotFoundError:
                with self._cond:
                    self._last_error = "ffmpeg не найден на сервере"
                    self._running = False
                    self._cond.notify_all()
                self._emit_log("ERR", "Видео RX: не найден исполняемый файл ffmpeg.")
                return
            except Exception as exc:
                if not self._stop_evt.is_set():
                    with self._cond:
                        self._last_error = str(exc)[:240]
            finally:
                if proc is not None:
                    for pipe in (proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=0.5)
                        except Exception:
                            pass
                with self._cond:
                    if self._proc is proc:
                        self._proc = None

            if not self._stop_evt.is_set():
                self._stop_evt.wait(0.3)
