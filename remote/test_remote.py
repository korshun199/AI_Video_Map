#!/usr/bin/env python3
"""Юнит-тесты и локальный UDP loopback-тест модуля remote/ (Шаг 1)."""

from __future__ import annotations

import socket
import sys
import tempfile
import unittest
from pathlib import Path

# Подключаем корень проекта для импорта пакета remote.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from remote.drone_agent import DroneAgentCore
from remote.ground_app import GroundSession, monotonic_ms
from remote.wg.gen_configs import WgConfigError, render_configs, validate_endpoint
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
    SVC_CMD_MOTOR_TEST,
    SVC_MOTOR_MAX_PCT,
    SVC_STATUS_OK,
    TLM_FLAG_ARMED,
    TLM_FLAG_FC_OK,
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
                keepalive=20,
                out_dir=out,
                keygen_fn=_fake_keygen,
            )
            self.assertEqual(set(files.keys()), {"vps", "opi5", "pc"})
            self.assertEqual(files["vps"].stat().st_mode & 0o777, 0o600)
            self.assertEqual(out.stat().st_mode & 0o777, 0o700)
            self.assertIn("AllowedIPs = 10.77.0.0/24", files["opi5"].read_text(encoding="utf-8"))
            self.assertIn("AllowedIPs = 10.77.0.0/24", files["pc"].read_text(encoding="utf-8"))
            self.assertIn("ListenPort = 51820", files["vps"].read_text(encoding="utf-8"))
        # Повторный запуск без force должен отказаться перезаписывать ключи.
            with self.assertRaises(WgConfigError):
                render_configs("203.0.113.10:51820", out_dir=out, keygen_fn=_fake_keygen, force=False)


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


if __name__ == "__main__":
    unittest.main()
