"""Юнит-тесты слоя SQLite (`vd/db.py`) для веб-пульта «Маша Т16 Web»."""

from __future__ import annotations

import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from vd.db import (
    DEFAULT_TEST_PASSWORD,
    DEFAULT_TEST_USERNAME,
    VdDatabase,
    hash_session_token,
)


class VdDatabaseTests(unittest.TestCase):
    """Набор проверок аутентификации, сессий, настроек, журнала и скриншотов в SQLite."""

    def setUp(self) -> None:
        """Создаёт временный каталог и изолированную базу SQLite для каждого теста."""
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.db_path = self.data_dir / "vd.sqlite"
        self.db = VdDatabase(self.db_path)

    def tearDown(self) -> None:
        """Закрывает соединение и удаляет временный каталог."""
        self.db.close()
        self._tmp.cleanup()

    def test_permissions_and_default_user_1111(self) -> None:
        """Проверяет права 0700/0600, тестовый пароль 1111 и поля уровня секретности."""
        dir_mode = stat.S_IMODE(self.data_dir.stat().st_mode)
        file_mode = stat.S_IMODE(self.db_path.stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        profile = self.db.authenticate_password(DEFAULT_TEST_PASSWORD)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["username"], DEFAULT_TEST_USERNAME)
        self.assertEqual(profile["security_level"], 1)
        self.assertIn("уровень 1", profile["security_label"])

        self.assertIsNone(self.db.authenticate_password("0000"))
        self.assertIsNone(self.db.authenticate_password(""))

        # В самой таблице users не должно быть открытого пароля.
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            row = raw_conn.execute("SELECT password_hash, password_salt FROM users").fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertNotIn(DEFAULT_TEST_PASSWORD, row[0])
            self.assertEqual(len(row[1]), 32)
        finally:
            raw_conn.close()

    def test_change_password_and_persistence(self) -> None:
        """Проверяет смену пароля, защиту от коротких паролей и сохранность при переоткрытии."""
        self.assertFalse(self.db.change_password("9999", "2222"))
        with self.assertRaises(ValueError):
            self.db.change_password(DEFAULT_TEST_PASSWORD, "123")

        self.assertTrue(self.db.change_password(DEFAULT_TEST_PASSWORD, "4321"))
        self.assertIsNone(self.db.authenticate_password(DEFAULT_TEST_PASSWORD))
        self.assertIsNotNone(self.db.authenticate_password("4321"))

        # Повторное открытие БД не должно сбрасывать изменённый пароль на 1111.
        self.db.close()
        self.db = VdDatabase(self.db_path)
        self.assertIsNone(self.db.authenticate_password(DEFAULT_TEST_PASSWORD))
        self.assertIsNotNone(self.db.authenticate_password("4321"))

    def test_sessions_token_hashing_ttl_and_logout(self) -> None:
        """Проверяет создание, валидацию, хэширование, истечение TTL и удаление сессии."""
        token = self.db.create_session(
            username=DEFAULT_TEST_USERNAME,
            security_level=1,
            remote_ip="127.0.0.1",
            user_agent="pytest-agent",
            ttl_sec=600,
        )
        self.assertGreater(len(token), 20)

        # Токен в БД должен храниться строго в SHA-256 хэше.
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            row = raw_conn.execute("SELECT token_hash FROM sessions").fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row[0], hash_session_token(token))
            self.assertNotEqual(row[0], token)
        finally:
            raw_conn.close()

        sess = self.db.get_session(token)
        self.assertIsNotNone(sess)
        assert sess is not None
        self.assertEqual(sess["username"], DEFAULT_TEST_USERNAME)
        self.assertEqual(sess["security_level"], 1)

        self.assertIsNone(self.db.get_session(None))
        self.assertIsNone(self.db.get_session("invalid_token"))

        # Истёкшая сессия должна отклоняться и удаляться из таблицы.
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_conn.execute(
                "UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                (time.time() - 5.0, hash_session_token(token)),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()
        self.assertIsNone(self.db.get_session(token))

        # Проверка явного выхода (delete_session).
        token2 = self.db.create_session(DEFAULT_TEST_USERNAME)
        self.assertIsNotNone(self.db.get_session(token2))
        self.db.delete_session(token2)
        self.assertIsNone(self.db.get_session(token2))

    def test_settings_validation_and_persistence(self) -> None:
        """Проверяет чтение дефолтов, валидацию границ и сохранение настроек в SQLite."""
        cfg = self.db.get_settings()
        self.assertEqual(cfg["target_host"], "10.77.0.2")
        self.assertEqual(cfg["target_port"], 14600)
        self.assertEqual(cfg["video_port"], 14610)
        self.assertEqual(cfg["auto_start_profile"], "ppp")

        updated = self.db.update_settings(
            {
                "active_theme": "light_field",
                "target_host": "127.0.0.1",
                "target_port": 14650,
                "video_port": 14651,
                "rate_hz": 30.0,
                "stale_ms": 1500,
                "auto_start_profile": "lte",
                "hud_enabled": False,
                "show_grid": False,
                "hud_opacity": 0.65,
                "input_source": "touch",
            }
        )
        self.assertEqual(updated["active_theme"], "light_field")
        self.assertEqual(updated["stale_ms"], 1500)
        self.assertFalse(updated["hud_enabled"])

        # Проверяем, что настройки пережили переоткрытие БД.
        self.db.close()
        self.db = VdDatabase(self.db_path)
        reloaded = self.db.get_settings()
        self.assertEqual(reloaded["active_theme"], "light_field")
        self.assertEqual(reloaded["target_host"], "127.0.0.1")
        self.assertEqual(reloaded["auto_start_profile"], "lte")
        self.assertEqual(reloaded["hud_opacity"], 0.65)
        self.assertEqual(reloaded["input_source"], "touch")

        # Некорректные значения должны отклоняться с ValueError.
        bad_patches = [
            {"active_theme": "neon"},
            {"target_host": "bad host"},
            {"target_port": 70000},
            {"video_port": 0},
            {"rate_hz": 120.0},
            {"stale_ms": 50},
            {"auto_start_profile": "4k"},
            {"hud_opacity": 0.05},
            {"input_source": "mind"},
        ]
        for patch in bad_patches:
            with self.subTest(patch=patch):
                with self.assertRaises(ValueError):
                    self.db.update_settings(patch)

    def test_events_screenshots_and_thread_safety(self) -> None:
        """Проверяет журнал событий, метаданные скриншотов и конкурентную запись из потоков."""
        e1 = self.db.add_event("unknown", "bridge", "Старт")
        e2 = self.db.add_event("ok", "fc", "Подключено")
        self.assertEqual(e1["level"], "INFO")
        self.assertEqual(e2["level"], "OK")

        events = self.db.list_events(limit=10)
        self.assertEqual([e["message"] for e in events], ["Старт", "Подключено"])

        self.db.clear_events()
        self.assertEqual(self.db.list_events(), [])

        # Защита имени файла скриншота от обхода каталога.
        with self.assertRaises(ValueError):
            self.db.add_screenshot("../evil.jpg", "STABILIZE", False, 23.5)

        shot = self.db.add_screenshot("shot_001.jpg", "GUIDED_NOGPS", True, 22.8, "тест")
        self.assertEqual(shot["filename"], "shot_001.jpg")
        self.assertTrue(shot["armed"])
        loaded = self.db.get_screenshot(shot["id"])
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["mode_name"], "GUIDED_NOGPS")
        self.assertEqual(len(self.db.list_screenshots()), 1)

        # Проверяем многопоточную запись без ошибок блокировки SQLite.
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(15):
                    self.db.add_event("info", f"t{idx}", f"msg {step}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(self.db.list_events(limit=100)), 60)


if __name__ == "__main__":
    unittest.main()
