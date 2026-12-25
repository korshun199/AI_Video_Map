#!/usr/bin/env python3
"""Юнит-тесты и локальный UDP loopback-тест модуля remote/ (Шаг 1)."""

from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

# Подключаем корень проекта для импорта пакета remote.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from remote.drone_agent import (
    DroneAgentCore,
    EspLedController,
    MavlinkAutoConnector,
    VideoTxManager,
)
from remote.ground_app import GroundSession, monotonic_ms
from remote.wg.gen_configs import WgConfigError, render_configs, validate_endpoint
from remote.wg.set_wg_keepalive import (
    DEFAULT_KEEPALIVE,
    update_wg_conf_keepalive,
    validate_keepalive,
)
from remote.wg.install_drone_agent_service import build_unit_text, write_unit_file
from remote.ground_inputs import (
    InputError,
    InputManager,
    InputProfile,
    JoystickAdapter,
    KeyboardAdapter,
    RcUsbAdapter,
    apply_axis_tuning,
    load_default_profile,
)
from remote.protocol import (
    CTRL_FLAG_ARM_REQ,
    CTRL_FLAG_DEADMAN,
    CTRL_FLAG_DISARM_REQ,
    CTRL_FLAG_ESTOP,
    MODE_ALT_HOLD,
    MODE_GUIDED_NOGPS,
    MODE_STABILIZE,
    SOURCE_GAMEPAD,
    SOURCE_KEYBOARD,
    SOURCE_RC_USB,
    SVC_CMD_DIAG_SENSORS,
    SVC_CMD_ESP_LED,
    SVC_CMD_MOTOR_TEST,
    SVC_CMD_VIDEO_CTRL,
    SVC_LED_GREEN,
    SVC_LED_MAX_HZ,
    SVC_LED_MAX_SEC,
    SVC_LED_OFF,
    SVC_LED_TEST,
    SVC_MOTOR_MAX_PCT,
    SVC_STATUS_ERR,
    SVC_STATUS_OK,
    SVC_VIDEO_LTE,
    SVC_VIDEO_OFF,
    SVC_VIDEO_PPP,
    SVC_VIDEO_STATUS,
    TLM_FLAG_ARMED,
    TLM_FLAG_FC_OK,
    TLM_FLAG_VIDEO_OK,
    ControlPacket,
    PingPacket,
    ProtocolError,
    SequenceTracker,
    ServiceReqPacket,
    ServiceRespPacket,
    TelemetryPacket,
    decode_packet,
)


class ProtocolTests(unittest.TestCase):
    """Проверки упаковки, распаковки, CRC32 и счётчика потерь."""

    def test_control_roundtrip_and_rc_mapping(self) -> None:
        pkt = ControlPacket(
            seq=42,
            ts_mono_ms=123456,
            roll=-0.5,
            pitch=0.25,
            yaw=1.0,
            throttle=0.4,
            mode_id=MODE_GUIDED_NOGPS,
            source_id=SOURCE_RC_USB,
            flags=CTRL_FLAG_DEADMAN | CTRL_FLAG_ARM_REQ,
        )
        raw = pkt.to_bytes()
        # Проверяем компактность пакета для LTE.
        self.assertLessEqual(len(raw), 32)
        parsed = decode_packet(raw)
        self.assertIsInstance(parsed, ControlPacket)
        self.assertEqual(parsed.seq, 42)
        self.assertEqual(parsed.ts_mono_ms, 123456)
        self.assertAlmostEqual(parsed.roll, -0.5, places=4)
        self.assertAlmostEqual(parsed.pitch, 0.25, places=4)
        self.assertAlmostEqual(parsed.yaw, 1.0, places=4)
        self.assertAlmostEqual(parsed.throttle, 0.4, places=4)
        self.assertEqual(parsed.mode_id, MODE_GUIDED_NOGPS)
        self.assertEqual(parsed.source_id, SOURCE_RC_USB)
        self.assertEqual(parsed.to_rc_channels(), (1250, 1625, 1400, 2000))

    def test_telemetry_roundtrip(self) -> None:
        pkt = TelemetryPacket(
            seq=7,
            echo_seq=42,
            echo_ts_ms=123456,
            uptime_ms=99999,
            batt_mv=22580,
            batt_ca=1250,
            roll_cd=-120,
            pitch_cd=340,
            yaw_cd=18050,
            alt_cm=350,
            mode_id=MODE_ALT_HOLD,
            flags=TLM_FLAG_ARMED | TLM_FLAG_FC_OK,
            opi_temp_c10=385,
            rx_age_ms=45,
            rx_loss_pct=3,
        )
        parsed = decode_packet(pkt.to_bytes())
        self.assertEqual(parsed, pkt)

    def test_ping_pong_and_corrupted_crc(self) -> None:
        ping = PingPacket(seq=5, ts_mono_ms=777, is_pong=False)
        pong = PingPacket(seq=5, ts_mono_ms=777, is_pong=True)
        self.assertEqual(decode_packet(ping.to_bytes()), ping)
        self.assertEqual(decode_packet(pong.to_bytes()), pong)

        bad = bytearray(ping.to_bytes())
        bad[-1] ^= 0xFF
        with self.assertRaises(ProtocolError):
            decode_packet(bytes(bad))

    def test_out_of_range_values_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            ControlPacket(seq=1, ts_mono_ms=1, roll=1.5, pitch=0.0, yaw=0.0, throttle=0.0).to_bytes()
        with self.assertRaises(ProtocolError):
            ControlPacket(seq=1, ts_mono_ms=1, roll=0.0, pitch=0.0, yaw=0.0, throttle=-0.1).to_bytes()
        with self.assertRaises(ProtocolError):
            ControlPacket(seq=1, ts_mono_ms=1, roll=float("nan"), pitch=0.0, yaw=0.0, throttle=0.0).to_bytes()

    def test_sequence_tracker_losses_and_wraparound(self) -> None:
        tr = SequenceTracker()
        self.assertTrue(tr.update(10))
        self.assertTrue(tr.update(11))
        self.assertTrue(tr.update(14))  # потеряны 12 и 13
        self.assertFalse(tr.update(12)) # опоздавший пакет
        self.assertEqual(tr.received, 3)
        self.assertEqual(tr.lost, 2)
        self.assertEqual(tr.dropped_old, 1)
        self.assertEqual(tr.loss_percent(), 40)

        tr_wrap = SequenceTracker()
        self.assertTrue(tr_wrap.update(0xFFFFFFFF))
        self.assertTrue(tr_wrap.update(0))
        self.assertEqual(tr_wrap.lost, 0)

    def test_sequence_tracker_resync_and_service_video_led_packets(self) -> None:
        tr = SequenceTracker()
        for seq in range(1, 200):
            accepted, reset = tr.update_resync(seq, now=float(seq))
            self.assertTrue(accepted)
            self.assertFalse(reset)

        # Одиночный старый пакет не сбрасывает сессию.
        self.assertEqual(tr.update_resync(1, now=201.0), (False, False))
        # Если переподключение запрещено — серия малых seq тоже отклоняется.
        self.assertEqual(tr.update_resync(2, now=202.0, allow_restart=False), (False, False))

        # Новая сессия (seq=1, потом seq=2) сбрасывает счётчики и принимается.
        self.assertEqual(tr.update_resync(1, now=203.0), (False, False))
        self.assertEqual(tr.update_resync(2, now=204.0), (True, True))
        self.assertEqual(tr.resets, 1)
        self.assertEqual(tr.received, 1)
        self.assertEqual(tr.lost, 0)
        self.assertEqual(tr.update_resync(3, now=205.0), (True, False))

        # Проверка новых сервисных пакетов видео и светофора.
        v_req = ServiceReqPacket(seq=5, ts_mono_ms=111, cmd=SVC_CMD_VIDEO_CTRL, arg1=SVC_VIDEO_LTE, arg2=1)
        self.assertEqual(decode_packet(v_req.to_bytes()), v_req)
        v_st = ServiceReqPacket(seq=6, ts_mono_ms=112, cmd=SVC_CMD_VIDEO_CTRL, arg1=SVC_VIDEO_STATUS)
        self.assertEqual(decode_packet(v_st.to_bytes()), v_st)
        l_req = ServiceReqPacket(seq=7, ts_mono_ms=113, cmd=SVC_CMD_ESP_LED, arg1=SVC_LED_GREEN, arg2=4, arg3=3)
        self.assertEqual(decode_packet(l_req.to_bytes()), l_req)

        with self.assertRaises(ProtocolError):
            ServiceReqPacket(seq=8, ts_mono_ms=1, cmd=SVC_CMD_VIDEO_CTRL, arg1=99).validate()
        with self.assertRaises(ProtocolError):
            ServiceReqPacket(seq=9, ts_mono_ms=1, cmd=SVC_CMD_ESP_LED, arg1=SVC_LED_GREEN, arg2=SVC_LED_MAX_SEC + 1, arg3=2).validate()
        with self.assertRaises(ProtocolError):
            ServiceReqPacket(seq=10, ts_mono_ms=1, cmd=SVC_CMD_ESP_LED, arg1=SVC_LED_GREEN, arg2=2, arg3=SVC_LED_MAX_HZ + 1).validate()


class InputTests(unittest.TestCase):
    """Проверки калибровки, трёх адаптеров ввода и безопасного переключения."""

    def test_axis_tuning_deadzone_invert_expo(self) -> None:
        self.assertEqual(apply_axis_tuning(0.05, deadzone=0.1, expo=0.3), 0.0)
        self.assertAlmostEqual(apply_axis_tuning(1.0, deadzone=0.1, expo=0.5, invert=True), -1.0, places=6)
        lin = apply_axis_tuning(0.5, deadzone=0.0, expo=0.0)
        exp = apply_axis_tuning(0.5, deadzone=0.0, expo=0.5)
        self.assertLess(exp, lin)

    def test_profile_save_and_load_roundtrip(self) -> None:
        prof = load_default_profile("gamepad")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gp.json"
            prof.to_json(path)
            loaded = InputProfile.from_json(path)
            self.assertEqual(loaded.source, "gamepad")
            self.assertEqual(loaded.axis_map, prof.axis_map)
            self.assertTrue(loaded.centered_throttle)

    def test_keyboard_step_throttle_two_step_arm_and_estop(self) -> None:
        kb = KeyboardAdapter(load_default_profile("keyboard"))
        kb.handle_key("g")
        st = kb.read(0.04)
        self.assertFalse(st.arm_request)  # без F ARM запрещён

        kb.handle_key("f")
        kb.read(0.04)
        kb.handle_key("g")
        st = kb.read(0.04)
        self.assertTrue(st.arm_request)   # газ=0, F→G разрешён

        kb.handle_key("w")
        kb.handle_key("w")
        st = kb.read(0.04)
        self.assertAlmostEqual(st.throttle, 0.10, places=5)
        kb.handle_key("f")
        kb.handle_key("g")
        st = kb.read(0.04)
        self.assertFalse(st.arm_request)  # газ 10% > 5%, ARM заблокирован

        kb.handle_key("space")
        st = kb.read(0.04)
        self.assertTrue(st.estop)
        self.assertTrue(st.disarm_request)
        self.assertEqual(st.throttle, 0.0)
        pkt = st.to_packet(1, 100)
        self.assertEqual(pkt.source_id, SOURCE_KEYBOARD)
        self.assertTrue(pkt.flags & CTRL_FLAG_ESTOP)
        self.assertTrue(pkt.flags & CTRL_FLAG_DISARM_REQ)

    def test_gamepad_centered_throttle_starts_at_zero_and_integrates(self) -> None:
        # Оси: yaw=0, thr=1 (inv), roll=2, pitch=3 (inv).
        state_holder = {"axes": [0.0, 0.0, 0.0, 0.0], "buttons": [False] * 8}
        gp = JoystickAdapter(
            load_default_profile("gamepad"),
            lambda: (state_holder["axes"], state_holder["buttons"]),
        )
        st0 = gp.read(0.1)
        self.assertEqual(st0.throttle, 0.0)  # никаких внезапных 50%!

        state_holder["axes"] = [0.0, -1.0, 0.5, -0.5]
        st1 = gp.read(0.2)
        self.assertGreater(st1.throttle, 0.0)
        self.assertGreater(st1.roll, 0.0)
        self.assertGreater(st1.pitch, 0.0)
        self.assertEqual(st1.to_packet(2, 200).source_id, SOURCE_GAMEPAD)

        # Проверяем блокировку ARM при газе > 5%.
        state_holder["buttons"][7] = True
        st2 = gp.read(0.1)
        self.assertFalse(st2.arm_request)
        self.assertIn("ARM заблокирован", st2.warning)

    def test_rc_usb_taer_and_arm_throttle_interlock(self) -> None:
        prof = InputProfile(
            name="rc_taer",
            source="rc_usb",
            axis_map={"throttle": 0, "roll": 1, "pitch": 2, "yaw": 3},
            arm_channel=4,
            mode_channel=5,
            deadzone=0.02,
        )
        holder = {"axes": [-1.0, 0.0, 0.0, 0.0, 1.0, 0.9], "buttons": [False]}
        rc = RcUsbAdapter(prof, lambda: (holder["axes"], holder["buttons"]))
        st = rc.read(0.04)
        self.assertTrue(st.arm_request)
        self.assertEqual(st.mode_id, MODE_GUIDED_NOGPS)
        self.assertEqual(st.throttle, 0.0)

        # Подняли газ выше 5% — ARM блокируется.
        holder["axes"][0] = 0.0
        st_hi = rc.read(0.04)
        self.assertFalse(st_hi.arm_request)
        self.assertEqual(st_hi.to_packet(3, 300).mode_id, MODE_GUIDED_NOGPS)

        # Проверка переключения режима по 3-позиционному тумблеру.
        holder["axes"][5] = -0.9
        self.assertEqual(rc.read(0.04).mode_id, MODE_STABILIZE)

    def test_input_manager_blocks_switch_when_armed(self) -> None:
        kb = KeyboardAdapter(load_default_profile("keyboard"))
        gp = JoystickAdapter(load_default_profile("gamepad"), lambda: ([0.0, 0.0, 0.0, 0.0], [False] * 8))
        mgr = InputManager({"keyboard": kb, "gamepad": gp}, initial_source="keyboard")

        with self.assertRaises(InputError):
            mgr.switch_source("gamepad", armed=True, allow_in_flight=False)

        mgr.switch_source("gamepad", armed=False)
        self.assertEqual(mgr.active_source, "gamepad")


class UdpLoopbackTests(unittest.TestCase):
    """Проверка реального UDP-обмена между GroundSession и локальным эмулятором борта."""

    def test_loopback_control_telemetry_and_rtt(self) -> None:
        agent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        agent.bind(("127.0.0.1", 0))
        agent.settimeout(0.5)
        agent_port = int(agent.getsockname()[1])

        kb = KeyboardAdapter(load_default_profile("keyboard"))
        mgr = InputManager({"keyboard": kb}, initial_source="keyboard")
        session = GroundSession("127.0.0.1", agent_port, 0, mgr, rate_hz=25.0)
        try:
            kb.handle_key("w")
            session.step()
            data, src = agent.recvfrom(2048)
            ctrl = decode_packet(data)
            self.assertIsInstance(ctrl, ControlPacket)
            self.assertAlmostEqual(ctrl.throttle, 0.05, places=4)

            tlm = TelemetryPacket(
                seq=1,
                echo_seq=ctrl.seq,
                echo_ts_ms=ctrl.ts_mono_ms,
                uptime_ms=1000,
                batt_mv=22580,
                batt_ca=11,
                roll_cd=0,
                pitch_cd=0,
                yaw_cd=0,
                alt_cm=0,
                mode_id=MODE_STABILIZE,
                flags=TLM_FLAG_FC_OK,
                opi_temp_c10=320,
                rx_age_ms=5,
                rx_loss_pct=0,
            )
            agent.sendto(tlm.to_bytes(), src)
            # Шлём битый пакет — должен отброситься без падения.
            agent.sendto(b"garbage_packet", src)
            session.step()

            self.assertEqual(session.metrics.rx_tlm, 1)
            self.assertEqual(session.metrics.rx_bad, 1)
            self.assertIsNotNone(session.metrics.rtt_ms)
            self.assertEqual(session.metrics.last_tlm.batt_mv, 22580)
            self.assertLess(session.metrics.rtt_ms, 500.0)
            self.assertGreaterEqual(monotonic_ms(), 0)
        finally:
            session.close()
            agent.close()


class _FakeMav:
    """Простейшая заглушка MAVLink-подключения для тестов DroneAgentCore."""

    def __init__(self) -> None:
        self.mav = self
        self.overrides: list[tuple[int, ...]] = []
        self.arm_cmds: list[float] = []
        self.mode_cmds: list[int] = []
        self.heartbeats: int = 0

    def rc_channels_override_send(self, _sys: int, _comp: int, *ch: int) -> None:
        self.overrides.append(tuple(ch))

    def command_long_send(self, _sys: int, _comp: int, _cmd: int, _conf: int, p1: float, *_rest: float) -> None:
        self.arm_cmds.append(float(p1))

    def param_request_read_send(self, *_args: object) -> None:
        pass

    def set_mode_send(self, _sys: int, _base: int, mode_id: int) -> None:
        self.mode_cmds.append(int(mode_id))

    def heartbeat_send(self, *_args: object) -> None:
        self.heartbeats += 1

    def recv_match(self, blocking: bool = False) -> None:
        del blocking
        return None


class DroneAgentTests(unittest.TestCase):
    """Проверки watchdog, защиты ARM, старых пакетов и dry-run бортового агента."""

    def test_watchdog_release_and_land_and_arm_interlock(self) -> None:
        mav = _FakeMav()
        core = DroneAgentCore(mav, watchdog_s=0.5, on_watchdog="release")
        t0 = 100.0

        # ARM с высоким газом должен блокироваться.
        high_thr = ControlPacket(
            seq=1, ts_mono_ms=10, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.3,
            flags=CTRL_FLAG_DEADMAN | CTRL_FLAG_ARM_REQ,
        )
        self.assertTrue(core.handle_control(high_thr, now=t0))
        self.assertEqual(mav.arm_cmds, [])
        self.assertEqual(core.arm_blocked_count, 1)

        # Запоздалый пакет (seq=1 повторно) отбрасывается.
        self.assertFalse(core.handle_control(high_thr, now=t0 + 0.05))

        # Нормальный ARM при газе=0 проходит.
        arm_ok = ControlPacket(
            seq=2, ts_mono_ms=20, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0,
            mode_id=MODE_ALT_HOLD, flags=CTRL_FLAG_DEADMAN | CTRL_FLAG_ARM_REQ,
        )
        self.assertTrue(core.handle_control(arm_ok, now=t0 + 0.1))
        self.assertEqual(mav.arm_cmds, [1.0])
        self.assertEqual(mav.mode_cmds, [MODE_ALT_HOLD])

        # По истечении watchdog RC override отпускается (0,0,0,0).
        core.tick(now=t0 + 0.15)
        self.assertEqual(mav.overrides[-1][:4], (1500, 1500, 1000, 1500))
        core.tick(now=t0 + 0.7)
        self.assertTrue(core.watchdog_active)
        self.assertEqual(mav.overrides[-1][:4], (0, 0, 0, 0))

        # ESTOP всегда сбрасывает газ и шлёт DISARM.
        estop = ControlPacket(
            seq=3, ts_mono_ms=30, roll=0.5, pitch=0.5, yaw=0.5, throttle=0.8,
            flags=CTRL_FLAG_ESTOP,
        )
        core.handle_control(estop, now=t0 + 1.0)
        self.assertEqual(mav.overrides[-1][:4], (1500, 1500, 1000, 1500))
        self.assertEqual(mav.arm_cmds[-1], 0.0)

    def test_watchdog_land_when_armed_and_dry_run_blocks_writes(self) -> None:
        mav = _FakeMav()
        core = DroneAgentCore(mav, watchdog_s=0.4, on_watchdog="land")
        core.fc.armed = True
        core.handle_control(ControlPacket(seq=1, ts_mono_ms=1, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.2), now=10.0)
        core.tick(now=10.6)
        self.assertEqual(mav.mode_cmds, [9])  # MODE_LAND
        self.assertEqual(mav.overrides[-1][:4], (0, 0, 0, 0))

        dry_mav = _FakeMav()
        dry = DroneAgentCore(dry_mav, dry_run=True)
        dry.handle_control(
            ControlPacket(seq=1, ts_mono_ms=1, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0, flags=CTRL_FLAG_ARM_REQ),
            now=10.0,
        )
        dry.tick(now=10.1)
        self.assertEqual(dry_mav.arm_cmds, [])
        self.assertEqual(dry_mav.overrides, [])
        self.assertEqual(dry_mav.heartbeats, 0)

    def test_hot_reconnect_and_fc_disconnect_resilience(self) -> None:
        mav = _FakeMav()
        core = DroneAgentCore(mav, watchdog_s=0.6)
        core.fc.last_hb_time = 10.0
        core.fc.batt_mv = 23500
        core._fc_was_alive = True

        # Сессия 1 (seq 1..120).
        for s in range(1, 121):
            self.assertTrue(core.handle_control(ControlPacket(seq=s, ts_mono_ms=s, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0), now=10.0 + s * 0.01))

        # Сессия 2 в DISARM сразу сбрасывается за 2 пакета.
        self.assertFalse(core.handle_control(ControlPacket(seq=1, ts_mono_ms=1, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0), now=12.0))
        self.assertTrue(core.handle_control(ControlPacket(seq=2, ts_mono_ms=2, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0, mode_id=MODE_ALT_HOLD), now=12.04))
        self.assertEqual(core.ctrl_tracker.resets, 1)
        self.assertEqual(mav.mode_cmds[-1], MODE_ALT_HOLD)

        # В ARMED до срабатывания watchdog перехват малыми seq запрещён; после watchdog — разрешён.
        core.fc.armed = True
        self.assertFalse(core.handle_control(ControlPacket(seq=1, ts_mono_ms=1, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0), now=12.1))
        self.assertFalse(core.handle_control(ControlPacket(seq=2, ts_mono_ms=2, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0), now=12.14))
        core.tick(now=13.0)
        self.assertTrue(core.watchdog_active)
        self.assertFalse(core.handle_control(ControlPacket(seq=1, ts_mono_ms=1, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0), now=13.1))
        self.assertTrue(core.handle_control(ControlPacket(seq=2, ts_mono_ms=2, roll=0.0, pitch=0.0, yaw=0.0, throttle=0.0), now=13.14))

        # Обесточивание полётника по таймауту HEARTBEAT очищает устаревшие значения.
        core.drain_mavlink(now=20.0)
        self.assertFalse(core.fc.is_alive(20.0))
        self.assertFalse(core.fc.armed)
        self.assertEqual(core.fc.batt_mv, 0)

        # Обрыв порта (OSError) не роняет агент и переподключается через MavlinkAutoConnector.
        class _BrokenMav(_FakeMav):
            def recv_match(self, blocking: bool = False) -> None:
                del blocking
                raise OSError("USB отсоединён")

        broken_core = DroneAgentCore(_BrokenMav(), watchdog_s=0.6)
        broken_core.drain_mavlink(now=1.0)
        self.assertIsNone(broken_core.mav)
        self.assertEqual(broken_core.mav_io_errors, 1)

        attempts = {"n": 0}

        def _fake_connect(_uri: str, _baud: int, _sysid: int) -> _FakeMav:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError("Порт ещё не появился")
            return _FakeMav()

        conn = MavlinkAutoConnector("/dev/ttyACM0", retry_interval_s=2.0, connect_fn=_fake_connect)
        self.assertFalse(conn.maybe_connect(broken_core, now=1.0))
        self.assertIsNone(broken_core.mav)
        self.assertFalse(conn.maybe_connect(broken_core, now=2.0))
        self.assertTrue(conn.maybe_connect(broken_core, now=3.1))
        self.assertIsNotNone(broken_core.mav)


class WireGuardTemplateTests(unittest.TestCase):
    """Проверки валидации endpoint и рендера шаблонов WireGuard без реальных ключей."""

    def test_validate_endpoint_and_render_permissions(self) -> None:
        self.assertEqual(validate_endpoint("203.0.113.10:51820"), "203.0.113.10:51820")
        with self.assertRaises(WgConfigError):
            validate_endpoint("203.0.113.10:99999")
        with self.assertRaises(WgConfigError):
            validate_endpoint("bad_endpoint_no_port")

        counter = {"n": 0}

        def _fake_keygen() -> tuple[str, str]:
            counter["n"] += 1
            return f"TEST_PRIV_{counter['n']}", f"TEST_PUB_{counter['n']}"

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "wg_secrets"
            files = render_configs(
                "203.0.113.10:51820",
                mtu=1280,
                out_dir=out,
                keygen_fn=_fake_keygen,
            )
            self.assertEqual(set(files.keys()), {"vps", "opi5", "pc"})
            self.assertEqual(files["vps"].stat().st_mode & 0o777, 0o600)
            self.assertEqual(out.stat().st_mode & 0o777, 0o700)
            self.assertEqual(DEFAULT_KEEPALIVE, 10)
            opi_txt = files["opi5"].read_text(encoding="utf-8")
            pc_txt = files["pc"].read_text(encoding="utf-8")
            self.assertIn("AllowedIPs = 10.77.0.0/24", opi_txt)
            self.assertIn("PersistentKeepalive = 10", opi_txt)
            self.assertIn("AllowedIPs = 10.77.0.0/24", pc_txt)
            self.assertIn("PersistentKeepalive = 10", pc_txt)
            self.assertIn("ListenPort = 51820", files["vps"].read_text(encoding="utf-8"))
        # Повторный запуск без force должен отказаться перезаписывать ключи.
            with self.assertRaises(WgConfigError):
                render_configs("203.0.113.10:51820", out_dir=out, keygen_fn=_fake_keygen, force=False)

    def test_update_wg_conf_keepalive(self) -> None:
        src = (
            "[Interface]\n"
            "Address = 10.77.0.2/24\n"
            "PrivateKey = FAKE_KEY\n"
            "\n"
            "[Peer]\n"
            "PublicKey = FAKE_VPS\n"
            "AllowedIPs = 10.77.0.0/24\n"
            "PersistentKeepalive = 20\n"
        )
        updated, prev = update_wg_conf_keepalive(src, 10)
        self.assertEqual(prev, ["20"])
        self.assertIn("PersistentKeepalive = 10", updated)
        self.assertIn("PrivateKey = FAKE_KEY", updated)
        self.assertEqual(validate_keepalive(10), 10)
        with self.assertRaises(ValueError):
            validate_keepalive(5)


class ServiceProtocolAndBenchTests(unittest.TestCase):
    """Проверки сервисных пакетов диагностики/моторов и жёстких лимитов."""

    def test_service_packets_roundtrip_and_motor_limits(self) -> None:
        req = ServiceReqPacket(seq=7, ts_mono_ms=1234, cmd=SVC_CMD_MOTOR_TEST, arg1=2, arg2=5, arg3=20)
        dec = decode_packet(req.to_bytes())
        self.assertEqual(dec, req)

        with self.assertRaises(ProtocolError):
            ServiceReqPacket(seq=8, ts_mono_ms=1235, cmd=SVC_CMD_MOTOR_TEST, arg1=2, arg2=SVC_MOTOR_MAX_PCT + 1, arg3=20).validate()
        with self.assertRaises(ProtocolError):
            ServiceReqPacket(seq=9, ts_mono_ms=1236, cmd=SVC_CMD_MOTOR_TEST, arg1=5, arg2=5, arg3=20).validate()

        resp = ServiceRespPacket(
            seq=3, req_seq=7, cmd=SVC_CMD_DIAG_SENSORS, status=SVC_STATUS_OK,
            data={"fc": {"ok": True}, "sens": {"gyro": "ok"}},
        )
        dec_resp = decode_packet(resp.to_bytes())
        self.assertIsInstance(dec_resp, ServiceRespPacket)
        self.assertEqual(dec_resp.data["sens"]["gyro"], "ok")

    def test_ground_session_service_loopback(self) -> None:
        agent_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        agent_sock.bind(("127.0.0.1", 0))
        agent_sock.settimeout(0.2)
        port = agent_sock.getsockname()[1]

        im = InputManager({"keyboard": KeyboardAdapter(load_default_profile("keyboard"))}, initial_source="keyboard")
        session = GroundSession("127.0.0.1", port, 0, im, rate_hz=25.0)
        mav = _FakeMav()
        core = DroneAgentCore(mav, watchdog_s=0.8, dry_run=False)
        core.fc.last_hb_time = 1000.0
        core.fc.last_sys_status_time = 1000.0
        core.fc.sensors_present = core.fc.sensors_enabled = core.fc.sensors_health = 15 | 2097152

        try:
            req_seq = session.send_diag_sensors()
            data, addr = agent_sock.recvfrom(2048)
            pkt = decode_packet(data)
            self.assertIsInstance(pkt, ServiceReqPacket)
            resp = core.handle_service_req(pkt, now=1000.5)
            agent_sock.sendto(resp.to_bytes(), addr)
            session._poll_rx()
            items = session.pop_service_responses()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].req_seq, req_seq)
            self.assertEqual(items[0].data["sens"]["gyro"], "ok")
        finally:
            session.close()
            agent_sock.close()

    def test_video_tx_manager_and_esp_led_controller(self) -> None:
        class _FakeProc:
            def __init__(self, pid: int = 4321) -> None:
                self.pid = pid
                self.rc: int | None = None
                self.terminated = False

            def poll(self) -> int | None:
                return self.rc

            def terminate(self) -> None:
                self.terminated = True
                self.rc = 0

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self.rc = 0
                return 0

        spawned: list[list[str]] = []

        def _fake_popen(cmd: list[str], **_kw: object) -> _FakeProc:
            spawned.append(cmd)
            return _FakeProc(pid=4320 + len(spawned))

        mgr = VideoTxManager(device="/dev/nonexistent_video_99", video_port=14610, popen_fn=_fake_popen)
        st, data = mgr.handle_command("ppp", "10.77.0.3", test_pattern=False)
        self.assertEqual(st, SVC_STATUS_ERR)  # Без камеры и без test_pattern — отказ.

        st_ok, data_ok = mgr.handle_command("ppp", "10.77.0.3", test_pattern=True)
        self.assertEqual(st_ok, SVC_STATUS_OK)
        self.assertTrue(data_ok["running"])
        self.assertEqual(data_ok["profile"], "ppp")
        self.assertIn("--test-pattern", spawned[-1])

        mgr.retarget_if_needed("10.77.0.9")
        self.assertEqual(mgr.target_host, "10.77.0.9")
        self.assertEqual(len(spawned), 2)

        mgr.stop()
        self.assertFalse(mgr.is_running())

        # Проверка EspLedController: msg, test с причудой `OK (null)` и off.
        sent_cmds: list[str] = []

        def _fake_esp_ok(cmd: str) -> str:
            sent_cmds.append(cmd)
            return "OK (null)" if cmd == "test" else f"OK {cmd}"

        led = EspLedController(send_udp_fn=_fake_esp_ok)
        s_off, d_off = led.send_sync("off", 3, 2)
        self.assertEqual(s_off, SVC_STATUS_OK)
        self.assertEqual(d_off["mode"], "off")
        s_g, _ = led.send_sync("green", 4, 3)
        self.assertEqual(s_g, SVC_STATUS_OK)
        self.assertEqual(sent_cmds[-1], "msg green 4 3")
        s_t, _ = led.send_sync("test", 3, 2)
        self.assertEqual(s_t, SVC_STATUS_OK)

        led_err = EspLedController(send_udp_fn=lambda _c: (_ for _ in ()).throw(OSError("timeout")))
        s_fail, _ = led_err.send_sync("red", 3, 2)
        self.assertEqual(s_fail, SVC_STATUS_ERR)

        # Проверка сквозного сброса seq в GroundSession при перезапуске телеметрии борта.
        agent_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        agent_sock.bind(("127.0.0.1", 0))
        port = agent_sock.getsockname()[1]
        im = InputManager({"keyboard": KeyboardAdapter(load_default_profile("keyboard"))}, initial_source="keyboard")
        session = GroundSession("127.0.0.1", port, 0, im, rate_hz=25.0)
        try:
            session.step()
            _d, src = agent_sock.recvfrom(2048)
            for s in (1, 2, 100):
                t = TelemetryPacket(seq=s, echo_seq=1, echo_ts_ms=1, uptime_ms=10, batt_mv=22000, batt_ca=0,
                                    roll_cd=0, pitch_cd=0, yaw_cd=0, alt_cm=0, mode_id=0, flags=TLM_FLAG_FC_OK,
                                    opi_temp_c10=300, rx_age_ms=1, rx_loss_pct=0)
                agent_sock.sendto(t.to_bytes(), src)
            session._poll_rx()
            self.assertEqual(session.metrics.last_tlm.seq, 100)
            # Эмулируем перезапуск агента: снова пошли пакеты 1, 2.
            for s in (1, 2):
                t = TelemetryPacket(seq=s, echo_seq=1, echo_ts_ms=1, uptime_ms=10, batt_mv=24100, batt_ca=0,
                                    roll_cd=0, pitch_cd=0, yaw_cd=0, alt_cm=0, mode_id=0, flags=TLM_FLAG_FC_OK,
                                    opi_temp_c10=310, rx_age_ms=1, rx_loss_pct=0)
                agent_sock.sendto(t.to_bytes(), src)
            session._poll_rx()
            self.assertEqual(session.metrics.last_tlm.seq, 2)
            self.assertEqual(session.metrics.last_tlm.batt_mv, 24100)
        finally:
            session.close()
            agent_sock.close()

    def test_systemd_unit_generation_and_backup(self) -> None:
        text = build_unit_text(project_dir=Path("/home/work/AI_Video_Map1"), service_user="orangepi")
        self.assertIn("User=orangepi", text)
        self.assertIn("SupplementaryGroups=dialout video", text)
        self.assertIn("KillSignal=SIGINT", text)
        self.assertIn("--fc /dev/ttyS4", text)

        with tempfile.TemporaryDirectory() as tmp:
            unit_p = Path(tmp) / "aivm-drone-agent.service"
            bak_p = Path(tmp) / "aivm-drone-agent.service.bak"
            unit_p.write_text("OLD_UNIT", encoding="utf-8")
            write_unit_file(unit_path=unit_p, project_dir=Path(tmp), backup_path=bak_p, service_user="orangepi")
            self.assertEqual(bak_p.read_text(encoding="utf-8"), "OLD_UNIT")
            self.assertEqual(bak_p.stat().st_mode & 0o777, 0o600)
            self.assertEqual(unit_p.stat().st_mode & 0o777, 0o644)
            self.assertIn("ExecStart=", unit_p.read_text(encoding="utf-8"))

    def test_live_agent_process_reconnect_and_video_led_services(self) -> None:
        """Проверяет живой процесс drone_agent.py: старт без FC, перезапуск пульта, видео и ESP32."""
        def _free_udp_port() -> int:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            p = int(s.getsockname()[1])
            s.close()
            return p

        agent_port = _free_udp_port()
        video_port = _free_udp_port()

        # Локальный эмулятор UDP-приёмника ESP32.
        esp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        esp_sock.bind(("127.0.0.1", 0))
        esp_sock.settimeout(0.05)
        esp_port = int(esp_sock.getsockname()[1])
        esp_stop = threading.Event()
        esp_seen: list[str] = []

        def _esp_srv() -> None:
            while not esp_stop.is_set():
                try:
                    data, addr = esp_sock.recvfrom(128)
                except socket.timeout:
                    continue
                except OSError:
                    break
                cmd = data.decode("ascii", errors="replace").strip()
                esp_seen.append(cmd)
                esp_sock.sendto(f"OK {cmd}".encode("ascii"), addr)

        esp_thr = threading.Thread(target=_esp_srv, daemon=True)
        esp_thr.start()

        proc = subprocess.Popen(
            [
                sys.executable, "-B", str(ROOT / "remote" / "drone_agent.py"),
                "--fc", "none",
                "--listen-host", "127.0.0.1",
                "--listen-port", str(agent_port),
                "--video-port", str(video_port),
                "--video-test-pattern",
                "--esp-host", "127.0.0.1",
                "--esp-port", str(esp_port),
                "--tlm-hz", "20",
            ],
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        s1 = None
        s2 = None
        try:
            # Сессия 1: получаем телеметрию без FC и проверяем ESP32.
            im1 = InputManager({"keyboard": KeyboardAdapter(load_default_profile("keyboard"))}, initial_source="keyboard")
            s1 = GroundSession("127.0.0.1", agent_port, 0, im1, rate_hz=25.0)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                s1.step()
                if s1.metrics.rx_tlm >= 2:
                    break
                time.sleep(0.04)
            self.assertGreaterEqual(s1.metrics.rx_tlm, 2)
            self.assertFalse(s1.metrics.last_tlm.flags & TLM_FLAG_FC_OK)

            s1.send_esp_led("green", duration_s=3, freq_hz=2)
            led_ok = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                s1.step()
                for resp in s1.pop_service_responses():
                    if resp.cmd == SVC_CMD_ESP_LED and resp.status == SVC_STATUS_OK:
                        led_ok = True
                if led_ok:
                    break
                time.sleep(0.04)
            self.assertTrue(led_ok)
            self.assertIn("msg green 3 2", esp_seen)
            s1.close()
            s1 = None

            # Сессия 2: имитируем перезапуск пульта (новый порт, seq с 1) и запускаем/гасим видео.
            im2 = InputManager({"keyboard": KeyboardAdapter(load_default_profile("keyboard"))}, initial_source="keyboard")
            s2 = GroundSession("127.0.0.1", agent_port, 0, im2, rate_hz=25.0)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                s2.step()
                if s2.metrics.rx_tlm >= 2:
                    break
                time.sleep(0.04)
            self.assertGreaterEqual(s2.metrics.rx_tlm, 2, "После перезапуска пульта телеметрия должна вернуться")

            s2.send_video_ctrl("ppp", test_pattern=True)
            vid_started = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                s2.step()
                for resp in s2.pop_service_responses():
                    if resp.cmd == SVC_CMD_VIDEO_CTRL and resp.status == SVC_STATUS_OK and resp.data.get("running"):
                        vid_started = True
                if vid_started and (s2.metrics.last_tlm.flags & TLM_FLAG_VIDEO_OK):
                    break
                time.sleep(0.04)
            self.assertTrue(vid_started)
            self.assertTrue(bool(s2.metrics.last_tlm.flags & TLM_FLAG_VIDEO_OK))

            s2.send_video_ctrl("off")
            vid_stopped = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                s2.step()
                for resp in s2.pop_service_responses():
                    if resp.cmd == SVC_CMD_VIDEO_CTRL and resp.status == SVC_STATUS_OK and not resp.data.get("running"):
                        vid_stopped = True
                if vid_stopped and not (s2.metrics.last_tlm.flags & TLM_FLAG_VIDEO_OK):
                    break
                time.sleep(0.04)
            self.assertTrue(vid_stopped)
            self.assertFalse(bool(s2.metrics.last_tlm.flags & TLM_FLAG_VIDEO_OK))
        finally:
            if s1 is not None:
                s1.close()
            if s2 is not None:
                s2.close()
            esp_stop.set()
            esp_sock.close()
            esp_thr.join(timeout=1.0)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
