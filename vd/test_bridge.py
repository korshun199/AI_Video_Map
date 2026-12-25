"""Юнит-тесты UDP-моста `vd/drone_bridge.py` с локальным симулятором борта."""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from remote import protocol as proto
from vd.db import VdDatabase
from vd.drone_bridge import DroneBridge


class FakeDroneServer:
    """Лёгкий UDP-симулятор бортового агента `drone_agent.py` для тестов моста."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = int(self.sock.getsockname()[1])

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.fc_ok = True
        self.armed = False
        self.mode_id = proto.MODE_STABILIZE
        self.video_running = False
        self.video_profile = "off"
        self.esp_mode = "off"
        self.ctrl_packets: list[proto.ControlPacket] = []
        self.svc_requests: list[proto.ServiceReqPacket] = []
        self._tlm_seq = 0
        self._svc_resp_seq = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Останавливает симулятор и закрывает UDP-сокет."""
        self._stop.set()
        self._thread.join(timeout=1.5)
        self.sock.close()

    def restart_tlm_seq(self) -> None:
        """Сбрасывает счётчик телеметрии в 0 (имитация перезапуска борта)."""
        with self._lock:
            self._tlm_seq = 0

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            try:
                pkt = proto.decode_packet(data)
            except proto.ProtocolError:
                continue

            if isinstance(pkt, proto.ControlPacket):
                with self._lock:
                    self.ctrl_packets.append(pkt)
                    self.mode_id = pkt.mode_id
                    if pkt.flags & proto.CTRL_FLAG_ARM_REQ and pkt.throttle <= 0.05:
                        self.armed = True
                    if pkt.flags & (proto.CTRL_FLAG_DISARM_REQ | proto.CTRL_FLAG_ESTOP):
                        self.armed = False
                    self._tlm_seq += 1
                    tlm_flags = 0
                    if self.armed:
                        tlm_flags |= proto.TLM_FLAG_ARMED
                    if self.fc_ok:
                        tlm_flags |= proto.TLM_FLAG_FC_OK
                    if self.video_running:
                        tlm_flags |= proto.TLM_FLAG_VIDEO_OK
                    tlm = proto.TelemetryPacket(
                        seq=self._tlm_seq,
                        echo_seq=pkt.seq,
                        echo_ts_ms=pkt.ts_mono_ms,
                        uptime_ms=1000,
                        batt_mv=23450,
                        batt_ca=120,
                        roll_cd=150,
                        pitch_cd=-220,
                        yaw_cd=18000,
                        alt_cm=340,
                        mode_id=self.mode_id,
                        flags=tlm_flags,
                        opi_temp_c10=365,
                        rx_age_ms=15,
                        rx_loss_pct=0,
                    )
                self.sock.sendto(tlm.to_bytes(), addr)

            elif isinstance(pkt, proto.PingPacket) and not pkt.is_pong:
                pong = proto.PingPacket(seq=pkt.seq, ts_mono_ms=pkt.ts_mono_ms, is_pong=True)
                self.sock.sendto(pong.to_bytes(), addr)

            elif isinstance(pkt, proto.ServiceReqPacket):
                with self._lock:
                    self.svc_requests.append(pkt)
                    self._svc_resp_seq += 1
                    rseq = self._svc_resp_seq
                    if pkt.cmd == proto.SVC_CMD_DIAG_SENSORS:
                        resp = proto.ServiceRespPacket(
                            seq=rseq,
                            req_seq=pkt.seq,
                            cmd=pkt.cmd,
                            status=proto.SVC_STATUS_OK,
                            data={
                                "fc_ok": self.fc_ok,
                                "armed": self.armed,
                                "sens": {
                                    "gyro": "ok",
                                    "acc": "ok",
                                    "mag": "ok",
                                    "baro": "ok",
                                    "ahrs": "ok",
                                    "prearm": "warn",
                                    "frame": "ok",
                                    "rc": "ok",
                                    "cam": "ok",
                                },
                                "msg": "Датчики готовы",
                            },
                        )
                    elif pkt.cmd == proto.SVC_CMD_MOTOR_TEST:
                        resp = proto.ServiceRespPacket(
                            seq=rseq,
                            req_seq=pkt.seq,
                            cmd=pkt.cmd,
                            status=proto.SVC_STATUS_OK,
                            data={"msg": f"Мотор M{pkt.arg1} запущен ({pkt.arg2}%)"},
                        )
                    elif pkt.cmd == proto.SVC_CMD_MOTOR_STOP:
                        resp = proto.ServiceRespPacket(
                            seq=rseq,
                            req_seq=pkt.seq,
                            cmd=pkt.cmd,
                            status=proto.SVC_STATUS_OK,
                            data={"msg": "Моторы остановлены"},
                        )
                    elif pkt.cmd == proto.SVC_CMD_VIDEO_CTRL:
                        if pkt.arg1 != proto.SVC_VIDEO_STATUS:
                            name = proto.SVC_VIDEO_CODE_TO_NAME[pkt.arg1]
                            self.video_profile = name
                            self.video_running = name != "off"
                        resp = proto.ServiceRespPacket(
                            seq=rseq,
                            req_seq=pkt.seq,
                            cmd=pkt.cmd,
                            status=proto.SVC_STATUS_OK,
                            data={
                                "profile": self.video_profile,
                                "running": self.video_running,
                                "msg": f"Видео: {self.video_profile}",
                            },
                        )
                    else:
                        name = proto.SVC_LED_CODE_TO_NAME[pkt.arg1]
                        self.esp_mode = name
                        resp = proto.ServiceRespPacket(
                            seq=rseq,
                            req_seq=pkt.seq,
                            cmd=pkt.cmd,
                            status=proto.SVC_STATUS_OK,
                            data={"mode": name, "msg": f"ESP32: {name}"},
                        )
                self.sock.sendto(resp.to_bytes(), addr)


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    """Ожидает выполнения условия с короткими паузами."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class DroneBridgeTests(unittest.TestCase):
    """Проверка UDP-моста: старт, подключение, ARM/ESTOP, автосброс осей и окно ТЕСТ."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = VdDatabase(Path(self._tmp.name) / "vd.sqlite")
        self.db.update_settings({"target_host": "127.0.0.1", "rate_hz": 25.0, "auto_start_profile": "ppp"})
        self.fake = FakeDroneServer()
        self.bridge = DroneBridge(self.db, client_idle_timeout_s=0.35)

    def tearDown(self) -> None:
        self.bridge.close()
        self.fake.close()
        self.db.close()
        self._tmp.cleanup()

    def test_no_autoconnect_on_init_and_manual_connect_with_video_autostart(self) -> None:
        """Мост не шлёт пакеты при старте; после connect ловит телеметрию и автозапускает видео."""
        time.sleep(0.1)
        self.assertFalse(self.bridge.get_snapshot()["connected"])
        self.assertEqual(len(self.fake.ctrl_packets), 0)

        self.bridge.connect({"target_port": self.fake.port})
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["online"]))
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["video_running"]))

        snap = self.bridge.get_snapshot()
        self.assertEqual(snap["video_profile"], "ppp")
        self.assertIsNotNone(snap["rtt_ms"])
        self.assertEqual(snap["telemetry"]["batt_v"], 23.45)
        self.assertEqual(snap["telemetry"]["opi_temp_c"], 36.5)

        self.bridge.disconnect()
        self.assertFalse(self.bridge.get_snapshot()["connected"])

    def test_arm_safety_disarm_estop_and_client_idle_centering(self) -> None:
        """Проверяет блокировку ARM при газе >5%, двухшаговый ARM, E-STOP и автоцентрирование стиков."""
        self.bridge.connect({"target_port": self.fake.port, "auto_start_profile": "off"})
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["online"]))

        # Стики и таймаут клиента (rollback R/P/Y в 0, если веб-клиент пропал).
        self.bridge.set_axes(0.4, -0.3, 0.2, 0.25)
        self.assertEqual(self.bridge.get_snapshot()["axes"]["roll"], 0.4)
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["axes"]["roll"] == 0.0, timeout=1.5))
        # Газ не должен допускать ARM.
        self.bridge.arm_step()
        self.assertFalse(self.bridge.get_snapshot()["arm_confirm_pending"])
        self.assertFalse(self.bridge.get_snapshot()["armed"])

        # Сбрасываем газ в ноль и выполняем двухшаговый ARM.
        self.bridge.reset_trim()
        s1 = self.bridge.arm_step()
        self.assertTrue(s1["arm_confirm_pending"])
        self.bridge.arm_step()
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["armed"]))

        # Проверяем смену режима и E-STOP.
        self.bridge.set_mode("GUIDED_NOGPS")
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["telemetry"]["mode_name"] == "GUIDED_NOGPS"))
        self.bridge.estop()
        self.assertTrue(_wait_until(lambda: not self.bridge.get_snapshot()["armed"]))
        self.assertEqual(self.bridge.get_snapshot()["axes"]["throttle"], 0.0)

    def test_service_commands_motor_safety_and_tlm_resync(self) -> None:
        """Проверяет диагностику датчиков, предохранители моторов, ESP32 и ресинк телеметрии."""
        self.bridge.connect({"target_port": self.fake.port, "auto_start_profile": "off"})
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["online"]))

        # Диагностика датчиков и светофор ESP32.
        self.bridge.request_diag_sensors()
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["last_diag"] is not None))
        self.assertEqual(self.bridge.get_snapshot()["last_diag"]["data"]["sens"]["gyro"], "ok")

        self.bridge.request_esp_led("green")
        self.assertTrue(_wait_until(lambda: self.fake.esp_mode == "green"))

        # Защита моторного теста: без галочки пропеллеров и при ARMED и при >15% запрещено.
        with self.assertRaises(ValueError):
            self.bridge.request_motor_test(1, 10, 1.0, props_removed=False)
        with self.assertRaises(proto.ProtocolError):
            self.bridge.request_motor_test(1, 20, 1.0, props_removed=True)

        # Допустимый моторный тест при DISARM + снятых винтах проходит.
        self.bridge.request_motor_test(2, 12, 1.0, props_removed=True)
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["last_motor"] is not None))
        self.assertIn("M2", self.bridge.get_snapshot()["last_motor"]["data"]["msg"])

        # Рестарт счётчика телеметрии на борту должен подхватиться без зависания.
        self.fake.restart_tlm_seq()
        prev_rx = self.bridge.get_snapshot()["rx_tlm"]
        self.assertTrue(_wait_until(lambda: self.bridge.get_snapshot()["rx_tlm"] > prev_rx + 1))


if __name__ == "__main__":
    unittest.main()
