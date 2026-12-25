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
            expected_btns = sum(1 for b in win._config["controls"]["buttons"] if b.get("visible", True))
            self.assertEqual(len(win._button_widgets), expected_btns)
            self.assertIn("bench_test", win._button_widgets)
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

    def test_gyro_placeholder_and_test_bench_dialog(self) -> None:
        """Проверяет статичный авиагоризонт без видео и предохранители окна ТЕСТ."""
        from remote.protocol import SVC_CMD_DIAG_SENSORS, SVC_STATUS_OK, ServiceRespPacket

        win = self._make_window()
        try:
            win.show()
            self._app.processEvents()
            # Отрисовка авиагоризонта без видеопотока (верх неба синий, низ земли коричневый).
            gyro_img = win._video_widget.grab().toImage()
            self.assertFalse(gyro_img.isNull())
            sky = gyro_img.pixelColor(gyro_img.width() // 2, int(gyro_img.height() * 0.30))
            gnd = gyro_img.pixelColor(gyro_img.width() // 2, int(gyro_img.height() * 0.68))
            self.assertGreater(sky.blue(), sky.red())
            self.assertGreater(gnd.red(), gnd.blue())

            # Кнопка ТЕСТ открывает отдельное окно с защитой моторов.
            win._dispatch_button("bench_test")
            self._app.processEvents()
            dlg = win._test_dialog
            self.assertIsNotNone(dlg)
            self.assertTrue(dlg.isVisible())
            for m in (1, 2, 3, 4):
                self.assertFalse(dlg._motor_btns[m].isEnabled())

            # При открытой сессии, но без ответа drone_agent — жёлтый статус ожидания и моторы заблокированы.
            dlg.update_live_state(online=False, fc_ok=False, armed=False, session_open=True)
            self.assertIn("Ожидание ответа drone_agent", dlg._hdr_banner.text())
            for m in (1, 2, 3, 4):
                self.assertFalse(dlg._motor_btns[m].isEnabled())

            # Без галочки снятия пропеллеров кнопки заблокированы даже при связи и DISARM.
            dlg.update_live_state(online=True, fc_ok=True, armed=False)
            for m in (1, 2, 3, 4):
                self.assertFalse(dlg._motor_btns[m].isEnabled())

            # После подтверждения снятия винтов при DISARM кнопки активны.
            dlg._chk_no_props.setChecked(True)
            for m in (1, 2, 3, 4):
                self.assertTrue(dlg._motor_btns[m].isEnabled())

            # При ARMED кнопки мгновенно блокируются.
            dlg.update_live_state(online=True, fc_ok=True, armed=True)
            for m in (1, 2, 3, 4):
                self.assertFalse(dlg._motor_btns[m].isEnabled())

            dlg.update_live_state(online=True, fc_ok=True, armed=False)
            dlg.apply_service_response(
                ServiceRespPacket(
                    seq=1,
                    req_seq=1,
                    cmd=SVC_CMD_DIAG_SENSORS,
                    status=SVC_STATUS_OK,
                    data={
                        "fc": {"ok": True, "arm": False, "mode": "STABILIZE", "v": 22.58, "a": 0.1},
                        "opi": {"t": 34.2, "cam": True},
                        "sens": {"gyro": "ok", "acc": "ok", "mag": "ok", "baro": "ok", "ahrs": "ok", "prearm": "ok"},
                        "rc": {"n": 16, "rssi": 255, "ch": [1500, 1500, 999, 1500]},
                        "frame": {"cls": 1, "type": 12, "pwm": 5, "srv": [33, 34, 35, 36]},
                        "note": "",
                    },
                )
            )
            self.assertEqual(dlg._sensor_cards["gyro"].text(), "ОК")
            self.assertEqual(dlg._sensor_cards["cam"].text(), "найдена")
            self.assertFalse(dlg.grab().isNull())
        finally:
            win.close()

    def test_video_ctrl_esp_led_and_fc_offline_status(self) -> None:
        """Проверяет кнопки видео, автозапуск видео при подключении, светофор ESP32 и статус FC=НЕТ."""
        import socket
        import tempfile
        from pathlib import Path
        from remote.pilot_gui import TerminalWidget
        from remote.protocol import (
            SVC_CMD_ESP_LED,
            SVC_CMD_VIDEO_CTRL,
            SVC_LED_GREEN,
            SVC_STATUS_OK,
            SVC_VIDEO_PPP,
            ServiceReqPacket,
            ServiceRespPacket,
            TelemetryPacket,
            decode_packet,
        )

        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(0.2)
        srv_port = srv.getsockname()[1]

        cfg = copy.deepcopy(load_ui_config())
        cfg["video"]["auto_start_profile"] = "ppp"
        win = PilotMainWindow(
            config=cfg,
            config_path=None,
            source="keyboard",
            target_host="127.0.0.1",
            target_port=srv_port,
            local_port=0,
            auto_connect=False,
        )
        try:
            # Проверка записи TerminalWidget в файл лога.
            with tempfile.TemporaryDirectory() as tmpdir:
                log_p = Path(tmpdir) / "pilot_gui.log"
                tw = TerminalWidget(cfg, echo_stdout=False, mirror_log_path=log_p)
                tw.log("OK", "Тестовая запись для файла")
                self.assertIn("Тестовая запись для файла", log_p.read_text(encoding="utf-8"))

            # До подключения кнопки видео/светофора не падают и предупреждают в журнал.
            win._dispatch_button("video_ctrl")
            win._dispatch_button("esp_led")
            self.assertIn("video_ctrl", win._button_widgets)
            self.assertEqual(win._button_widgets["video_ctrl"].text(), "Видео: ВЫКЛ")

            win.toggle_connection()
            win._on_tick()
            # Принимаем ControlPacket и отправляем телеметрию: БК в сети, но FC=НЕТ.
            client_addr = None
            for _ in range(3):
                try:
                    _d, addr = srv.recvfrom(2048)
                    client_addr = addr
                except socket.timeout:
                    break
            self.assertIsNotNone(client_addr)
            tlm = TelemetryPacket(
                seq=1, echo_seq=1, echo_ts_ms=1, uptime_ms=100,
                batt_mv=0, batt_ca=0, roll_cd=0, pitch_cd=0, yaw_cd=0, alt_cm=0,
                mode_id=0, flags=0, opi_temp_c10=330, rx_age_ms=5, rx_loss_pct=0,
            )
            srv.sendto(tlm.to_bytes(), client_addr)
            win._on_tick()
            self.assertTrue(win._is_online())
            self.assertIn("НЕТ", win._status_labels["fc"].text())
            self.assertTrue(win._video_auto_start_pending)

            # Ответ БК «off» на автоопрос статуса запускает автозапрос PPP.
            win._handle_service_response(
                ServiceRespPacket(
                    seq=1, req_seq=1, cmd=SVC_CMD_VIDEO_CTRL, status=SVC_STATUS_OK,
                    data={"profile": "off", "running": False, "msg": "Видео: off (остановлено)"},
                )
            )
            self.assertFalse(win._video_auto_start_pending)

            # Нажимаем Светофор (off -> green).
            win._dispatch_button("esp_led")

            seen_cmds: list[tuple[int, int]] = []
            for _ in range(10):
                try:
                    raw, _ = srv.recvfrom(2048)
                except socket.timeout:
                    break
                pkt = decode_packet(raw)
                if isinstance(pkt, ServiceReqPacket):
                    seen_cmds.append((pkt.cmd, pkt.arg1))
            self.assertIn((SVC_CMD_VIDEO_CTRL, SVC_VIDEO_PPP), seen_cmds)
            self.assertIn((SVC_CMD_ESP_LED, SVC_LED_GREEN), seen_cmds)

            # Применяем ответы от борта и проверяем обновление подписей.
            win._handle_service_response(
                ServiceRespPacket(
                    seq=2, req_seq=2, cmd=SVC_CMD_VIDEO_CTRL, status=SVC_STATUS_OK,
                    data={"profile": "ppp", "running": True, "msg": "Запущено видео ppp"},
                )
            )
            win._handle_service_response(
                ServiceRespPacket(
                    seq=3, req_seq=3, cmd=SVC_CMD_ESP_LED, status=SVC_STATUS_OK,
                    data={"mode": "green", "msg": "ESP32 подтвердила: msg green 3 2"},
                )
            )
            self.assertEqual(win._button_widgets["video_ctrl"].text(), "Видео: PPP (ВКЛ)")
            self.assertEqual(win._button_widgets["esp_led"].text(), "Светофор: GREEN")

            # При отключении подписи сбрасываются.
            win.toggle_connection()
            self.assertEqual(win._button_widgets["video_ctrl"].text(), "Видео: ВЫКЛ")
            self.assertEqual(win._button_widgets["esp_led"].text(), "Светофор ESP")
        finally:
            win.close()
            srv.close()


if __name__ == "__main__":
    unittest.main()
