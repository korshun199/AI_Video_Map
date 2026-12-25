"""Юнит-тесты видео-моста `vd/video_bridge.py` (парсер JPEG и синтетический MPEG-TS)."""

from __future__ import annotations

import io
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from vd.db import VdDatabase
from vd.video_bridge import VideoBridge, build_ffmpeg_mjpeg_cmd, iter_jpeg_frames


def _free_udp_port() -> int:
    """Подбирает свободный локальный UDP-порт для теста."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _ChunkedStream(io.RawIOBase):
    """Поток, отдающий байты мелкими кусками для проверки граничных разрывов маркеров."""

    def __init__(self, data: bytes, chunk: int = 7) -> None:
        self._data = data
        self._pos = 0
        self._chunk = chunk

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:  # noqa: ARG002
        if self._pos >= len(self._data):
            return b""
        end = min(len(self._data), self._pos + self._chunk)
        out = self._data[self._pos:end]
        self._pos = end
        return out


class VideoBridgeTests(unittest.TestCase):
    """Проверка сборки команды ffmpeg, потокового парсера JPEG и живого UDP-приёма."""

    def test_build_cmd_and_jpeg_parser_ignores_pre_sos_eoi(self) -> None:
        """Парсер JPEG не должен резать кадр на `0xFF 0xD9` до маркера SOS (`0xFF 0xDA`)."""
        cmd = build_ffmpeg_mjpeg_cmd("10.77.0.1", 14610, quality=6)
        self.assertIn("mpegts", cmd)
        self.assertIn("mjpeg", cmd)
        self.assertIn("udp://10.77.0.1:14610?fifo_size=262144&overrun_nonfatal=1", cmd)

        with self.assertRaises(ValueError):
            build_ffmpeg_mjpeg_cmd("0.0.0.0", 70000)

        # Кадр 1 содержит ложное 0xFF 0xD9 в DQT до SOS; кадр 2 идёт следом за мусором.
        frame1 = b"\xff\xd8\xff\xdb\x00\x04\xff\xd9\xff\xda\x00\x02\x11\x22\xff\xd9"
        frame2 = b"\xff\xd8\xff\xda\x00\x02\x33\x44\xff\xd9"
        raw = b"\x00\xff\x00" + frame1 + b"\xaa\xbb" + frame2

        parsed = list(iter_jpeg_frames(_ChunkedStream(raw, chunk=5), chunk_size=5))
        self.assertEqual(parsed, [frame1, frame2])

    def test_live_ffmpeg_mpegts_loopback_and_screenshot(self) -> None:
        """Сквозной приём синтетического H.264/MPEG-TS потока через ffmpeg и сохранение скриншота."""
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg не найден в системе")

        port = _free_udp_port()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = VdDatabase(tmp_path / "vd.sqlite")
            shots_dir = tmp_path / "screenshots"
            bridge = VideoBridge(db, shots_dir=shots_dir, bind_host="127.0.0.1")
            sender: subprocess.Popen[bytes] | None = None
            try:
                bridge.start(port=port)

                # Небольшая пауза, чтобы ffmpeg-приёмник успел забиндить UDP-порт.
                time.sleep(0.15)
                tx_cmd = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-re",
                    "-f", "lavfi",
                    "-i", "testsrc=size=320x240:rate=10",
                    "-t", "3",
                    "-vcodec", "libx264",
                    "-preset", "ultrafast",
                    "-tune", "zerolatency",
                    "-g", "10",
                    "-pix_fmt", "yuv420p",
                    "-f", "mpegts",
                    f"udp://127.0.0.1:{port}?pkt_size=1128",
                ]
                sender = subprocess.Popen(tx_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                first = bridge.wait_for_frame(0, timeout=4.0)
                self.assertIsNotNone(first, "Не получен первый JPEG-кадр от локального ffmpeg")
                assert first is not None
                seq1, jpg1 = first
                self.assertTrue(jpg1.startswith(b"\xff\xd8") and jpg1.endswith(b"\xff\xd9"))

                second = bridge.wait_for_frame(seq1, timeout=2.0)
                self.assertIsNotNone(second)

                stats = bridge.stats()
                self.assertTrue(stats["running"])
                self.assertTrue(stats["active"])
                self.assertGreaterEqual(stats["frames_rx"], 2)

                shot = bridge.save_screenshot(mode_name="STABILIZE", armed=False, batt_v=23.6, note="synth")
                self.assertTrue((shots_dir / shot["filename"]).is_file())
                loaded = bridge.get_screenshot_bytes(shot["id"])
                self.assertIsNotNone(loaded)
                assert loaded is not None
                self.assertTrue(loaded[1].startswith(b"\xff\xd8"))
            finally:
                if sender is not None:
                    sender.terminate()
                    try:
                        sender.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        sender.kill()
                        sender.wait(timeout=1.0)
                bridge.stop()
                db.close()


if __name__ == "__main__":
    unittest.main()
