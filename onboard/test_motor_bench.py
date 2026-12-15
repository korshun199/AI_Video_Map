"""Проверка ограниченного моторного теста на виртуальном MAVLink-порту."""

import contextlib
import io
import json
import os
import pty
import select
import shlex
import threading
import time
import unittest
from unittest.mock import patch

from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as common
import motor_bench
import motor_start


class MotorBenchTest(unittest.TestCase):
    """Проверить реальный формат команд без физического двигателя."""

    def scenario(self, bad_mapping, motor=1, observe=False):
        """Эмулировать телеметрию, параметры и ответ на моторную команду."""
        master, slave = pty.openpty()
        stop = threading.Event()
        received, errors = [], []
        profile = {'FS_GCS_ENABLE': 5, 'FS_GCS_TIMEOUT': 5, 'FS_OPTIONS': 0,
                   'MAV_GCS_SYSID': 255, 'MAV_GCS_SYSID_HI': 0, **motor_bench.EXPECTED}
        if bad_mapping:
            profile['SERVO1_FUNCTION'] = 99

        class Writer:
            """Передать бинарный MAVLink в виртуальный последовательный порт."""
            def write(self, data):
                return os.write(master, data)

        class Model:
            """Подставить в тесте модель Orange вместо модели ноутбука."""
            def read_bytes(self):
                return b'Orange Pi 5\0'

        sender = common.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        parser = common.MAVLink(None)
        parser.robust_parsing = True

        def controller():
            """Отвечать строго на диагностические запросы и моторную команду."""
            hb = 0.0
            test_until = 0.0
            while not stop.is_set():
                try:
                    now = time.monotonic()
                    if test_until and now >= test_until:
                        sender.statustext_send(common.MAV_SEVERITY_INFO, b'Finished motor test')
                        test_until = 0.0
                    if now >= hb:
                        sender.heartbeat_send(common.MAV_TYPE_QUADROTOR, common.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                              common.MAV_MODE_FLAG_SAFETY_ARMED if test_until else 0,
                                              0, common.MAV_STATE_STANDBY)
                        hb = now + .2
                    if not select.select([master], [], [], .03)[0]:
                        continue
                    for msg in parser.parse_buffer(os.read(master, 4096)) or []:
                        if msg.get_type() == 'PARAM_REQUEST_READ' and msg.param_id in profile:
                            sender.param_value_send(msg.param_id.encode(), float(profile[msg.param_id]),
                                                    common.MAV_PARAM_TYPE_REAL32, len(profile), 0)
                        elif msg.get_type() == 'COMMAND_LONG':
                            if msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 1:
                                bit = 268435456
                                sender.sys_status_send(bit, bit, bit, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                            elif msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 245:
                                sender.extended_sys_state_send(0, common.MAV_LANDED_STATE_ON_GROUND)
                            elif msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 36:
                                sender.servo_output_raw_send(0, 0, 1000, 1050, 1000, 1000, 0, 0, 0, 0)
                            elif msg.command == common.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 11030:
                                sender.esc_telemetry_1_to_4_send([0]*4, [0]*4, [0]*4, [0]*4,
                                                               [0, 500, 0, 0], [1, 1, 1, 1])
                            elif msg.command == common.MAV_CMD_DO_MOTOR_TEST:
                                received.append((msg.param1, msg.param2, msg.param3, msg.param4, msg.param5))
                                sender.command_ack_send(msg.command, common.MAV_RESULT_ACCEPTED)
                                sender.statustext_send(common.MAV_SEVERITY_INFO, b'Starting motor test')
                                test_until = time.monotonic() + .6
                except (OSError, ValueError, TypeError) as error:
                    errors.append(str(error))
                    break

        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        try:
            output = io.StringIO()
            with patch.object(motor_bench, 'Path', return_value=Model()), \
                 patch.object(motor_bench, 'find_port', return_value=os.ttyname(slave)), \
                 patch.object(motor_bench, 'temperature', return_value=25.0), \
                 contextlib.redirect_stdout(output):
                if bad_mapping:
                    with self.assertRaises(RuntimeError):
                        motor_bench.run_test(True, False, motor, observe)
                else:
                    self.assertEqual(motor_bench.run_test(True, False, motor, observe), 0)
            self.assertFalse(errors, errors)
            return (received, output.getvalue()) if observe else received
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)

    def test_sends_one_limited_motor_command(self):
        """Отправить один тест мотора 1 на 5 процентов на 3 секунды."""
        self.assertEqual(self.scenario(False), [(1.0, float(common.MOTOR_TEST_THROTTLE_PERCENT), 5.0, 3.0, 1.0)])

    def test_refuses_wrong_motor_mapping(self):
        """При другом назначении выхода не отправлять моторную команду."""
        self.assertEqual(self.scenario(True), [])

    def test_selects_motor_three(self):
        """Передать только выбранный третий двигатель с теми же пределами."""
        self.assertEqual(self.scenario(False, 3), [(3.0, float(common.MOTOR_TEST_THROTTLE_PERCENT), 5.0, 3.0, 1.0)])

    def test_refuses_out_of_range_before_hardware(self):
        """Недопустимый номер отвергнуть до доступа к последовательному порту."""
        with self.assertRaises(RuntimeError):
            motor_bench.run_test(True, False, 5)

    def test_refuses_observation_without_motor_test(self):
        """Не выдавать холостой опрос за измерение оборотов при вращении."""
        with self.assertRaises(RuntimeError):
            motor_bench.run_test(False, False, observe=True)

    def test_remote_observation_enables_mavlink2_and_compiles(self):
        """Проверить сборку команды Orange без запуска SSH и двигателя."""
        class Process:
            """Имитировать успешно завершившийся SSH-процесс."""
            def __init__(self):
                self.stdin = io.StringIO()
            def wait(self, timeout=None):
                return 0
            def poll(self):
                return 0
        process = Process()
        with patch.object(motor_start, 'orange_target', return_value='oleg@example.invalid'), \
             patch.object(motor_start.subprocess, 'Popen', return_value=process) as launch:
            self.assertEqual(motor_start.start(True, 1, True), 0)
            command = shlex.split(launch.call_args.args[0][-1])
            self.assertIn('--execute', command)
            self.assertIn('--observe', command)
            self.assertIn('MAVLINK20', command[4])
            compile(command[4], 'remote.py', 'exec')

    @unittest.skipUnless(hasattr(mavutil.mavlink, 'MAVLINK_MSG_ID_ESC_TELEMETRY_1_TO_4'),
                         'проверка телеметрии требует MAVLINK20=1')
    def test_collects_esc_and_output_samples_without_extra_motor_command(self):
        """Получить имитированную телеметрию, отправив единственный моторный тест."""
        commands, output = self.scenario(False, observe=True)
        self.assertEqual(commands, [(1.0, float(common.MOTOR_TEST_THROTTLE_PERCENT), 5.0, 3.0, 1.0)])
        line = next(line for line in output.splitlines() if line.startswith('[Телеметрия] {'))
        report = json.loads(line[len('[Телеметрия] '):])
        self.assertGreaterEqual(report['esc_samples'], 1)
        self.assertGreaterEqual(report['output_samples'], 1)
        self.assertEqual(report['esc_last']['rpm'], [0, 500, 0, 0])


if __name__ == '__main__':
    unittest.main()
