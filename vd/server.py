"""Лёгкий HTTP + WebSocket + MJPEG сервер веб-пульта (stdlib asyncio, без зависимостей)."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import http.cookies
import json
import mimetypes
import os
import signal
import struct
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

# Добавляем корень проекта в sys.path при запуске скрипта напрямую.
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from vd.db import VdDatabase
from vd.drone_bridge import DroneBridge
from vd.video_bridge import VideoBridge

DEFAULT_HOST = os.environ.get("VD_HOST", "127.0.0.1").strip() or "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("VD_PORT", "8092"))
SESSION_COOKIE = "vd_session"
STATIC_DIR = Path(__file__).resolve().parent / "static"
WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HTTP_BODY_BYTES = 1024 * 1024  # 1 МиБ — защита от переполнения памяти.
LOGIN_WINDOW_SEC = 60.0
LOGIN_MAX_ATTEMPTS = 12

# Минимальная резервная HTML-страница на случай, если static/index.html ещё не создан.
_FALLBACK_INDEX_HTML = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>AI_Video_Map — Веб-пульт</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #101418; color: #e6edf3; margin: 2rem; }
    .card { max-width: 420px; padding: 1.5rem; background: #182028; border-radius: 10px; border: 1px solid #2b3847; }
    input, button { padding: .6rem .8rem; border-radius: 6px; border: 1px solid #354556; background: #0d1217; color: #fff; }
    button { background: #1f6feb; border: none; cursor: pointer; font-weight: 600; }
    pre { background: #0d1217; padding: .8rem; border-radius: 6px; overflow: auto; }
  </style>
</head>
<body>
  <div class="card">
    <h2>AI_Video_Map — Веб-пульт</h2>
    <p>Сервер <code>vd/server.py</code> запущен. Интерфейс <code>vd/static/index.html</code> подключается следующим этапом.</p>
    <p><a href="/health" style="color:#58a6ff">/health</a></p>
  </div>
</body>
</html>
"""

_HTTP_REASONS = {
    200: "OK",
    201: "Created",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
}


def _guess_mime(path: Path) -> str:
    """Определяет MIME-тип статического файла с корректной кодировкой UTF-8."""
    ext = path.suffix.lower()
    if ext == ".html":
        return "text/html; charset=utf-8"
    if ext == ".js":
        return "application/javascript; charset=utf-8"
    if ext == ".css":
        return "text/css; charset=utf-8"
    if ext == ".json":
        return "application/json; charset=utf-8"
    if ext == ".svg":
        return "image/svg+xml"
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def _parse_cookies(cookie_header: str) -> dict[str, str]:
    """Извлекает словарь cookies из HTTP-заголовка Cookie."""
    if not cookie_header:
        return {}
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return {}
    return {k: v.value for k, v in jar.items()}


def _build_ws_frame(opcode: int, payload: bytes) -> bytes:
    """Упаковывает серверный WebSocket-фрейм (без маски, по RFC 6455)."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


async def _read_ws_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    """Читает один клиентский WebSocket-фрейм; при EOF или close возвращает None."""
    try:
        head = await reader.readexactly(2)
    except (asyncio.IncompleteReadError, ConnectionResetError, OSError):
        return None

    b1, b2 = head[0], head[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F

    if length == 126:
        ext = await reader.readexactly(2)
        (length,) = struct.unpack("!H", ext)
    elif length == 127:
        ext = await reader.readexactly(8)
        (length,) = struct.unpack("!Q", ext)

    if length > 256 * 1024:
        raise ValueError("Слишком большой WebSocket-пакет")

    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length > 0 else b""

    if masked and payload:
        payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(len(payload)))

    if opcode == 0x8:  # CLOSE
        return None
    return opcode, payload


class VdServer:
    """Асинхронный HTTP + WebSocket + MJPEG сервер веб-пульта."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        db: VdDatabase | None = None,
        video: VideoBridge | None = None,
        bridge: DroneBridge | None = None,
        static_dir: Path | str | None = None,
    ) -> None:
        """Создаёт сервер и связывает БД, видео-мост и UDP-мост управления."""
        self.host = host
        self.port = int(port)
        self._owns_db = db is None
        self.db = db or VdDatabase()
        self.video = video or VideoBridge(self.db)
        self.static_dir = Path(static_dir or STATIC_DIR).resolve()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._stopping = False
        self._ws_clients: set[asyncio.Queue[str]] = set()
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._last_ws_push = 0.0
        self._ws_push_pending = False
        self._login_attempts: dict[str, list[float]] = {}

        if bridge is not None:
            self.bridge = bridge
        else:
            self.bridge = DroneBridge(
                db=self.db,
                on_update=self._on_bridge_update,
                video_stats_fn=self.video.stats,
            )

    @property
    def bound_port(self) -> int:
        """Возвращает фактический TCP-порт после запуска (полезно при port=0 в тестах)."""
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    def _on_bridge_update(self, snapshot: dict[str, Any]) -> None:
        """Коллбэк из потока DroneBridge: планирует рассылку снимка в WebSocket."""
        loop = self._loop
        if loop is None or loop.is_closed() or not self._ws_clients:
            return
        loop.call_soon_threadsafe(self._schedule_ws_broadcast, snapshot)

    def _schedule_ws_broadcast(self, snapshot: dict[str, Any]) -> None:
        """Ограничивает частоту рассылки в WS до ~25 Гц и шлёт свежий снимок."""
        if not self._ws_clients:
            return
        now = time.monotonic()
        if now - self._last_ws_push >= 0.04:
            self._last_ws_push = now
            self._broadcast_ws_now(snapshot)
            return
        if not self._ws_push_pending and self._loop is not None:
            self._ws_push_pending = True
            self._loop.call_later(0.04, self._flush_ws_broadcast)

    def _flush_ws_broadcast(self) -> None:
        """Отложенная отправка актуального снимка после троттлинга."""
        self._ws_push_pending = False
        if not self._ws_clients:
            return
        self._last_ws_push = time.monotonic()
        self._broadcast_ws_now(self.bridge.get_snapshot())

    def _broadcast_ws_now(self, snapshot: dict[str, Any]) -> None:
        """Кладёт JSON-снимок во все активные очереди WebSocket-клиентов."""
        msg = json.dumps({"type": "state", "data": snapshot}, ensure_ascii=False)
        for q in list(self._ws_clients):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    async def start(self) -> None:
        """Запускает TCP-сервер asyncio."""
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(
            self._handle_client_wrapper,
            host=self.host,
            port=self.port,
            reuse_address=True,
        )
        self.db.add_event("INFO", "server", f"Веб-пульт запущен на http://{self.host}:{self.bound_port}")

    async def stop(self) -> None:
        """Останавливает сервер, закрывает мосты и активные соединения без дедлока."""
        self._stopping = True

        # Сначала прекращаем приём новых подключений (без wait_closed, чтобы Python 3.12+ не ждал старые MJPEG/WS).
        if self._server is not None:
            self._server.close()

        # Уведомляем WS-клиентов и закрываем видео-мост, чтобы разбудить wait_for_frame.
        for q in list(self._ws_clients):
            try:
                q.put_nowait("__CLOSE__")
            except asyncio.QueueFull:
                pass
        self.bridge.close()
        self.video.close()

        # Отменяем и дожидаемся всех клиентских задач.
        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
            self._active_tasks.clear()

        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            self._server = None

        if self._owns_db:
            self.db.close()

    def _handle_client_wrapper(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Регистрирует задачу клиентского соединения для корректного shutdown."""
        task = asyncio.create_task(self._handle_connection(reader, writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        """Отправляет HTTP/1.1 ответ и закрывает соединение."""
        reason = _HTTP_REASONS.get(status, "OK")
        lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers:
                lines.append(f"{k}: {v}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        writer.write(head + body)
        await writer.drain()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        """Сериализует словарь в JSON и отправляет HTTP-ответ."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_response(writer, status, body, "application/json; charset=utf-8", extra_headers)

    def _check_rate_limit(self, client_ip: str) -> bool:
        """Проверяет ограничение числа попыток входа с одного IP."""
        now = time.monotonic()
        history = [ts for ts in self._login_attempts.get(client_ip, []) if now - ts < LOGIN_WINDOW_SEC]
        if len(history) >= LOGIN_MAX_ATTEMPTS:
            self._login_attempts[client_ip] = history
            return False
        history.append(now)
        self._login_attempts[client_ip] = history
        return True

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Разбирает HTTP-запрос и направляет в REST, статику, MJPEG или WebSocket."""
        peer = writer.get_extra_info("peername")
        client_ip = str(peer[0]) if isinstance(peer, tuple) and peer else "unknown"
        keep_open = False
        try:
            req_line_raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not req_line_raw:
                return
            req_line = req_line_raw.decode("latin-1").strip()
            parts = req_line.split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, {"ok": False, "error": "Некорректный HTTP-запрос"})
                return
            method, raw_target = parts[0].upper(), parts[1]

            headers: dict[str, str] = {}
            while True:
                line_raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not line_raw or line_raw in (b"\r\n", b"\n"):
                    break
                line = line_raw.decode("latin-1").strip()
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_len = int(headers.get("content-length", "0") or "0")
            if content_len > MAX_HTTP_BODY_BYTES:
                await self._send_json(writer, 413, {"ok": False, "error": "Тело запроса слишком велико"})
                return
            body = await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0) if content_len > 0 else b""

            parsed = urlparse(raw_target)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)
            cookies = _parse_cookies(headers.get("cookie", ""))
            token = cookies.get(SESSION_COOKIE)
            session = self.db.get_session(token)

            # WebSocket upgrade на /ws (только для авторизованной сессии).
            if path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
                if session is None:
                    await self._send_json(writer, 401, {"ok": False, "error": "Требуется авторизация"})
                    return
                ws_key = headers.get("sec-websocket-key", "")
                if not ws_key:
                    await self._send_json(writer, 400, {"ok": False, "error": "Отсутствует Sec-WebSocket-Key"})
                    return
                keep_open = True
                await self._handle_websocket(reader, writer, ws_key)
                return

            # Поток MJPEG (только для авторизованной сессии).
            if path == "/video.mjpg":
                if session is None:
                    await self._send_json(writer, 401, {"ok": False, "error": "Требуется авторизация"})
                    return
                keep_open = True
                await self._handle_mjpeg(reader, writer)
                return

            await self._dispatch_http(method, path, query, body, headers, client_ip, session, token, writer)

        except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            try:
                await self._send_json(writer, 500, {"ok": False, "error": str(exc)})
            except Exception:
                pass
        finally:
            if not keep_open:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

    async def _dispatch_http(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: bytes,
        headers: dict[str, str],
        client_ip: str,
        session: dict[str, Any] | None,
        token: str | None,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Маршрутизирует HTTP GET/POST запросы к API и статическим файлам."""
        # Открытые маршруты (без авторизации).
        if method == "GET" and path == "/health":
            snap = self.bridge.get_snapshot()
            await self._send_json(
                writer,
                200,
                {"ok": True, "connected": snap["connected"], "online": snap["online"]},
            )
            return

        if method == "GET" and path == "/":
            index_file = self.static_dir / "index.html"
            if index_file.is_file():
                await self._send_response(writer, 200, index_file.read_bytes(), "text/html; charset=utf-8")
            else:
                await self._send_response(writer, 200, _FALLBACK_INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if method == "GET" and path.startswith("/static/"):
            rel = path[len("/static/") :]
            target = (self.static_dir / rel).resolve()
            if not str(target).startswith(str(self.static_dir)) or not target.is_file():
                await self._send_json(writer, 404, {"ok": False, "error": "Файл не найден"})
                return
            await self._send_response(writer, 200, target.read_bytes(), _guess_mime(target))
            return

        if method == "POST" and path == "/api/login":
            if not self._check_rate_limit(client_ip):
                await self._send_json(writer, 429, {"ok": False, "error": "Слишком много попыток входа. Подождите минуту."})
                return
            data = self._parse_json(body)
            if data is None:
                await self._send_json(writer, 400, {"ok": False, "error": "Ожидается JSON"})
                return
            user = self.db.authenticate_password(str(data.get("password", "")))
            if user is None:
                self.db.add_event("WARN", "auth", f"Неудачный вход с {client_ip}")
                await self._send_json(writer, 401, {"ok": False, "error": "Неверный пароль"})
                return
            new_token = self.db.create_session(
                username=user["username"],
                security_level=user["security_level"],
                remote_ip=headers.get("x-real-ip", client_ip),
                user_agent=headers.get("user-agent", ""),
            )
            self.db.add_event("OK", "auth", f"Вход пользователя {user['username']} ({client_ip})")
            cookie = f"{SESSION_COOKIE}={new_token}; HttpOnly; SameSite=Lax; Path=/"
            await self._send_json(writer, 200, {"ok": True, "user": user}, [("Set-Cookie", cookie)])
            return

        if method == "POST" and path == "/api/logout":
            self.db.delete_session(token)
            cookie = f"{SESSION_COOKIE}=deleted; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
            await self._send_json(writer, 200, {"ok": True}, [("Set-Cookie", cookie)])
            return

        # Все последующие маршруты требуют действующую сессию.
        if session is None:
            await self._send_json(writer, 401, {"ok": False, "error": "Требуется авторизация"})
            return

        if method == "GET" and path == "/api/me":
            await self._send_json(writer, 200, {"ok": True, "user": session})
            return

        if method == "GET" and path == "/api/state":
            await self._send_json(writer, 200, {"ok": True, "state": self.bridge.get_snapshot()})
            return

        if method == "GET" and path == "/api/settings/schema":
            await self._send_json(writer, 200, {"ok": True, "schema": self.db.get_settings_schema()})
            return

        if method == "GET" and path == "/api/settings":
            await self._send_json(writer, 200, {"ok": True, "settings": self.db.get_settings()})
            return

        if method == "POST" and path == "/api/settings":
            data = self._parse_json(body)
            if data is None:
                await self._send_json(writer, 400, {"ok": False, "error": "Ожидается JSON"})
                return
            before = self.db.get_settings()
            try:
                updated = self.db.update_settings(data)
            except (ValueError, TypeError) as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            video_keys = ("video_quality", "video_fifo_size", "video_probesize")
            if any(before.get(k) != updated.get(k) for k in video_keys):
                if self.video.restart_if_running():
                    self.db.add_event("INFO", "video", "Декодер перезапущен с новыми параметрами качества")
            await self._send_json(writer, 200, {"ok": True, "settings": updated})
            return

        if method == "POST" and path == "/api/settings/reset":
            data = self._parse_json(body) if body else {}
            keys = data.get("keys") if isinstance(data, dict) and isinstance(data.get("keys"), list) else None
            updated = self.db.reset_settings(keys=keys)
            self.video.restart_if_running()
            await self._send_json(writer, 200, {"ok": True, "settings": updated})
            return

        if method == "POST" and path == "/api/password":
            data = self._parse_json(body)
            if data is None:
                await self._send_json(writer, 400, {"ok": False, "error": "Ожидается JSON"})
                return
            try:
                changed = self.db.change_password(
                    str(data.get("old_password", "")),
                    str(data.get("new_password", "")),
                    username=session["username"],
                )
            except ValueError as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            if not changed:
                await self._send_json(writer, 403, {"ok": False, "error": "Старый пароль неверный"})
                return
            self.db.add_event("OK", "auth", f"Пароль изменён ({session['username']})")
            await self._send_json(writer, 200, {"ok": True})
            return

        if method == "GET" and path == "/api/events":
            limit = int((query.get("limit") or ["150"])[0])
            await self._send_json(writer, 200, {"ok": True, "events": self.db.list_events(limit=limit)})
            return

        if method == "POST" and path == "/api/events/clear":
            self.db.clear_events()
            await self._send_json(writer, 200, {"ok": True})
            return

        if method == "GET" and path == "/api/screenshots":
            limit = int((query.get("limit") or ["30"])[0])
            await self._send_json(writer, 200, {"ok": True, "screenshots": self.db.list_screenshots(limit=limit)})
            return

        if method == "POST" and path == "/api/screenshots":
            data = self._parse_json(body) or {}
            snap = self.bridge.get_snapshot()
            tlm = snap.get("telemetry") or {}
            try:
                rec = self.video.save_screenshot(
                    mode_name=str(snap.get("mode_name", "STABILIZE")),
                    armed=bool(snap.get("armed", False)),
                    batt_v=float(tlm.get("batt_v", 0.0)),
                    note=str(data.get("note", "")),
                )
            except RuntimeError as exc:
                await self._send_json(writer, 409, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 201, {"ok": True, "screenshot": rec})
            return

        if method == "GET" and path.startswith("/api/screenshots/"):
            raw_id = path[len("/api/screenshots/") :]
            if not raw_id.isdigit():
                await self._send_json(writer, 400, {"ok": False, "error": "Некорректный ID скриншота"})
                return
            found = self.video.get_screenshot_bytes(int(raw_id))
            if found is None:
                await self._send_json(writer, 404, {"ok": False, "error": "Скриншот не найден"})
                return
            _rec, img_bytes = found
            await self._send_response(writer, 200, img_bytes, "image/jpeg")
            return

        if method == "POST" and path == "/api/connect":
            data = self._parse_json(body) if body else {}
            if data is None:
                await self._send_json(writer, 400, {"ok": False, "error": "Ожидается JSON"})
                return
            settings = self.db.get_settings()
            try:
                vport = int(data.get("video_port", settings.get("video_port", 14610)))
                self.video.start(port=vport)
                state = self.bridge.connect(data)
            except (ValueError, TypeError, OSError) as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": True, "state": state})
            return

        if method == "POST" and path == "/api/disconnect":
            state = self.bridge.disconnect()
            self.video.stop()
            await self._send_json(writer, 200, {"ok": True, "state": state})
            return

        if method == "POST" and path == "/api/estop":
            state = self.bridge.estop()
            await self._send_json(writer, 200, {"ok": True, "state": state})
            return

        if method == "GET" and path == "/api/test/diag":
            await self._send_json(writer, 405, {"ok": False, "error": "Используйте POST"})
            return

        if method == "POST" and path == "/api/test/diag":
            try:
                seq = self.bridge.request_diag_sensors()
            except RuntimeError as exc:
                await self._send_json(writer, 409, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": True, "seq": seq})
            return

        if method == "POST" and path == "/api/test/motor":
            data = self._parse_json(body) or {}
            if str(data.get("action", "")).lower() == "stop":
                try:
                    seq = self.bridge.request_motor_stop()
                except RuntimeError as exc:
                    await self._send_json(writer, 409, {"ok": False, "error": str(exc)})
                    return
                await self._send_json(writer, 200, {"ok": True, "seq": seq})
                return
            try:
                seq = self.bridge.request_motor_test(
                    motor=int(data.get("motor", data.get("motor_idx", 1))),
                    pct=int(data.get("pct", data.get("throttle_pct", 5))),
                    duration_s=float(data.get("duration_s", 1.0)),
                    props_removed=bool(data.get("props_removed", False)),
                )
            except (ValueError, RuntimeError) as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": True, "seq": seq})
            return

        if method == "POST" and path == "/api/video/ctrl":
            data = self._parse_json(body) or {}
            try:
                profile = self.bridge.request_video_ctrl(
                    profile=str(data.get("profile", "cycle")),
                    test_pattern=bool(data.get("test_pattern", False)),
                )
            except (ValueError, RuntimeError) as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": True, "profile": profile})
            return

        if method == "POST" and path == "/api/esp_led":
            data = self._parse_json(body) or {}
            led_mode = str(data.get("mode", data.get("action", "cycle"))).strip().lower()
            if led_mode == "toggle":
                led_mode = "cycle"
            try:
                state_name = self.bridge.request_esp_led(
                    mode=led_mode,
                    duration_s=int(data.get("duration_s", 10)),
                    freq_hz=int(data.get("freq_hz", data.get("hz", 2))),
                )
            except (ValueError, RuntimeError) as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": True, "esp_led_state": state_name})
            return

        await self._send_json(writer, 404, {"ok": False, "error": "Маршрут не найден"})

    @staticmethod
    def _parse_json(body: bytes) -> dict[str, Any] | None:
        """Безопасно разбирает JSON-объект из тела HTTP-запроса."""
        if not body:
            return {}
        try:
            obj = json.loads(body.decode("utf-8"))
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None

    async def _handle_mjpeg(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Стримит актуальные JPEG-кадры из VideoBridge в формате multipart MJPEG."""
        head = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: multipart/x-mixed-replace; boundary=frame\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head)
        await writer.drain()

        last_seq = 0
        latest = self.video.latest_frame()
        if latest is not None:
            last_seq, jpg = latest
            part = (
                f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                + jpg
                + b"\r\n"
            )
            writer.write(part)
            await writer.drain()

        # Параллельно отслеживаем закрытие сокета клиентом, чтобы не ждать следующего кадра.
        eof_task = asyncio.create_task(reader.read(1))
        try:
            while not self._stopping and not writer.is_closing() and not eof_task.done():
                nxt = await asyncio.to_thread(self.video.wait_for_frame, last_seq, 0.25)
                if self._stopping or writer.is_closing() or eof_task.done():
                    break
                if nxt is None:
                    continue
                last_seq, jpg = nxt
                part = (
                    f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                    + jpg
                    + b"\r\n"
                )
                writer.write(part)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
            pass
        finally:
            eof_task.cancel()
            await asyncio.gather(eof_task, return_exceptions=True)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ws_key: str,
    ) -> None:
        """Обслуживает WebSocket-подключение: пушит состояние и принимает команды управления."""
        accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        writer.write(handshake)
        await writer.drain()

        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=16)
        self._ws_clients.add(queue)
        queue.put_nowait(json.dumps({"type": "state", "data": self.bridge.get_snapshot()}, ensure_ascii=False))

        async def _writer_loop() -> None:
            while True:
                msg = await queue.get()
                if msg == "__CLOSE__":
                    writer.write(_build_ws_frame(0x8, b""))
                    await writer.drain()
                    break
                writer.write(_build_ws_frame(0x1, msg.encode("utf-8")))
                await writer.drain()

        writer_task = asyncio.create_task(_writer_loop())
        try:
            while True:
                frame = await _read_ws_frame(reader)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x9:  # PING -> PONG
                    writer.write(_build_ws_frame(0xA, payload))
                    await writer.drain()
                    continue
                if opcode != 0x1:
                    continue
                self._process_ws_command(payload.decode("utf-8", errors="replace"), queue)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, ValueError):
            pass
        finally:
            self._ws_clients.discard(queue)
            writer_task.cancel()
            await asyncio.gather(writer_task, return_exceptions=True)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def _process_ws_command(self, text: str, queue: asyncio.Queue[str]) -> None:
        """Разбирает входящую JSON-команду от браузера по WebSocket."""
        try:
            msg = json.loads(text)
        except Exception:
            return
        if not isinstance(msg, dict):
            return

        cmd = str(msg.get("type", "")).lower()
        try:
            if cmd == "axes":
                src = msg.get("source")
                self.bridge.set_axes(
                    roll=float(msg.get("roll", 0.0)),
                    pitch=float(msg.get("pitch", 0.0)),
                    yaw=float(msg.get("yaw", 0.0)),
                    throttle=float(msg.get("throttle", 0.0)),
                    source=str(src) if src is not None else None,
                )
            elif cmd == "heartbeat":
                self.bridge.client_heartbeat()
            elif cmd == "mode":
                self.bridge.set_mode(msg.get("mode", "STABILIZE"))
            elif cmd == "arm":
                self.bridge.arm_step()
            elif cmd == "disarm":
                self.bridge.disarm()
            elif cmd == "estop":
                self.bridge.estop()
            elif cmd == "reset_trim":
                self.bridge.reset_trim()
            elif cmd == "esp_led":
                led_mode = str(msg.get("mode", msg.get("action", "cycle"))).strip().lower()
                if led_mode == "toggle":
                    led_mode = "cycle"
                self.bridge.request_esp_led(
                    mode=led_mode,
                    duration_s=int(msg.get("duration_s", 3)),
                    freq_hz=int(msg.get("freq_hz", msg.get("hz", 2))),
                )
            elif cmd == "video_ctrl":
                self.bridge.request_video_ctrl(str(msg.get("profile", "cycle")))
            elif cmd == "ping":
                pong = json.dumps({"type": "pong", "ts": msg.get("ts")}, ensure_ascii=False)
                if not queue.full():
                    queue.put_nowait(pong)
        except Exception as exc:
            err = json.dumps({"type": "error", "error": str(exc)}, ensure_ascii=False)
            if not queue.full():
                queue.put_nowait(err)


async def _run_server_forever(host: str, port: int, db_path: str | None) -> None:
    """Запускает VdServer и ждёт SIGINT/SIGTERM."""
    db = VdDatabase(db_path) if db_path else VdDatabase()
    srv = VdServer(host=host, port=port, db=db)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await srv.start()
    print(f"[vd.server] Веб-пульт слушает http://{srv.host}:{srv.bound_port}", flush=True)
    try:
        await stop_event.wait()
    finally:
        await srv.stop()
        db.close()


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI для запуска сервера веб-пульта."""
    parser = argparse.ArgumentParser(description="Веб-пульт дрона AI_Video_Map (HTTP/WS/MJPEG)")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Адрес прослушивания (по умолчанию {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Порт (по умолчанию {DEFAULT_PORT})")
    parser.add_argument("--db", default=None, help="Путь к SQLite-базе")
    args = parser.parse_args(argv)

    try:
        asyncio.run(_run_server_forever(args.host, args.port, args.db))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
