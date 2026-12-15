"""Проверка реакции выходов и возврата в DISARM на виртуальном MAVLink."""

import contextlib
import io
import os
import pty
import select
import shlex
import threading
import time
import unittest
from unittest.mock import patch
from pymavlink.dialects.v20 import ardupilotmega as mav
import yaw_bench
import yaw_start


class YawBenchTest(unittest.TestCase):
    """Проверить ограниченный режим без настоящего полётника."""

    def test_powered_yaw_stays_outside_deadzone_and_within_limit(self):
        """Поворот остаётся за мёртвой зоной и не превышает прежний предел."""
        self.assertEqual(yaw_bench.powered_yaw_step(20, 25), 25)
        self.assertEqual(yaw_bench.powered_yaw_step(0, 25), 25)
        self.assertEqual(yaw_bench.powered_yaw_step(24, 25), 25)
        with self.assertRaises(RuntimeError):
            yaw_bench.powered_yaw_step(25, 25)
        with self.assertRaises(RuntimeError):
            yaw_bench.powered_yaw_step(-1, 25)

    def test_headroom_uses_each_sample_and_each_motor(self):
        """Пик, скрытый медианой, остаётся виден в запасе конкретного выхода."""
        samples = [[1200, 1150, 1100, 1100], [1299, 1160, 1100, 1100],
                   [1200, 1140, 1100, 1100]]
        data = yaw_bench.output_headroom(samples, [1300] * 4)
        self.assertEqual(data['peaks'], [1299, 1160, 1100, 1100])
        self.assertEqual(data['headroom'], [1, 140, 200, 200])
        self.assertEqual(data['samples'], 3)
        with self.assertRaises(ValueError):
            yaw_bench.output_headroom([], [1300] * 4)

    def test_indicator_confirmation_is_logged_only_after_ack(self):
        """Подтверждённый ответ ESP32 попадает в журнал, неверный отклоняется."""
        with patch.object(yaw_bench.socket, 'socket') as factory, contextlib.redirect_stdout(io.StringIO()) as output:
            sender = factory.return_value.__enter__.return_value
            sender.recvfrom.return_value = (b'OK msg blue 1 3', ('192.168.11.1', 41414))
            yaw_bench.signal('blue')
            self.assertIn('ESP32 подтвердила сигнал blue', output.getvalue())
            sender.recvfrom.return_value = (b'WRONG', ('192.168.11.1', 41414))
            with self.assertRaises(RuntimeError):
                yaw_bench.signal('blue')

    def scenario(self, deny_arm=False, stuck_yaw=False, powered=False, stuck_rc=False):
        """Эмулировать телеметрию, калибровку и команды выходам."""
        master, slave = pty.openpty()
        stop = threading.Event()
        controls, commands, errors = [], [], []
        control_times = []
        profile = {'FS_GCS_ENABLE': 5, 'FS_GCS_TIMEOUT': 5, 'FS_OPTIONS': 0,
                   'MAV_GCS_SYSID': 255, 'MAV_GCS_SYSID_HI': 0,
                   'FRAME_CLASS': 1, 'FRAME_TYPE': 12, 'RC_OPTIONS': 32, 'RC_OVERRIDE_TIME': 3,
                   'SERVO1_FUNCTION': 33, 'SERVO2_FUNCTION': 34, 'SERVO3_FUNCTION': 35, 'SERVO4_FUNCTION': 36,
                   'RCMAP_ROLL': 1, 'RCMAP_PITCH': 2, 'RCMAP_THROTTLE': 3, 'RCMAP_YAW': 4}
        for number in range(1, 5):
            profile.update({f'RC{number}_MIN': 1100, f'RC{number}_MAX': 1900,
                            f'RC{number}_TRIM': 1100 if number == 3 else 1500,
                            f'RC{number}_REVERSED': 0, f'RC{number}_DZ': 30 if number == 3 else 20,
                            f'SERVO{number}_MIN': 1000, f'SERVO{number}_MAX': 2000})

        class Writer:
            """Передать бинарный MAVLink в другой конец PTY."""
            def write(self, data):
                return os.write(master, data)

        class Model:
            """Подставить модель Orange для виртуального теста."""
            def read_bytes(self):
                return b'Orange Pi 5\0'

        class FakeGuard:
            """В негативном тесте не посылать SIGKILL процессу тестов."""
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def beat(self):
                pass
            def finish(self):
                pass
            def abort(self):
                pass

        sender = mav.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        parser = mav.MAVLink(None)
        parser.robust_parsing = True

        def controller():
            """Передавать состояние, принимать команды и выдавать модельные выходы."""
            next_hb = 0.0
            armed = False
            yaw = 1500
            throttle = 1100
            while not stop.is_set():
                try:
                    now = time.monotonic()
                    if now >= next_hb:
                        sender.heartbeat_send(mav.MAV_TYPE_QUADROTOR, mav.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                              mav.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0,
                                              0, mav.MAV_STATE_STANDBY)
                        next_hb = now + .15
                    if not select.select([master], [], [], .02)[0]:
                        continue
                    for msg in parser.parse_buffer(os.read(master, 4096)) or []:
                        kind = msg.get_type()
                        if kind == 'PARAM_REQUEST_READ' and msg.param_id in profile:
                            sender.param_value_send(msg.param_id.encode(), float(profile[msg.param_id]),
                                                    mav.MAV_PARAM_TYPE_REAL32, len(profile), 0)
                        elif kind == 'RC_CHANNELS_OVERRIDE':
                            throttle, yaw = msg.chan3_raw, msg.chan4_raw
                            controls.append((throttle, yaw))
                            control_times.append((time.monotonic(), throttle, yaw))
                        elif kind == 'COMMAND_LONG':
                            if msg.command == mav.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 1:
                                bit = 268435456
                                sender.sys_status_send(bit, bit, bit, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                            elif msg.command == mav.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 245:
                                sender.extended_sys_state_send(0, mav.MAV_LANDED_STATE_ON_GROUND)
                            elif msg.command == mav.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 36:
                                diff = -40 if stuck_yaw and yaw != 1500 else yaw - 1500
                                base = 1100 + max(0, throttle - 1100)
                                sender.servo_output_raw_send(0, 0, base-diff, base+diff, base+diff, base-diff, 0, 0, 0, 0)
                            elif msg.command == mav.MAV_CMD_REQUEST_MESSAGE and msg.param1 == 65:
                                observed_yaw = 1500 if stuck_rc else yaw
                                sender.rc_channels_send(0, 8, 1500, 1500, throttle, observed_yaw,
                                                        *([65535] * 14), 255)
                            elif msg.command == mav.MAV_CMD_COMPONENT_ARM_DISARM:
                                commands.append((msg.param1, msg.param2))
                                accepted = not (deny_arm and msg.param1 == 1)
                                if accepted:
                                    armed = bool(msg.param1)
                                sender.command_ack_send(msg.command, mav.MAV_RESULT_ACCEPTED if accepted else mav.MAV_RESULT_DENIED)
                except (OSError, ValueError, TypeError) as error:
                    errors.append(str(error))
                    break

        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        output = io.StringIO()
        try:
            with patch.object(yaw_bench, 'Path', return_value=Model()), \
                 patch.object(yaw_bench, 'find_port', return_value=os.ttyname(slave)), \
                 patch.object(yaw_bench, 'temperature', return_value=25.0), \
                 patch.object(yaw_bench, 'READY_SECONDS', 1.0), \
                 patch.object(yaw_bench, 'STAGE_SECONDS', 1.8), \
                 patch.object(yaw_bench, 'YAW_SECONDS', 1.8), \
                 patch.object(yaw_bench, 'signal_begin', return_value=(io.StringIO(), b'OK')), \
                 patch.object(yaw_bench, 'signal_finish'), \
                 patch.object(yaw_bench, 'BenchGuard', FakeGuard if stuck_rc else yaw_bench.BenchGuard), \
                 patch.object(yaw_bench, 'signal') as signal, contextlib.redirect_stdout(output):
                if deny_arm or stuck_yaw or stuck_rc:
                    with self.assertRaises(RuntimeError):
                        yaw_bench.run_test(powered=powered)
                else:
                    self.assertEqual(yaw_bench.run_test(powered=powered), 0)
                    self.assertEqual(signal.call_count, 5 if powered else 8)
                    if powered:
                        high_times = [stamp for stamp, gas, _ in control_times if gas == 1131]
                        self.assertGreater(len(high_times), 3)
                        self.assertLess(high_times[-1] - high_times[0], 2.5)
            time.sleep(.2)
            self.assertFalse(errors, errors)
            return commands, controls, output.getvalue()
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)

    def test_only_one_arm_and_confirmed_disarm(self):
        """Проверить ARM, малый газ, обе стороны и штатный DISARM."""
        commands, controls, output = self.scenario()
        self.assertIn((1.0, 0.0), commands)
        self.assertIn((0.0, 0.0), commands)
        self.assertEqual(sum(cmd[0] == 1 for cmd in commands), 1)
        self.assertIn((1140, 1420), controls)
        self.assertIn((1140, 1580), controls)
        self.assertIn('"commanded_yaw_response": true', output)
        self.assertIn('"real_motors_verified": false', output)

    def test_denied_arm_never_sends_throttle_or_yaw(self):
        """При отказе ARM ограничиться нейтралью и попытаться снять ARM."""
        commands, controls, output = self.scenario(deny_arm=True)
        self.assertIn((1.0, 0.0), commands)
        self.assertIn((0.0, 0.0), commands)
        self.assertFalse(any(throttle != 1100 or yaw != 1500 for throttle, yaw in controls
                             if throttle != 0 and yaw != 0))

    def test_powered_mode_starts_guard_and_disarms(self):
        """Защищённый режим выполняет последовательность на виртуальном порту."""
        commands, controls, output = self.scenario(powered=True)
        self.assertIn('[ЗАЩИТА] Сторожевой процесс запущен до ARM', output)
        self.assertIn((1.0, 0.0), commands)
        self.assertIn((0.0, 0.0), commands)
        self.assertIn((1100, 1475), controls)
        self.assertIn((1100, 1525), controls)
        self.assertIn('[Стик] влево: RC4=1475', output)
        self.assertIn('[Стик] вправо: RC4=1525', output)
        self.assertIn('"stick_yaw_confirmed": true', output)
        self.assertIn('"commanded_yaw_response": null', output)
        self.assertIn('"powered_bench": true', output)
        self.assertIn('[ЗАПАС]', output)
        self.assertIn('"headroom"', output)

    def test_missing_stick_reaction_never_increases_throttle(self):
        """Если RC-канал не меняется, газовый этап не выполняется."""
        commands, controls, output = self.scenario(powered=True, stuck_rc=True)
        self.assertIn('полётник не подтвердил команду стика RC4', output)
        self.assertFalse(any(gas > 1100 and gas != 65535 for gas, _ in controls))

    def test_same_direction_does_not_count_as_yaw_response(self):
        """Одинаковая реакция в обе стороны не считается успешным поворотом."""
        commands, controls, output = self.scenario(stuck_yaw=True)
        self.assertIn((0.0, 0.0), commands)
        self.assertIn('"commanded_yaw_response": false', output)

    def test_remote_wrapper_requires_unpowered_mode_and_parent_watch(self):
        """Проверить сборку команды Orange, не выполняя SSH и ARM."""
        class Process:
            """Имитировать завершившееся SSH-соединение."""
            def __init__(self):
                self.stdin = io.StringIO()
            def wait(self, timeout=None):
                return 0
            def poll(self):
                return 0
        process = Process()
        with patch.object(yaw_start, 'orange_target', return_value='oleg@example.invalid'), \
             patch.object(yaw_start.subprocess, 'Popen', return_value=process) as launch:
            self.assertEqual(yaw_start.start(), 0)
            command = shlex.split(launch.call_args.args[0][-1])
            self.assertIn('--no-battery', command)
            self.assertIn('--watch-parent', command)
            self.assertIn('MAVLINK20', command[4])
            compile(command[4], 'remote.py', 'exec')


if __name__ == '__main__':
    unittest.main()
