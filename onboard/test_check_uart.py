"""Проверки отдельного UART-адаптера без подключения реального полётника."""

import contextlib
import io
import math
import os
from pathlib import Path
import tempfile
import threading
import select
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import check
import check_uart as uart


class Message:
    """Учебное MAVLink-сообщение с указанным источником."""

    def __init__(self, kind, name='', value=0, system=1, component=1, base_mode=0):
        self.kind, self.param_id, self.param_value = kind, name, value
        self.system, self.component, self.base_mode = system, component, base_mode

    def get_type(self):
        """Вернуть тип учебного сообщения."""
        return self.kind

    def get_srcSystem(self):
        """Вернуть system ID источника."""
        return self.system

    def get_srcComponent(self):
        """Вернуть component ID источника."""
        return self.component


class UartTest(unittest.TestCase):
    """Проверить порт, настройки и сохранение USB-сценария."""

    def test_device_tree_binding_accepts_only_m0(self):
        """Разрешить UART4 только с активным узлом и выбранным M0."""
        with tempfile.TemporaryDirectory(dir=check.ROOT / 'tmp') as folder:
            root = Path(folder)
            node = root / 'serial@feb70000'
            node.mkdir()
            (node / 'status').write_bytes(b'okay\0')
            (node / 'pinctrl-0').write_bytes(b'\0\0\1\x6f')
            group = root / 'phandle'
            group.write_bytes(b'\0\0\1\x6f')
            tty = root / 'tty-node'
            tty.symlink_to(node, target_is_directory=True)
            uart.verify_binding(node, group, tty)
            group.write_bytes(b'\0\0\4\0')
            with self.assertRaisesRegex(RuntimeError, 'M0'):
                uart.verify_binding(node, group, tty)
            group.write_bytes(b'\0\0\1\x6f')
            (node / 'status').write_bytes(b'disabled\0')
            with self.assertRaisesRegex(RuntimeError, 'выключен'):
                uart.verify_binding(node, group, tty)

    def test_wrong_device_tree_node_is_rejected(self):
        """Не считать другое последовательное устройство UART4."""
        with tempfile.TemporaryDirectory(dir=check.ROOT / 'tmp') as folder:
            root = Path(folder)
            node, other = root / 'uart4', root / 'uart0'
            node.mkdir()
            other.mkdir()
            (node / 'status').write_bytes(b'okay\0')
            (node / 'pinctrl-0').write_bytes(b'\0\0\0\1')
            group = root / 'phandle'
            group.write_bytes(b'\0\0\0\1')
            tty = root / 'tty-node'
            tty.symlink_to(other, target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, 'другой контроллер'):
                uart.verify_binding(node, group, tty)

    def test_busy_port_is_rejected(self):
        """При занятом UART или активной консоли не открывать порт."""
        with patch.object(uart, 'DEVICE', '/dev/null'), patch.object(uart, 'verify_binding'), \
             patch.object(uart.subprocess, 'run', side_effect=[
                 SimpleNamespace(returncode=0), SimpleNamespace(returncode=3)]):
            with self.assertRaisesRegex(RuntimeError, 'занят'):
                uart.find_uart()
        with patch.object(uart, 'DEVICE', '/dev/null'), patch.object(uart, 'verify_binding'), \
             patch.object(uart.subprocess, 'run', side_effect=[
                 SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)]):
            with self.assertRaisesRegex(RuntimeError, 'консолью'):
                uart.find_uart()

    def test_missing_uart_does_not_fall_back_to_usb_or_esp(self):
        """При отключённом UART4 не выбирать другие порты автоматически."""
        with patch.object(uart, 'DEVICE', '/dev/aivm-test-missing'):
            with self.assertRaisesRegex(RuntimeError, 'нет /dev/ttyS4'):
                uart.find_uart()

    def test_profile_checks_exact_settings_and_only_reads(self):
        """Проверить настройки UART1 ответами от нужного источника."""
        import preflight_scan
        from pymavlink import mavutil

        conn = SimpleNamespace(mav=SimpleNamespace(param_request_read_send=Mock()))
        replies = [Message('PARAM_VALUE', name, value) for name, value in uart.EXPECTED.items()]
        conn.recv_match = Mock(side_effect=replies)
        with patch.object(preflight_scan, 'temperature', return_value=30), contextlib.redirect_stdout(io.StringIO()):
            actual = uart.verify_uart_params(conn, (1, 1), mavutil)
        self.assertEqual(actual, uart.EXPECTED)
        self.assertEqual(conn.mav.param_request_read_send.call_count, 3)
        self.assertEqual([x.args[2] for x in conn.mav.param_request_read_send.call_args_list],
                         [name.encode() for name in uart.EXPECTED])

    def test_uart_yaw_step_is_the_smallest_safe_step(self):
        """Выбрать минимальное смещение за мёртвой зоной, не поднимая лимит."""
        self.assertEqual(uart.uart_yaw_step(0, 25), 10)
        self.assertEqual(uart.uart_yaw_step(9, 25), 10)
        self.assertEqual(uart.uart_yaw_step(20, 25), 21)
        self.assertEqual(uart.uart_yaw_step(24, 25), 25)
        for deadzone, maximum in ((-1, 25), (25, 25), (0, 9)):
            with self.subTest(deadzone=deadzone, maximum=maximum):
                with self.assertRaises(RuntimeError):
                    uart.uart_yaw_step(deadzone, maximum)

    def test_wrong_uart_configuration_never_passes(self):
        """Неверный протокол, скорость или инверсия запрещают силовой тест."""
        import preflight_scan
        from pymavlink import mavutil

        for bad in (0, 1, 3, 57, float('nan')):
            with self.subTest(value=bad):
                conn = SimpleNamespace(mav=SimpleNamespace(param_request_read_send=Mock()))
                conn.recv_match = Mock(return_value=Message('PARAM_VALUE', 'SERIAL1_PROTOCOL', bad))
                with patch.object(preflight_scan, 'temperature', return_value=30):
                    with self.assertRaisesRegex(RuntimeError, 'SERIAL1_PROTOCOL'):
                        uart.verify_uart_params(conn, (1, 1), mavutil)
        for name, bad in (('SERIAL1_BAUD', 115), ('SERIAL1_OPTIONS', 1)):
            replies = [Message('PARAM_VALUE', key, bad if key == name else value)
                       for key, value in uart.EXPECTED.items()]
            conn = SimpleNamespace(mav=SimpleNamespace(param_request_read_send=Mock()),
                                   recv_match=Mock(side_effect=replies))
            with patch.object(preflight_scan, 'temperature', return_value=30):
                with self.assertRaisesRegex(RuntimeError, name):
                    uart.verify_uart_params(conn, (1, 1), mavutil)

    def test_armed_heartbeat_is_rejected(self):
        """Получение ARM до проверки параметров сразу останавливает опрос."""
        import preflight_scan
        from pymavlink import mavutil

        conn = SimpleNamespace(mav=SimpleNamespace(param_request_read_send=Mock()),
                               recv_match=Mock(return_value=Message('HEARTBEAT', base_mode=128)))
        with patch.object(preflight_scan, 'temperature', return_value=30):
            with self.assertRaisesRegex(RuntimeError, 'вооружён'):
                uart.verify_uart_params(conn, (1, 1), mavutil)

    def test_transport_uses_uart_57600_and_restores_usb(self):
        """Процесс UART не меняет USB-функции после завершения адаптера."""
        import preflight_scan
        import yaw_bench_v2
        from pymavlink import mavutil

        before = (preflight_scan.find_port, preflight_scan.read_profile,
                  yaw_bench_v2.find_port, yaw_bench_v2.read_profile,
                  yaw_bench_v2.powered_yaw_step)
        virtual = SimpleNamespace(mav=SimpleNamespace(heartbeat_send=Mock()), close=Mock(),
                                  wait_heartbeat=Mock())
        with patch.object(mavutil, 'mavlink_connection', return_value=virtual) as connect:
            previous = mavutil.mavlink_connection
            with uart.uart_transport():
                self.assertIs(mavutil.mavlink_connection('/dev/ttyS4', baud=115200), virtual)
                self.assertEqual(connect.call_args.kwargs['baud'], 57600)
                self.assertEqual(connect.call_args.kwargs['source_component'],
                                 mavutil.mavlink.MAV_COMP_ID_ONBOARD_COMPUTER)
                virtual.mav.heartbeat_send.assert_called_once()
                with self.assertRaisesRegex(RuntimeError, 'другой порт'):
                    mavutil.mavlink_connection('/dev/ttyS0', baud=115200)
            self.assertIs(mavutil.mavlink_connection, previous)
        self.assertEqual(before, (preflight_scan.find_port, preflight_scan.read_profile,
                                  yaw_bench_v2.find_port, yaw_bench_v2.read_profile,
                                  yaw_bench_v2.powered_yaw_step))

    def test_real_pty_is_opened_at_57600(self):
        """Открыть локальный псевдотерминал, проверив скорость адаптера."""
        from pymavlink import mavutil

        master, slave = os.openpty()
        try:
            device = os.ttyname(slave)
            with patch.object(uart, 'DEVICE', device), uart.uart_transport():
                connection = mavutil.mavlink_connection(device, baud=115200, autoreconnect=False)
                try:
                    self.assertEqual(connection.port.baudrate, 57600)
                finally:
                    connection.close()
        finally:
            os.close(master)
            os.close(slave)

    def test_silent_controller_wakes_from_onboard_heartbeat(self):
        """Получить первый ответ от модели, молчащей до входящего HEARTBEAT."""
        from pymavlink import mavutil
        from pymavlink.dialects.v20 import ardupilotmega as mav

        master, slave = os.openpty()
        stop, received, errors = threading.Event(), [], []

        class Writer:
            """Передать ответ полётника через псевдотерминал."""
            def write(self, data):
                return os.write(master, data)

        sender = mav.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        decoder = mav.MAVLink(None)
        decoder.robust_parsing = True

        def controller():
            """Отвечать только после корректного heartbeat бортового компьютера."""
            while not stop.is_set():
                try:
                    if not select.select([master], [], [], .05)[0]:
                        continue
                    for message in decoder.parse_buffer(os.read(master, 4096)) or []:
                        received.append(message.get_type())
                        if message.get_type() == 'HEARTBEAT':
                            sender.heartbeat_send(mav.MAV_TYPE_QUADROTOR,
                                                  mav.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                                  0, 0, mav.MAV_STATE_STANDBY)
                except (OSError, ValueError, TypeError) as error:
                    if not stop.is_set():
                        errors.append(str(error))
                    return

        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        try:
            device = os.ttyname(slave)
            with patch.object(uart, 'DEVICE', device), uart.uart_transport():
                connection = mavutil.mavlink_connection(device, baud=115200, autoreconnect=False)
                try:
                    response = connection.wait_heartbeat(timeout=3)
                    self.assertIsNotNone(response)
                    self.assertEqual((response.get_srcSystem(), response.get_srcComponent()), (1, 1))
                finally:
                    connection.close()
            self.assertFalse(errors, errors)
            self.assertTrue(received)
            self.assertEqual(set(received), {'HEARTBEAT'})
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)

    def test_failed_initial_heartbeat_closes_port(self):
        """При ошибке первой отправки освободить порт и остановить тест."""
        from pymavlink import mavutil

        virtual = SimpleNamespace(mav=SimpleNamespace(heartbeat_send=Mock(side_effect=OSError('tx'))),
                                  close=Mock())
        with patch.object(mavutil, 'mavlink_connection', return_value=virtual), uart.uart_transport():
            with self.assertRaises(OSError):
                mavutil.mavlink_connection('/dev/ttyS4', baud=115200)
        virtual.close.assert_called_once()

    def test_wait_repeats_heartbeat_while_controller_starts(self):
        """Повторять только heartbeat, если первые ответы полётника задержаны."""
        from pymavlink import mavutil

        response = object()
        waiting = Mock(side_effect=[None, None, response])
        virtual = SimpleNamespace(mav=SimpleNamespace(heartbeat_send=Mock()), close=Mock(),
                                  wait_heartbeat=waiting)
        with patch.object(mavutil, 'mavlink_connection', return_value=virtual), uart.uart_transport():
            connection = mavutil.mavlink_connection('/dev/ttyS4', baud=115200)
            self.assertIs(connection.wait_heartbeat(timeout=5), response)
        self.assertEqual(waiting.call_count, 3)
        self.assertEqual(virtual.mav.heartbeat_send.call_count, 4)

    def test_virtual_mavlink_checks_uart_without_control_commands(self):
        """На виртуальном UART получить ответы параметров без ARM и команд моторам."""
        import preflight_scan
        from pymavlink import mavutil
        from pymavlink.dialects.v20 import ardupilotmega as mav

        master, slave = os.openpty()
        stop = threading.Event()
        received, errors = [], []

        class Writer:
            """Передать ответ в виртуальный последовательный порт."""
            def write(self, data):
                return os.write(master, data)

        sender = mav.MAVLink(Writer(), srcSystem=1, srcComponent=1)
        decoder = mav.MAVLink(None)
        decoder.robust_parsing = True

        def controller():
            """Ответить только на запросы разрешённых параметров."""
            while not stop.is_set():
                try:
                    if not select.select([master], [], [], .05)[0]:
                        continue
                    for message in decoder.parse_buffer(os.read(master, 4096)) or []:
                        received.append(message.get_type())
                        if message.get_type() == 'PARAM_REQUEST_READ' and message.param_id in uart.EXPECTED:
                            sender.param_value_send(message.param_id.encode(),
                                                    float(uart.EXPECTED[message.param_id]),
                                                    mav.MAV_PARAM_TYPE_REAL32, 3, 0)
                except (OSError, ValueError, TypeError) as error:
                    if not stop.is_set():
                        errors.append(str(error))
                    return

        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        try:
            device = os.ttyname(slave)
            with patch.object(uart, 'DEVICE', device), \
                 patch.object(preflight_scan, 'temperature', return_value=30), uart.uart_transport():
                connection = mavutil.mavlink_connection(device, baud=115200, autoreconnect=False)
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(uart.verify_uart_params(connection, (1, 1), mavutil), uart.EXPECTED)
                    self.assertEqual(connection.port.baudrate, 57600)
                finally:
                    connection.close()
            self.assertFalse(errors, errors)
            self.assertEqual(received, ['HEARTBEAT'] + ['PARAM_REQUEST_READ'] * 3)
        finally:
            stop.set()
            worker.join(timeout=2)
            os.close(master)
            os.close(slave)

    def test_uart_profile_runs_after_existing_safety_profile(self):
        """Новые проверки дополняют прежний профиль, а не заменяют его."""
        import preflight_scan
        from pymavlink import mavutil

        original = Mock(return_value={'FS_GCS_ENABLE': 5})
        with patch.object(preflight_scan, 'read_profile', original), \
             patch.object(uart, 'verify_uart_params') as verify, uart.uart_transport():
            conn = object()
            self.assertEqual(preflight_scan.read_profile(conn, (1, 1), mavutil),
                             {'FS_GCS_ENABLE': 5})
            original.assert_called_once_with(conn, (1, 1), mavutil)
            verify.assert_called_once_with(conn, (1, 1), mavutil)

    def test_wrong_profile_blocks_complete_test_before_arm(self):
        """Несовпадение профиля полётника не запускает управляющий цикл."""
        import preflight_scan
        import yaw_bench_v2
        from test_check import RUN

        def faulty_scan():
            """Пройти старый профиль и получить отказ новых параметров UART."""
            preflight_scan.read_profile(object(), (1, 1), object())

        indicator = Mock()
        with tempfile.TemporaryDirectory(dir=check.ROOT / 'tmp') as folder:
            path = Path(folder)
            with patch.object(uart, 'FOLDER', path), patch.object(check, 'LOCK', path / 'lock'), \
                 patch.object(check, 'board_model', return_value='Orange Pi 5'), \
                 patch.object(check, 'ProgressIndicator', return_value=indicator), \
                 patch.object(preflight_scan, 'scan', side_effect=faulty_scan), \
                 patch.object(preflight_scan, 'read_profile', return_value={'FS_GCS_ENABLE': 5}), \
                 patch.object(uart, 'verify_uart_params', side_effect=RuntimeError('UART1: неверный протокол')), \
                 patch.object(yaw_bench_v2, 'run_test') as yaw, \
                 patch.object(yaw_bench_v2, 'signal') as signal, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(uart.board_run(RUN, inspect_only=False), 1)
                yaw.assert_not_called()
                signal.assert_called_with('red', 3)
                self.assertIn('неверный протокол', output.getvalue())


if __name__ == '__main__':
    unittest.main()
