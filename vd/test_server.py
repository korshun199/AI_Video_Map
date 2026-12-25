"""Автотесты HTTP + WebSocket + MJPEG сервера веб-пульта (`vd/server.py`)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# Добавляем корень проекта в sys.path при запуске напрямую.
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from vd.db import VdDatabase
from vd.server import WS_MAGIC_GUID, VdServer
from vd.video_bridge import VideoBridge


def _http_call(
    base_url: str,
    path: str,
    method: str = "GET",
    payload: dict | None = None,
    cookie: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Выполняет HTTP-запрос без сторонних библиотек и возвращает `(status, headers, body)`."""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


def _ws_pack_client_frame(opcode: int, payload: bytes) -> bytes:
    """Упаковывает маскированный клиентский WebSocket-фрейм по RFC 6455."""
    mask = b"\x12\x34\x56\x78"
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(payload[i] ^ mask[i % 4] for i in range(length))
    return bytes(header) + masked


async def _ws_read_server_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """Читает немаскированный серверный WebSocket-фрейм."""
    head = await asyncio.wait_for(reader.readexactly(2), timeout=5)
    opcode = head[0] & 0x0F
    length = head[1] & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", await reader.readexactly(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", await reader.readexactly(8))
    payload = await reader.readexactly(length) if length > 0 else b""
    return opcode, payload


async def _run_all_tests() -> None:
    """Прогоняет все сценарии HTTP-API, авторизации, WebSocket и MJPEG."""
    with tempfile.TemporaryDirectory(prefix="vd_srv_test_") as tmp_dir:
        tmp = Path(tmp_dir)
        db = VdDatabase(tmp / "vd.sqlite3")
        video = VideoBridge(db=db, shots_dir=tmp / "shots")
        srv = VdServer(host="127.0.0.1", port=0, db=db, video=video)
        await srv.start()
        base_url = f"http://127.0.0.1:{srv.bound_port}"

        try:
            # 1. Открытые маршруты и блокировка неавторизованных запросов.
            st, _, raw = await asyncio.to_thread(_http_call, base_url, "/health")
            assert st == 200
            health = json.loads(raw.decode("utf-8"))
            assert health["ok"] is True and health["connected"] is False

            st, _, _ = await asyncio.to_thread(_http_call, base_url, "/")
            assert st == 200

            for protected in ("/api/state", "/api/settings", "/api/events"):
                st, _, _ = await asyncio.to_thread(_http_call, base_url, protected)
                assert st == 401, f"Ожидался 401 для {protected}, получен {st}"

            # 2. Вход с неверным и верным паролем.
            st, _, _ = await asyncio.to_thread(_http_call, base_url, "/api/login", "POST", {"password": "bad"})
            assert st == 401

            st, hdrs, raw = await asyncio.to_thread(_http_call, base_url, "/api/login", "POST", {"password": "1111"})
            assert st == 200
            cookie_val = hdrs["set-cookie"].split(";", 1)[0]
            assert cookie_val.startswith("vd_session=")

            st, _, raw = await asyncio.to_thread(_http_call, base_url, "/api/me", "GET", None, cookie_val)
            assert st == 200 and json.loads(raw.decode("utf-8"))["user"]["username"] == "pilot"

            # 3. Настройки и события.
            st, _, raw = await asyncio.to_thread(
                _http_call, base_url, "/api/settings", "POST", {"target_host": "10.77.0.99"}, cookie_val
            )
            assert st == 200 and json.loads(raw.decode("utf-8"))["settings"]["target_host"] == "10.77.0.99"

            # 4. WebSocket handshake + команды ping и axes.
            reader, writer = await asyncio.open_connection("127.0.0.1", srv.bound_port)
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{srv.bound_port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n"
                f"Cookie: {cookie_val}\r\n\r\n"
            ).encode("ascii")
            writer.write(req)
            await writer.drain()

            resp_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            assert b"101 Switching Protocols" in resp_head
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + WS_MAGIC_GUID).encode("ascii")).digest()
            ).decode("ascii")
            assert expected_accept.encode("ascii") in resp_head

            # Первое сообщение от сервера — state.
            op, payload = await _ws_read_server_frame(reader)
            assert op == 0x1
            msg0 = json.loads(payload.decode("utf-8"))
            assert msg0["type"] == "state" and msg0["data"]["connected"] is False

            # Отправляем ping и проверяем pong.
            writer.write(_ws_pack_client_frame(0x1, json.dumps({"type": "ping", "ts": 12345}).encode("utf-8")))
            await writer.drain()
            pong_seen = False
            for _ in range(5):
                op, payload = await _ws_read_server_frame(reader)
                if op == 0x1:
                    pkt = json.loads(payload.decode("utf-8"))
                    if pkt.get("type") == "pong" and pkt.get("ts") == 12345:
                        pong_seen = True
                        break
            assert pong_seen, "Ответ pong от WebSocket не получен"

            # Отправляем оси и проверяем, что DroneBridge принял их.
            writer.write(
                _ws_pack_client_frame(
                    0x1,
                    json.dumps({"type": "axes", "roll": 0.4, "pitch": -0.2, "yaw": 0.1, "throttle": 0.35}).encode("utf-8"),
                )
            )
            await writer.drain()
            await asyncio.sleep(0.05)
            axes = srv.bridge.get_snapshot()["axes"]
            assert abs(axes["roll"] - 0.4) < 0.01 and abs(axes["throttle"] - 0.35) < 0.01

            writer.write(_ws_pack_client_frame(0x8, b""))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

            # 5. Проверка MJPEG и скриншотов на синтетическом JPEG-кадре.
            fake_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
            with video._cond:
                video._running = True
                video._latest_jpeg = fake_jpg
                video._frame_seq = 1
                video._last_frame_mono = time.monotonic()
                video._cond.notify_all()

            m_reader, m_writer = await asyncio.open_connection("127.0.0.1", srv.bound_port)
            m_writer.write(
                (
                    f"GET /video.mjpg HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{srv.bound_port}\r\n"
                    f"Cookie: {cookie_val}\r\n\r\n"
                ).encode("ascii")
            )
            await m_writer.drain()
            mjpeg_chunk = await asyncio.wait_for(m_reader.read(4096), timeout=5)
            assert b"multipart/x-mixed-replace" in mjpeg_chunk
            assert fake_jpg in mjpeg_chunk
            m_writer.close()
            await m_writer.wait_closed()

            st, _, raw = await asyncio.to_thread(_http_call, base_url, "/api/screenshots", "POST", {"note": "test"}, cookie_val)
            assert st == 201
            shot_id = json.loads(raw.decode("utf-8"))["screenshot"]["id"]

            st, hdrs, raw = await asyncio.to_thread(_http_call, base_url, f"/api/screenshots/{shot_id}", "GET", None, cookie_val)
            assert st == 200 and hdrs["content-type"] == "image/jpeg" and raw == fake_jpg

            # 6. Выход и аннулирование cookie.
            st, _, _ = await asyncio.to_thread(_http_call, base_url, "/api/logout", "POST", {}, cookie_val)
            assert st == 200
            st, _, _ = await asyncio.to_thread(_http_call, base_url, "/api/state", "GET", None, cookie_val)
            assert st == 401
        finally:
            await srv.stop()
            db.close()


import unittest


class VdServerTests(unittest.TestCase):
    """Интеграционные тесты HTTP, WebSocket, MJPEG и скриншотов VdServer."""

    def test_server_http_ws_mjpeg_and_auth(self) -> None:
        """Проверяет авторизацию, REST API, WebSocket-команды, MJPEG и скриншоты."""
        asyncio.run(_run_all_tests())


def main() -> int:
    """Точка входа для запуска тестов сервера напрямую."""
    asyncio.run(_run_all_tests())
    print("VD_SERVER_TESTS_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
