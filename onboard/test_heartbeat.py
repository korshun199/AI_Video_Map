"""Проверки стендового heartbeat без подключения реального полётника."""

import contextlib
import io
import os
import pty
import select
import threading
import time
import unittest
from unittest.mock import patch

from pymavlink.dialects.v20 import common
import heartbeat
import heartbeat_start


class GateTest(unittest.TestCase):
    """Проверить запрет ложного heartbeat при неисправном цикле."""

    def test_control_loop_stall_stops_heartbeat(self):
        """Задержавшийся цикл не продолжает посылать сигнал исправности."""
        gate = heartbeat.HeartbeatGate(100.0)
        self.assertTrue(gate.tick(100.0, True, True, 25.0))
        self.assertTrue(gate.tick(101.0, True, True, 25.0))
        with self.assertRaises(RuntimeError):
            gate.tick(103.1, True, True, 25.0)

    def test_control_freshness_stops_heartbeat_after_command_or_feedback_stales(self):
        """Сигнал исправности запрещён, когда устарела команда либо ответ."""
        control = heartbeat.ControlFreshness(command_timeout=.5, feedback_timeout=1.0)
        self.assertFalse(control.healthy(100))
        control.record_command(100)
        control.record_feedback(100)
        self.assertTrue(control.healthy(100.4))
        gate = heartbeat.HeartbeatGate(100)
        with self.assertRaises(RuntimeError):
            gate.tick(100.6, True, control.healthy(100.6), 25.0)
        control.record_command(101)
        self.assertFalse(control.healthy(101.1))
        control.record_feedback(101.1)
        self.assertTrue(control.healthy(101.1))

    def test_freshness_rejects_bad_time(self):
        """Ошибка часов не превращается в свежую команду."""
        with self.assertRaises(ValueError):
            heartbeat.ControlFreshness(0, 1)
        control = heartbeat.ControlFreshness(.5, 1)
        control.record_command(10)
        with self.assertRaises(ValueError):
            control.record_command(9)
        self.assertFalse(control.healthy(float('nan')))

    def test_lost_fc_stops_heartbeat(self):
        """Отсутствие свежего HEARTBEAT полётника прекращает передачу."""
        gate = heartbeat.HeartbeatGate(100.0)
        for now in (100.0, 101.0, 102.0, 103.0):
            gate.tick(now, False, True, 25.0)
        with self.assertRaises(RuntimeError):
            gate.tick(103.1, False, True, 25.0)

    def test_unhealthy_control_or_temperature_stops(self):
        """Ошибка цикла или перегрев не становятся сигналом исправности."""
        for ok, temp in ((False, 25.0), (True, 70.0), (True, float('nan'))):
            with self.subTest(ok=ok, temp=temp), self.assertRaises(RuntimeError):
                heartbeat.HeartbeatGate(100.0).tick(100.0, True, ok, temp)

    def test_profile_requires_real_failsafe_and_single_id(self):
        """Отсутствие реакции, обход failsafe или диапазон ID запрещают запуск."""
        profile = {'FS_GCS_ENABLE': 5, 'FS_GCS_TIMEOUT': 5, 'FS_OPTIONS': 0,
                   'MAV_GCS_SYSID': 250, 'MAV_GCS_SYSID_HI': 0}
        self.assertEqual(heartbeat.verify_profile(profile), 250)
        for change in ({'FS_GCS_ENABLE': 0}, {'FS_OPTIONS': 16}, {'FS_OPTIONS': 2},
                       {'MAV_GCS_SYSID_HI': 255}, {'FS_GCS_TIMEOUT': 0}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                heartbeat.verify_profile(dict(profile, **change))

    def test_closed_launch_channel_is_detected(self):
        """Закрытие канала запуска останавливает стендовый heartbeat."""
        reader, writer = os.pipe()
        class Input:
            """Предоставить программе читаемый конец тестового канала."""
            def fileno(self):
                return reader
        try:
            with patch.object(heartbeat.sys, 'stdin', Input()):
                self.assertFalse(heartbeat.parent_lost())
                os.close(writer)
                writer = None
                self.assertTrue(heartbeat.parent_lost())
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)

    def test_remote_wrapper_requests_bench_and_parent_watch(self):
        """Удалённая команда всегда ограничена стендом и каналом запуска."""
        class Process:
            """Имитировать завершившийся SSH без сетевого подключения."""
            def __init__(self):
                self.stdin = io.StringIO()
            def wait(self, timeout=None):
                return 0
            def poll(self):
                return 0
        process = Process()
        with patch.object(heartbeat_start, 'orange_target', return_value='oleg@example.invalid'), \
             patch.object(heartbeat_start.subprocess, 'Popen', return_value=process) as launch:
            self.assertEqual(heartbeat_start.start(5), 0)
            argv = launch.call_args.args[0]
            self.assertEqual(argv[0], 'ssh')
            self.assertIn('--bench', argv[-1])
            self.assertIn('--watch-parent', argv[-1])
            self.assertIn('--seconds 5', argv[-1])
            self.assertTrue(process.stdin.closed)


class SerialTest(unittest.TestCase):
    """Проверить реальные MAVLink-кадры через виртуальный последовательный порт."""

    def test_bench_sends_only_matching_heartbeat_and_reads(self):
        """Ответить как полётник и проверить исходящие сообщения программы."""
        master, slave = pty.openpty()
        port = os.ttyname(slave)
        stop = threading.Event()
        received = []
        failures = []
        profile = {'FS_GCS_ENABLE': 5, 'FS_GCS_TIMEOUT': 5, 'FS_OPTIONS': 0,
                   'MAV_GCS_SYSID': 255, 'MAV_GCS_SYSID_HI': 0}

        class Writer:
            """Передавать MAVLink-кадры эмулятора в противоположный конец PTY."""

            def write(self, data):
                return os.write(master, data)

        sender = common.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        parser = common.MAVLink(None)
        parser.robust_parsing = True

        def aircraft():
            """Отдавать HEARTBEAT и значения запрошенных параметров."""
            next_hb = 0.0
            while not stop.is_set():
                try:
                    now = time.monotonic()
                    if now >= next_hb:
                        sender.heartbeat_send(common.MAV_TYPE_QUADROTOR,
                                              common.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                              0, 0, common.MAV_STATE_STANDBY)
                        next_hb = now + .25
                    if select.select([master], [], [], .03)[0]:
                        for message in parser.parse_buffer(os.read(master, 4096)) or []:
                            kind = message.get_type()
                            if kind in ('HEARTBEAT', 'PARAM_REQUEST_READ', 'COMMAND_LONG', 'PARAM_SET'):
                                received.append((kind, message.get_srcSystem()))
                            if kind == 'PARAM_REQUEST_READ':
                                name = message.param_id
                                if name in profile:
                                    sender.param_value_send(name.encode('ascii'), float(profile[name]),
                                                            common.MAV_PARAM_TYPE_REAL32, len(profile), 0)
                except (OSError, ValueError, TypeError) as error:
                    failures.append(str(error))
                    return

        worker = threading.Thread(target=aircraft, daemon=True)
        worker.start()
        try:
            with patch.object(heartbeat, 'find_port', return_value=port), \
                 patch.object(heartbeat, 'temperature', return_value=25.0), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(heartbeat.run_bench(3.2), 0)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and len([m for m in received if m[0] == 'HEARTBEAT' and m[1] == 255]) < 3:
                time.sleep(.02)
            self.assertFalse(failures, failures)
            self.assertGreaterEqual(len([m for m in received if m == ('HEARTBEAT', 255)]), 3)
            self.assertFalse([m for m in received if m[0] in ('COMMAND_LONG', 'PARAM_SET')], received)
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)


if __name__ == '__main__':
    unittest.main()
