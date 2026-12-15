"""Проверки последовательности бортового предполётного теста."""

import copy
import io
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
import unittest
from unittest.mock import patch

import preflight_board as board
from test_pilot import sample


class BoardTest(unittest.TestCase):
    """Проверить остановку на ошибках и порядок независимых этапов."""

    def test_sensors_require_fresh_telemetry(self):
        """Отсутствие свежих выходов останавливает проверку до ARM."""
        data = copy.deepcopy(sample())
        data['messages'].pop('SERVO_OUTPUT_RAW', None)
        with self.assertRaises(RuntimeError):
            board.verify_sensors(data)

    def test_complete_order_and_observations(self):
        """Четыре мотора и наблюдения предшествуют общему ARM и поворотам."""
        events = []
        data = copy.deepcopy(sample())
        for name in ('RAW_IMU', 'SCALED_PRESSURE', 'ATTITUDE', 'SERVO_OUTPUT_RAW'):
            data['messages'][name] = {}
        base = board.Path(__file__).resolve().parent.parent / 'tmp'
        with tempfile.TemporaryDirectory(dir=base) as temp:
            folder = Path(temp)
            with patch.object(board, 'FOLDER', folder), patch.object(board, 'STATUS', folder / 'status'), \
                 patch.object(board, 'ANSWER', folder / 'answer'), patch.object(board, 'LOCK', folder / 'lock'), \
                 patch.object(board.preflight_scan, 'scan', return_value=data), \
                 patch.object(board.yaw_bench, 'signal', side_effect=lambda *a: events.append(('light', *a))), \
                 patch.object(board.motor_bench, 'run_test', side_effect=lambda *a: events.append(('motor', a[2])) or 0), \
                 patch.object(board.yaw_bench, 'run_test', side_effect=lambda *a: events.append(('yaw', *a)) or 0), \
                 patch.object(board, 'ask', side_effect=lambda prompt, accepted: events.append(('observation', prompt)) or next(iter(accepted))), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(board.run(), 0)
        stages = [event for event in events if event[0] in ('motor', 'yaw', 'observation')]
        self.assertEqual([x[1] for x in stages if x[0] == 'motor'], [1, 2, 3, 4])
        self.assertEqual([x[0] for x in stages],
                         ['motor', 'observation'] * 4 + ['yaw', 'observation'])
        self.assertIn(('yaw', False, True), stages)
        self.assertEqual(events[-1], ('light', 'yellow', 5))

    def test_bad_sensor_never_starts_motor(self):
        """При ошибке датчика не посылать моторных команд."""
        data = copy.deepcopy(sample())
        data['messages']['SYS_STATUS']['onboard_control_sensors_health'] &= ~1
        base = board.Path(__file__).resolve().parent.parent / 'tmp'
        with tempfile.TemporaryDirectory(dir=base) as temp:
            folder = Path(temp)
            with patch.object(board, 'FOLDER', folder), patch.object(board, 'STATUS', folder / 'status'), \
                 patch.object(board, 'LOCK', folder / 'lock'), \
                 patch.object(board.preflight_scan, 'scan', return_value=data), \
                 patch.object(board.yaw_bench, 'signal'), patch.object(board.motor_bench, 'run_test') as motor, \
                 redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    board.run()
                motor.assert_not_called()

    def test_after_motors_does_not_repeat_motor_tests(self):
        """После предыдущих наблюдений перейти к ARM без повторных тестов моторов."""
        data = copy.deepcopy(sample())
        data['messages']['SERVO_OUTPUT_RAW'] = {}
        base = board.Path(__file__).resolve().parent.parent / 'tmp'
        with tempfile.TemporaryDirectory(dir=base) as temp:
            folder = Path(temp)
            with patch.object(board, 'FOLDER', folder), patch.object(board, 'STATUS', folder / 'status'), \
                 patch.object(board, 'LOCK', folder / 'lock'), \
                 patch.object(board.preflight_scan, 'scan', return_value=data), \
                 patch.object(board.yaw_bench, 'signal'), patch.object(board.motor_bench, 'run_test') as motor, \
                 patch.object(board.yaw_bench, 'run_test', return_value=0) as yaw, \
                 patch.object(board, 'ask', return_value='да'), redirect_stdout(io.StringIO()):
                self.assertEqual(board.run(after_motors=True), 0)
                motor.assert_not_called()
                yaw.assert_called_once_with(False, True)


if __name__ == '__main__':
    unittest.main()
