"""Проверки единого стендового сценария без настоящих команд полётнику."""

import contextlib
import copy
import hashlib
import io
import json
import multiprocessing
from pathlib import Path
import queue
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import check


RUN = 'a' * 32


def scan_sample():
    """Вернуть учебный снимок исправных обязательных датчиков."""
    mask = sum(bit for _, bit in check.REQUIRED + (('AHRS', 2097152),))
    return {'armed': False, 'temperature': 30.0, 'messages': {
        'SYS_STATUS': {'onboard_control_sensors_present': mask,
                       'onboard_control_sensors_enabled': mask,
                       'onboard_control_sensors_health': mask},
        'RAW_IMU': {'xacc': 0, 'yacc': 0, 'zacc': -1000, 'xgyro': 0, 'ygyro': 0,
                    'zgyro': 0, 'xmag': 100, 'ymag': 80, 'zmag': 340},
        'SCALED_PRESSURE': {'press_abs': 999.0},
        'ATTITUDE': {'roll': 0, 'pitch': 0, 'yaw': 0},
        'SERVO_OUTPUT_RAW': {'servo1_raw': 1000, 'servo2_raw': 1000,
                             'servo3_raw': 1000, 'servo4_raw': 1000},
        'BATT_MONITOR': 0, 'RC_CHANNELS': {'chancount': 0}}, 'status_text': []}


def simulated_cycle(left=True, right=True, disarmed=True):
    """Показать журнал виртуального цикла без подключения к оборудованию."""
    print('[ЭТАП] ARM.')
    print('[Полётник] Ответ ARM/DISARM: 0')
    print('[ЭТАП] минимум.')
    if disarmed:
        print('[Итог] DISARM подтверждён. Выходы не подтверждают вращение моторов.')
    print('[Результат] ' + json.dumps({
        'commanded_throttle_response': True, 'stick_yaw_confirmed': True,
        'motor_delta_left_from_low': [10 if left else 0, 0, 0, 0],
        'motor_delta_right_from_neutral': [0, 10 if right else 0, 0, 0]}))
    return 0


def indicator_server(server, events, stop):
    """Имитировать последовательный приёмник ESP32 на локальном UDP."""
    server.settimeout(.1)
    while not stop.is_set():
        try:
            data, peer = server.recvfrom(128)
        except socket.timeout:
            continue
        events.put(data.decode('ascii'))
        server.sendto(b'OK ' + data, peer)
        if data.startswith(b'msg green'):
            time.sleep(1.0)


class CheckTest(unittest.TestCase):
    """Проверить последовательность, ошибки и честность итогового отчёта."""

    def run_board(self, data, cycle=simulated_cycle, inspect_only=False, indicator_error=None,
                  guard_base=object, indicator_instance=None, slow_scan=False):
        """Исполнить бортовую часть с имитацией датчиков, моторов и светофора."""
        scanner = SimpleNamespace(scan=Mock(return_value=data), temperature=lambda: 30)
        if slow_scan:
            scanner.scan.side_effect = lambda: (time.sleep(.2), data)[1]
        yaw = SimpleNamespace(signal=Mock(), temperature=lambda: 30, BenchGuard=guard_base,
                              run_test=Mock(side_effect=lambda *args: cycle()))
        indicator = indicator_instance or Mock()
        indicator.start.side_effect = lambda: print('[Светофор] ESP32 подтвердила сигнал green, 1 с')
        if indicator_error:
            indicator.start.side_effect = RuntimeError(indicator_error)
        output = io.StringIO()
        with tempfile.TemporaryDirectory(dir=check.ROOT / 'tmp') as folder:
            path = Path(folder)
            with patch.object(check, 'FOLDER', path), patch.object(check, 'LOCK', path / 'board.lock'), \
                 patch.object(check, 'board_model', return_value='Orange Pi 5'), \
                 patch.object(check, 'video_devices', return_value=[]), \
                 patch.object(check, 'ProgressIndicator', return_value=indicator), \
                 patch.dict(sys.modules, {'preflight_scan': scanner, 'yaw_bench_v2': yaw}), \
                 contextlib.redirect_stdout(output):
                rc = check.board_run(RUN, inspect_only)
        return rc, output.getvalue(), scanner, yaw

    def test_one_cycle_does_not_wait_for_motor_observations(self):
        """Запускать один общий цикл и сразу выдавать его результат."""
        rc, output, scanner, yaw = self.run_board(scan_sample())
        self.assertEqual(rc, 0)
        scanner.scan.assert_called_once()
        yaw.run_test.assert_called_once_with(False, True)
        self.assertIn('Отдельные моторные тесты пропущены', output)
        self.assertNotIn('Какой двигатель вращался', output)
        rendered = io.StringIO()
        with contextlib.redirect_stdout(rendered):
            self.assertTrue(check.render_report(output, rc, RUN))
        self.assertIn('Стендовый тест: пройден', rendered.getvalue())
        self.assertIn('Готовность к вылету не подтверждена', rendered.getvalue())

    def test_failed_sensor_blocks_arm_but_reports_other_sensors(self):
        """При неисправном компасе показать остальные датчики и не запускать ARM."""
        data = copy.deepcopy(scan_sample())
        data['messages']['SYS_STATUS']['onboard_control_sensors_health'] &= ~4
        rc, output, _, yaw = self.run_board(data)
        self.assertEqual(rc, 1)
        yaw.run_test.assert_not_called()
        self.assertIn('компас: ошибка по SYS_STATUS', output)
        self.assertIn('барометр: исправен по SYS_STATUS', output)
        self.assertIn('"phase": "error"', output)
        yaw.signal.assert_called_with('red', 3)

    def test_inspection_never_arms(self):
        """Диагностика подключения не вызывает управляющий цикл."""
        rc, output, _, yaw = self.run_board(scan_sample(), inspect_only=True)
        self.assertEqual(rc, 0)
        yaw.run_test.assert_not_called()
        yaw.signal.assert_not_called()
        self.assertIn('"phase": "inspected"', output)

    def test_missing_pressure_reading_blocks_arm(self):
        """Одного зелёного флага датчика без показания давления недостаточно."""
        data = scan_sample()
        data['messages']['SCALED_PRESSURE'] = {}
        rc, output, _, yaw = self.run_board(data)
        self.assertEqual(rc, 1)
        self.assertIn('нет полных свежих данных SCALED_PRESSURE', output)
        yaw.run_test.assert_not_called()

    def test_slow_scan_times_out_before_arm(self):
        """Затянувшийся опрос не держит тест бесконечно и не запускает ARM."""
        with patch.object(check, 'MAX_SECONDS', .05):
            rc, output, _, yaw = self.run_board(scan_sample(), slow_scan=True)
        self.assertEqual(rc, 1)
        self.assertIn('время теста превысило', output)
        yaw.run_test.assert_not_called()
        yaw.signal.assert_called_with('red', 3)

    def test_failed_indicator_blocks_arm_and_requests_red(self):
        """При отказе световой индикации показать датчики и не начинать ARM."""
        rc, output, scanner, yaw = self.run_board(scan_sample(), indicator_error='нет ответа')
        self.assertEqual(rc, 1)
        scanner.scan.assert_called_once()
        yaw.run_test.assert_not_called()
        yaw.signal.assert_called_with('red', 3)
        self.assertIn('компас: исправен по SYS_STATUS', output)

    def test_no_change_on_one_side_is_not_a_pass(self):
        """Принятого стика недостаточно, если команды выходам не изменились."""
        rc, output, _, _ = self.run_board(scan_sample(), lambda: simulated_cycle(right=False))
        rendered = io.StringIO()
        with contextlib.redirect_stdout(rendered):
            passed = check.render_report(output, rc, RUN)
        self.assertFalse(passed)
        self.assertIn('при правом — не подтверждено', rendered.getvalue())

    def test_missing_stick_response_signals_red(self):
        """При неподтверждённом отклике завершить проверку красным."""
        rc, output, _, yaw = self.run_board(scan_sample(), lambda: simulated_cycle(right=False))
        self.assertEqual(rc, 1)
        self.assertIn('изменение выходов на правый стик не подтверждено', output)
        yaw.signal.assert_called_with('red', 3)

    def test_abort_stops_green_before_calling_guard(self):
        """При аварии сначала запретить зелёные импульсы и вызвать защитника."""
        events = []
        indicator = Mock()
        indicator.request_stop.side_effect = lambda: events.append('stop green')

        class FakeGuard:
            """Зафиксировать вызов реального пути аварийной остановки."""
            def abort(self):
                events.append('guard abort')

        def faulty_cycle():
            """Вызвать путь отказа управляющего цикла."""
            sys.modules['yaw_bench_v2'].BenchGuard().abort()
            raise RuntimeError('учебный отказ')

        rc, output, _, _ = self.run_board(scan_sample(), faulty_cycle,
                                          guard_base=FakeGuard, indicator_instance=indicator)
        self.assertEqual(rc, 1)
        self.assertEqual(events, ['stop green', 'guard abort'])
        self.assertIn('учебный отказ', output)

    def test_missing_disarm_is_never_reported_as_success(self):
        """При отсутствии подтверждения DISARM потребовать отключить питание."""
        rc, output, _, _ = self.run_board(scan_sample(), lambda: simulated_cycle(disarmed=False))
        rendered = io.StringIO()
        with contextlib.redirect_stdout(rendered):
            passed = check.render_report(output, rc, RUN)
        self.assertFalse(passed)
        self.assertIn('DISARM] не подтверждён', rendered.getvalue())
        self.assertIn('Отключи аккумулятор', rendered.getvalue())

    def test_foreign_run_is_not_accepted(self):
        """Журнал другого запуска не может подтвердить успех текущего."""
        rc, output, _, _ = self.run_board(scan_sample())
        rendered = io.StringIO()
        with contextlib.redirect_stdout(rendered):
            self.assertFalse(check.render_report(output, rc, 'b' * 32))
        self.assertNotIn('[ARM] подтверждён', rendered.getvalue())
        self.assertIn('Журнал текущего запуска не подтверждён', rendered.getvalue())

    def test_missing_green_ack_does_not_count_as_success(self):
        """Без подтверждения зелёной индикации успех не объявляется."""
        rc, output, _, _ = self.run_board(scan_sample())
        output = output.replace('ESP32 подтвердила сигнал green', 'ответ индикатора неизвестен')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(check.render_report(output, rc, RUN))

    def test_optional_radio_and_gps_do_not_block_bench(self):
        """Отсутствие пульта и GPS не создаёт фиктивную ошибку стенда."""
        rc, output, _, yaw = self.run_board(scan_sample())
        self.assertEqual(rc, 0)
        self.assertIn('GPS: не обнаружен', output)
        self.assertIn('Активных каналов: 0', output)
        self.assertIn('Монитор аккумулятора отключён', output)
        yaw.run_test.assert_called_once()

    def test_existing_verified_board_copy_is_reused(self):
        """Совпавшая отдельная копия не перезаписывается и не затрагивает старый тест."""
        expected = {name: hashlib.sha256((check.ROOT / 'onboard' / name).read_bytes()).hexdigest()
                    for name in check.FILES}
        with patch.object(check, 'ssh', return_value=json.dumps(expected)), \
             patch.object(check.subprocess, 'run') as transfer, \
             contextlib.redirect_stdout(io.StringIO()):
            folder = check.deploy('test-host')
        transfer.assert_not_called()
        self.assertIn('/tmp/check/app-', folder)
        self.assertNotIn('/tmp/preflight/app', folder)

    def test_delayed_guard_disarm_is_included_in_report(self):
        """После завершения процесса дождаться позднего DISARM защитника."""
        first = '[ЭТАП] ' + json.dumps({'run_id': RUN, 'phase': 'arm_throttle_yaw'}) + '\n[ЭТАП] ARM.\n'
        events = [{'text': first, 'offset': 1, 'state': {'run_id': RUN}, 'rc': 137},
                  {'text': '[ЗАЩИТА] Полётник подтвердил DISARM.\n', 'offset': 2,
                   'state': {'run_id': RUN}, 'rc': 137}]
        output = io.StringIO()
        with patch.object(check, 'poll', side_effect=events), patch.object(check.time, 'sleep'), \
             contextlib.redirect_stdout(output):
            self.assertEqual(check.watch('test-host', RUN), 1)
        self.assertIn('[DISARM] подтверждён', output.getvalue())
        self.assertNotIn('[ОПАСНО] Отключи аккумулятор', output.getvalue())


class IndicatorTest(unittest.TestCase):
    """Проверить очередность зелёного и красного на имитации ESP32."""

    def setUp(self):
        """Запустить локальный UDP-приёмник с односекундными импульсами."""
        self.server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.server.bind(('127.0.0.1', 0))
        self.address = self.server.getsockname()
        self.events = multiprocessing.Queue()
        self.stop_event = multiprocessing.Event()
        self.process = multiprocessing.Process(target=indicator_server,
                                               args=(self.server, self.events, self.stop_event))
        self.process.start()
        self.address_patch = patch.object(check, 'INDICATOR', self.address)
        self.address_patch.start()
        self.indicator = check.ProgressIndicator()

    def tearDown(self):
        """Остановить только процессы и сокеты имитации."""
        self.indicator.stop()
        self.address_patch.stop()
        self.stop_event.set()
        self.process.join(3)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(2)
        self.server.close()
        self.events.close()

    def test_green_repeats_and_red_is_not_followed_by_green(self):
        """После остановки зелёного красный не должен оказаться перед ним в очереди."""
        self.indicator.start()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            self.indicator.beat()
            time.sleep(.1)
        self.indicator.stop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.settimeout(2.0)
            sender.sendto(b'msg red 1 3', self.address)
            self.assertEqual(sender.recvfrom(128)[0], b'OK msg red 1 3')
        time.sleep(1.2)
        events = []
        while True:
            try:
                events.append(self.events.get_nowait())
            except queue.Empty:
                break
        self.assertGreaterEqual(events.count('msg green 1 3'), 2)
        self.assertEqual(events[-1], 'msg red 1 3')

    def test_green_stops_when_test_cycle_stalls(self):
        """Без признаков работы основного цикла зелёный не продолжает мигать."""
        self.indicator.start()
        time.sleep(2.5)
        with self.assertRaises(RuntimeError):
            self.indicator.beat(force=True)


if __name__ == '__main__':
    unittest.main()
