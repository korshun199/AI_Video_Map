"""Слой базы данных SQLite для веб-пульта `vd` (аутентификация, сессии, настройки, журнал, снимки).

Безопасность:
- пароли хранятся только в виде солёного PBKDF2-HMAC-SHA256 хэша (на этапе разработки
  создаётся тестовый пользователь с паролем «1111», уровень секретности `security_level=1`);
- токены сессий хранятся только в виде SHA-256 хэша;
- в БД заложены поля уровней секретности и режима шифрования для дальнейшего развития.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any

# Базовый каталог пакета vd.
VD_PACKAGE_DIR = Path(__file__).resolve().parent
# Каталог проекта (корень AI_Video_Map1 или каталог деплоя на VPS).
PROJECT_ROOT = VD_PACKAGE_DIR.parent
DEFAULT_DATA_DIR = Path(os.environ.get("VD_DATA_DIR") or (VD_PACKAGE_DIR / "data"))
DEFAULT_DB_PATH = Path(os.environ.get("VD_DB_PATH") or (DEFAULT_DATA_DIR / "vd.sqlite"))
DEFAULT_SHOTS_DIR = Path(os.environ.get("VD_SHOTS_DIR") or (DEFAULT_DATA_DIR / "screenshots"))

# Тестовый пароль по умолчанию на этапе разработки (легко сменить через веб-настройки).
DEFAULT_TEST_USERNAME = "pilot"
DEFAULT_TEST_PASSWORD = "1111"
SESSION_TTL_SEC = 12 * 3600
MAX_EVENTS_ROWS = 2000


def _utc_iso(ts: float | None = None) -> str:
    """Возвращает текущее UTC-время в формате ISO-8601."""
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_hms() -> str:
    """Возвращает локальное время ЧЧ:ММ:СС для терминала веб-пульта."""
    return datetime.now().strftime("%H:%M:%S")


def hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    """Возвращает пару `(salt_hex, pbkdf2_hash_hex)` для безопасного хранения пароля."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return salt.hex(), digest.hex()


def verify_password_hash(password: str, salt_hex: str, expected_hash_hex: str) -> bool:
    """Сравнивает введённый пароль с сохранённым PBKDF2-хэшем за постоянное время."""
    _, actual = hash_password(password, salt_hex=salt_hex)
    return hmac.compare_digest(actual, expected_hash_hex)


def hash_session_token(token: str) -> str:
    """Возвращает SHA-256 хэш сессионного токена."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


SETTINGS_SCHEMA_PATH = PROJECT_ROOT / "remote" / "settings_schema.json"
_HEX_COLOR_KEYS = {
    "color_bg", "color_panel", "color_panel_alt", "color_border",
    "color_text", "color_muted", "color_accent", "color_accent_text",
    "color_ok", "color_warn", "color_danger", "color_hud_sky", "color_hud_ground",
}


def load_settings_schema() -> dict[str, Any]:
    """Читает единую схему параметров пульта из `remote/settings_schema.json`."""
    if SETTINGS_SCHEMA_PATH.is_file():
        try:
            raw = json.loads(SETTINGS_SCHEMA_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("fields"), list):
                return raw
        except (OSError, ValueError, TypeError):
            pass
    return {"schema_version": 1, "groups": [], "theme_presets": {}, "fields": []}


def _is_hex_color(value: str) -> bool:
    """Проверяет формат цвета `#RGB`, `#RRGGBB` или `#RRGGBBAA`."""
    if not value.startswith("#"):
        return False
    hex_part = value[1:]
    if len(hex_part) not in (3, 6, 8):
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in hex_part)


def _validate_field_value(field: dict[str, Any], raw_val: Any) -> Any:
    """Валидирует одно значение настройки строго по описанию из `settings_schema.json`."""
    key = str(field["key"])
    ftype = str(field.get("type", "text"))

    if ftype == "bool":
        if isinstance(raw_val, bool):
            return raw_val
        if isinstance(raw_val, (int, float)) and raw_val in (0, 1):
            return bool(raw_val)
        raise ValueError(f"Для {key} ожидается булево значение")

    if ftype == "select":
        val = str(raw_val).strip()
        # Совместимость со старым именем светлой темы `light` -> `light_field`.
        if key == "active_theme" and val == "light":
            val = "light_field"
        allowed = [str(opt[0]) for opt in field.get("options", [])]
        if allowed and val not in allowed:
            raise ValueError(f"Недопустимое значение {key}: {val!r}")
        return val

    if ftype == "color":
        val = str(raw_val).strip()
        if not _is_hex_color(val):
            raise ValueError(f"Некорректный цвет {key}: {val!r}")
        return val

    if ftype in ("number", "range"):
        step = field.get("step", 1)
        is_int = isinstance(step, int) and isinstance(field.get("default"), int)
        num = int(raw_val) if is_int and not isinstance(raw_val, float) else float(raw_val)
        if is_int and isinstance(raw_val, float) and raw_val.is_integer():
            num = int(raw_val)
        lo = field.get("min")
        hi = field.get("max")
        if lo is not None and num < lo:
            raise ValueError(f"Значение {key}={num} меньше минимума {lo}")
        if hi is not None and num > hi:
            raise ValueError(f"Значение {key}={num} больше максимума {hi}")
        if isinstance(num, float):
            return round(num, 4)
        return num

    # Текстовые параметры: запрещаем переносы строк и слишком длинные значения.
    val = str(raw_val).strip()
    if len(val) > 128 or "\n" in val or "\r" in val:
        raise ValueError(f"Некорректная строка для {key}")
    if key == "target_host" and (not val or any(ch.isspace() for ch in val)):
        raise ValueError("Некорректный адрес борта target_host")
    return val


def load_default_vd_settings() -> dict[str, Any]:
    """Собирает стартовые настройки из схемы, `remote/ui_config.json` и безопасных дефолтов."""
    defaults: dict[str, Any] = {
        "active_theme": "dark_aviation",
        "target_host": "10.77.0.2",
        "target_port": 14600,
        "local_port": 0,
        "rate_hz": 25.0,
        "stale_ms": 1000,
        "video_port": 14610,
        "auto_start_profile": "ppp",
        "video_quality": 3,
        "video_fifo_size": "262144",
        "video_probesize": "131072",
        "hud_enabled": True,
        "hud_opacity": 0.9,
        "show_grid": True,
        "input_source": "keyboard",
        "batt_warn_v": 22.2,
        "batt_danger_v": 21.0,
        "channel_label": "VPS WireGuard · UDP 25 Гц",
        "security_mode": "test_password_l1",
        "security_level": 1,
    }
    schema = load_settings_schema()
    for field in schema.get("fields", []):
        key = field.get("key")
        if key and "default" in field:
            defaults[str(key)] = field["default"]

    ui_cfg_path = PROJECT_ROOT / "remote" / "ui_config.json"
    if ui_cfg_path.is_file():
        try:
            raw = json.loads(ui_cfg_path.read_text(encoding="utf-8"))
            app_cfg = raw.get("app", {})
            net = raw.get("network", {})
            vid = raw.get("video", {})
            sb = raw.get("status_bar", {})
            defaults.update(
                {
                    "app_title": str(app_cfg.get("title", defaults.get("app_title", "Маша Т16"))),
                    "app_version": str(app_cfg.get("version", defaults.get("app_version", "v.1.0"))),
                    "app_subtitle": str(app_cfg.get("subtitle", defaults.get("app_subtitle", "Пульт управления БПЛА"))),
                    "active_theme": str(raw.get("active_theme", defaults["active_theme"])),
                    "target_host": str(net.get("target_host", defaults["target_host"])),
                    "target_port": int(net.get("target_port", defaults["target_port"])),
                    "local_port": int(net.get("local_port", defaults["local_port"])),
                    "rate_hz": float(net.get("rate_hz", defaults["rate_hz"])),
                    "stale_ms": int(net.get("stale_ms", defaults["stale_ms"])),
                    "video_port": int(net.get("video_port", defaults["video_port"])),
                    "auto_start_profile": str(vid.get("auto_start_profile", defaults["auto_start_profile"])),
                    "hud_enabled": bool(vid.get("hud_enabled", defaults["hud_enabled"])),
                    "hud_opacity": float(vid.get("hud_opacity", defaults["hud_opacity"])),
                    "show_grid": bool(vid.get("show_grid", defaults["show_grid"])),
                    "channel_label": str(sb.get("channel_label", defaults["channel_label"])),
                }
            )
        except (OSError, ValueError, TypeError):
            pass
    return defaults


class VdDatabase:
    """Потокобезопасное хранилище SQLite для веб-пульта `vd`."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        """Открывает или создаёт базу SQLite и инициализирует таблицы."""
        self.db_path = Path(db_path or DEFAULT_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        """Аккуратно закрывает соединение с SQLite."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "VdDatabase":
        """Поддержка контекстного менеджера `with VdDatabase(...) as db:`."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Закрывает соединение при выходе из блока `with`."""
        self.close()

    def _init_schema(self) -> None:
        """Создаёт таблицы и засевает тестовые данные при первом запуске."""
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                security_level INTEGER NOT NULL DEFAULT 1,
                security_label TEXT NOT NULL DEFAULT 'Тестовый доступ',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                security_level INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                remote_ip TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_iso TEXT NOT NULL,
                hms TEXT NOT NULL,
                level TEXT NOT NULL,
                source TEXT NOT NULL,
                message TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS screenshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_iso TEXT NOT NULL,
                filename TEXT NOT NULL UNIQUE,
                mode_name TEXT NOT NULL,
                armed INTEGER NOT NULL DEFAULT 0,
                batt_v REAL NOT NULL DEFAULT 0.0,
                note TEXT NOT NULL DEFAULT ''
            );
            """
        )

        # Засеваем тестового пользователя, если таблица ещё пуста.
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        if int(row["cnt"]) == 0:
            now_iso = _utc_iso()
            salt, digest = hash_password(DEFAULT_TEST_PASSWORD)
            self._conn.execute(
                """
                INSERT INTO users (username, password_salt, password_hash, security_level, security_label, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    DEFAULT_TEST_USERNAME,
                    salt,
                    digest,
                    1,
                    "Тестовый доступ · уровень 1 (без шифрования)",
                    now_iso,
                    now_iso,
                ),
            )

        # Засеваем отсутствующие ключи настроек, не затирая уже сохранённые.
        now_iso = _utc_iso()
        for key, value in load_default_vd_settings().items():
            self._conn.execute(
                """
                INSERT OR IGNORE INTO settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(value, ensure_ascii=False), now_iso),
            )
        self._conn.commit()

    def authenticate_password(self, password: str) -> dict[str, Any] | None:
        """Проверяет пароль среди активных записей пользователей и возвращает профиль или None."""
        candidate = str(password)
        if not candidate:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, username, password_salt, password_hash, security_level, security_label FROM users ORDER BY id ASC"
            ).fetchall()
            for row in rows:
                if verify_password_hash(candidate, str(row["password_salt"]), str(row["password_hash"])):
                    return {
                        "id": int(row["id"]),
                        "username": str(row["username"]),
                        "security_level": int(row["security_level"]),
                        "security_label": str(row["security_label"]),
                    }
        return None

    def change_password(self, old_password: str, new_password: str, username: str = DEFAULT_TEST_USERNAME) -> bool:
        """Меняет пароль пользователя в SQLite после проверки старого пароля."""
        new_pw = str(new_password)
        if len(new_pw) < 4 or len(new_pw) > 128:
            raise ValueError("Пароль должен быть длиной от 4 до 128 символов")
        with self._lock:
            row = self._conn.execute(
                "SELECT id, password_salt, password_hash FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Пользователь {username!r} не найден")
            if not verify_password_hash(str(old_password), str(row["password_salt"]), str(row["password_hash"])):
                return False
            salt, digest = hash_password(new_pw)
            self._conn.execute(
                "UPDATE users SET password_salt = ?, password_hash = ?, updated_at = ? WHERE id = ?",
                (salt, digest, _utc_iso(), int(row["id"])),
            )
            self._conn.commit()
            return True

    def create_session(
        self,
        username: str,
        security_level: int = 1,
        remote_ip: str = "",
        user_agent: str = "",
        ttl_sec: int = SESSION_TTL_SEC,
    ) -> str:
        """Создаёт новую веб-сессию в SQLite и возвращает открытый токен для cookie."""
        token = secrets.token_urlsafe(32)
        token_hash = hash_session_token(token)
        now = time.time()
        expires = now + max(300, int(ttl_sec))
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            self._conn.execute(
                """
                INSERT INTO sessions (token_hash, username, security_level, created_at, expires_at, remote_ip, user_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    username,
                    int(security_level),
                    now,
                    expires,
                    str(remote_ip)[:64],
                    str(user_agent)[:200],
                ),
            )
            self._conn.commit()
        return token

    def get_session(self, token: str | None) -> dict[str, Any] | None:
        """Проверяет cookie-токен по SQLite и возвращает данные сессии или None."""
        if not token:
            return None
        token_hash = hash_session_token(str(token))
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.username, s.security_level, s.created_at, s.expires_at,
                       COALESCE(u.security_label, 'Тестовый доступ') AS security_label
                FROM sessions AS s
                LEFT JOIN users AS u ON u.username = s.username
                WHERE s.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) < now:
                self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                self._conn.commit()
                return None
            return {
                "username": str(row["username"]),
                "security_level": int(row["security_level"]),
                "security_label": str(row["security_label"]),
                "created_at": float(row["created_at"]),
                "expires_at": float(row["expires_at"]),
            }

    def delete_session(self, token: str | None) -> None:
        """Удаляет сессию из SQLite при выходе пользователя."""
        if not token:
            return
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_session_token(str(token)),))
            self._conn.commit()

    def get_settings_schema(self) -> dict[str, Any]:
        """Возвращает единую схему параметров пульта."""
        return load_settings_schema()

    def get_settings(self) -> dict[str, Any]:
        """Возвращает словарь актуальных настроек из SQLite."""
        result = load_default_vd_settings()
        with self._lock:
            rows = self._conn.execute("SELECT key, value_json FROM settings").fetchall()
            for row in rows:
                try:
                    result[str(row["key"])] = json.loads(str(row["value_json"]))
                except ValueError:
                    continue
        if result.get("active_theme") == "light":
            result["active_theme"] = "light_field"
        return result

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Валидирует по `settings_schema.json` и сохраняет обновление настроек в SQLite."""
        current = self.get_settings()
        schema = load_settings_schema()
        field_map = {str(f["key"]): f for f in schema.get("fields", []) if "key" in f}
        validated: dict[str, Any] = {}

        for key, raw_val in patch.items():
            if key not in field_map:
                # Игнорируем незнакомые служебные ключи (кроме явной проверки старой темы).
                continue
            validated[key] = _validate_field_value(field_map[key], raw_val)

        # Согласованность порогов напряжения батареи.
        next_warn = float(validated.get("batt_warn_v", current.get("batt_warn_v", 22.2)))
        next_danger = float(validated.get("batt_danger_v", current.get("batt_danger_v", 21.0)))
        if next_danger >= next_warn:
            raise ValueError("Красный порог батареи должен быть строго ниже жёлтого")

        now_iso = _utc_iso()
        with self._lock:
            for key, val in validated.items():
                self._conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(val, ensure_ascii=False), now_iso),
                )
            self._conn.commit()
        current.update(validated)
        return current

    def reset_settings(self, keys: list[str] | None = None) -> dict[str, Any]:
        """Сбрасывает выбранные или все настройки SQLite к значениям по умолчанию."""
        with self._lock:
            if keys:
                clean_keys = [str(k) for k in keys if str(k)]
                placeholders = ",".join("?" for _ in clean_keys)
                if placeholders:
                    self._conn.execute(f"DELETE FROM settings WHERE key IN ({placeholders})", clean_keys)
            else:
                self._conn.execute("DELETE FROM settings")
            self._conn.commit()
        return self.get_settings()

    def add_event(self, level: str, source: str, message: str) -> dict[str, Any]:
        """Добавляет запись в журнал событий SQLite и возвращает её словарь."""
        lvl = str(level).upper()
        if lvl not in ("INFO", "OK", "WARN", "ERR"):
            lvl = "INFO"
        src = str(source)[:32]
        msg = str(message)[:500]
        ts_iso = _utc_iso()
        hms = _local_hms()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events (ts_iso, hms, level, source, message) VALUES (?, ?, ?, ?, ?)",
                (ts_iso, hms, lvl, src, msg),
            )
            row_id = int(cur.lastrowid)
            if row_id % 100 == 0:
                self._conn.execute(
                    "DELETE FROM events WHERE id <= (SELECT COALESCE(MAX(id), 0) - ? FROM events)",
                    (MAX_EVENTS_ROWS,),
                )
            self._conn.commit()
        return {"id": row_id, "ts_iso": ts_iso, "hms": hms, "level": lvl, "source": src, "message": msg}

    def list_events(self, limit: int = 150) -> list[dict[str, Any]]:
        """Возвращает последние записи журнала в хронологическом порядке."""
        lim = max(1, min(1000, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts_iso, hms, level, source, message FROM events ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear_events(self) -> None:
        """Очищает историю журнала в SQLite."""
        with self._lock:
            self._conn.execute("DELETE FROM events")
            self._conn.commit()

    def add_screenshot(self, filename: str, mode_name: str, armed: bool, batt_v: float, note: str = "") -> dict[str, Any]:
        """Сохраняет метаданные скриншота видеопотока в SQLite."""
        clean_name = Path(str(filename)).name
        if not clean_name or clean_name != str(filename) or clean_name in (".", ".."):
            raise ValueError(f"Некорректное имя файла скриншота: {filename!r}")
        ts_iso = _utc_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO screenshots (ts_iso, filename, mode_name, armed, batt_v, note)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts_iso, clean_name, str(mode_name), 1 if armed else 0, float(batt_v), str(note)[:200]),
            )
            shot_id = int(cur.lastrowid)
            self._conn.commit()
        return {
            "id": shot_id,
            "ts_iso": ts_iso,
            "filename": clean_name,
            "mode_name": mode_name,
            "armed": bool(armed),
            "batt_v": float(batt_v),
            "note": note,
        }

    def list_screenshots(self, limit: int = 30) -> list[dict[str, Any]]:
        """Возвращает список последних сохранённых скриншотов."""
        lim = max(1, min(200, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts_iso, filename, mode_name, armed, batt_v, note FROM screenshots ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["armed"] = bool(item["armed"])
            out.append(item)
        return out

    def get_screenshot(self, shot_id: int) -> dict[str, Any] | None:
        """Возвращает запись о скриншоте по ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, ts_iso, filename, mode_name, armed, batt_v, note FROM screenshots WHERE id = ?",
                (int(shot_id),),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["armed"] = bool(item["armed"])
        return item
