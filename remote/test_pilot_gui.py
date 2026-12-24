"""Smoke-тесты графического пульта `remote/pilot_gui.py` (offscreen)."""

from __future__ import annotations

import copy
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from remote.pilot_gui import PilotMainWindow, build_stylesheet
from remote.protocol import MODE_GUIDED_NOGPS, MODE_STABILIZE
from remote.ui_config import load_ui_config


class TestPilotGuiSmoke(unittest.TestCase):
    """Проверяет создание, рендер, логику кнопок и безопасное закрытие окна."""

    @classmethod
    def setUpClass(cls) -> None:
        """Создаёт общий QApplication в режиме offscreen."""
        cls._app = QApplication.instance() or QApplication([])

    def _make_window(self) -> PilotMainWindow:
        """Создаёт окно пульта с настройками по умолчанию без автоподключения."""
        cfg = load_ui_config()
        win = PilotMainWindow(
            config=cfg,
            config_path=None,
            source="keyboard",
            target_host="127.0.0.1",
            target_port=14699,
            local_port=0,
            auto_connect=False,
        )
        return win

    def test_window_creates_without_autoconnect_and_renders(self) -> None:
        """Окно стартует отключённым, строит все кнопки и успешно рендерится."""
        win = self._make_window()
        try:
            self.assertIsNone(win._session)
            self.assertEqual(len(win._button_widgets), 16)
            self.assertIn("rtt", win._status_labels)
            self.assertIn("fc", win._status_labels)
            win.show()
            self._app.processEvents()
            pix = win.grab()
            self.assertFalse(pix.isNull())
            self.assertGreater(pix.width(), 400)
            self.assertGreater(pix.height(), 300)
        finally:
            win.close()

    def test_modes_hud_and_two_step_arm(self) -> None:
        """Проверяет переключение режимов, HUD, двухшаговый ARM и E-STOP."""
        win = self._make_window()
        try:
            self.assertEqual(win._active_mode_id, MODE_STABILIZE)
            win._dispatch_button("mode_guided_nogps")
            self.assertEqual(win._active_mode_id, MODE_GUIDED_NOGPS)

            hud_before = win._video_widget.hud_enabled()
            win._dispatch_button("toggle_hud")
            self.assertNotEqual(win._video_widget.hud_enabled(), hud_before)

            # Первый шаг ARM не отправляет arm_request, а взводит окно подтверждения.
            win._dispatch_button("arm_toggle")
            self.assertGreater(win._arm_confirm_until, 0.0)
            st1 = win._kb_adapter.read(0.04)
            self.assertFalse(st1.arm_request)

            # Второй шаг ARM подтверждает запрос через пару F -> G.
            win._dispatch_button("arm_toggle")
            self.assertEqual(win._arm_confirm_until, 0.0)
            st2 = win._kb_adapter.read(0.04)
            self.assertTrue(st2.arm_request)

            # E-STOP немедленно включает estop и disarm_request.
            win._on_estop()
            st3 = win._kb_adapter.read(0.04)
            self.assertTrue(st3.estop)
            self.assertTrue(st3.disarm_request)
        finally:
            win.close()

    def test_light_theme_and_manual_udp_connect(self) -> None:
        """Проверяет генерацию QSS для светлой темы и цикл connect/disconnect."""
        cfg = copy.deepcopy(load_ui_config())
        cfg["active_theme"] = "light_field"
        qss = build_stylesheet(cfg)
        self.assertIn("QMainWindow", qss)

        win = self._make_window()
        try:
            win.toggle_connection()
            self.assertIsNotNone(win._session)
            self.assertGreater(win._session.local_port, 0)
            win._on_tick()
            win.toggle_connection()
            self.assertIsNone(win._session)
        finally:
            win.close()

    def test_video_loopback_renders_live_frame(self) -> None:
        """Проверяет приём реального H.264/MPEG-TS потока и отрисовку кадра в окне."""
        import subprocess
        import sys
        import time

        cfg = copy.deepcopy(load_ui_config())
        cfg["network"]["video_port"] = 14695
        win = PilotMainWindow(
            config=cfg,
            config_path=None,
            source="keyboard",
            target_host="127.0.0.1",
            target_port=14699,
            local_port=0,
            auto_connect=False,
        )
        tx = None
        try:
            win.toggle_connection()
            tx = subprocess.Popen(
                [
                    sys.executable, "-m", "remote.video_tx",
                    "--test-pattern", "--profile", "lte",
                    "--host", "127.0.0.1", "--port", "14695", "--duration", "4.0",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                win._on_tick()
                self._app.processEvents()
                if win._video_widget.current_frame() is not None:
                    break
                time.sleep(0.05)

            frame = win._video_widget.current_frame()
            self.assertIsNotNone(frame, "Не получен ни один кадр видеопотока за 5 с")
            self.assertEqual(frame.width(), 320)
            self.assertEqual(frame.height(), 240)
            pix = win.grab()
            self.assertFalse(pix.isNull())
        finally:
            if tx is not None and tx.poll() is None:
                tx.terminate()
                tx.wait(timeout=2.0)
            win.close()


if __name__ == "__main__":
    unittest.main()
