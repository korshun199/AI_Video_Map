"""Проверки запрета ложной готовности в предполётном отчёте."""

import copy
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import preflight
from test_pilot import sample


class PreflightTest(unittest.TestCase):
    """Проверить реальные состояния, индикацию и отсутствие допуска."""

    def test_sensors_not_equivalent_to_complete_preflight(self):
        """Даже исправные датчики не подтверждают невыполненные моторы и навигацию."""
        checks = preflight.assess(sample())
        self.assertEqual(checks['gyro']['state'], 'ok')
        for key in ('camera', 'navigation', 'battery', 'arm', 'throttle', 'yaw_left', 'yaw_right', 'motor_1'):
            self.assertEqual(checks[key]['state'], 'pending')

    def test_fault_and_unknown_are_distinct(self):
        """Неисправный датчик и отсутствие подтверждения различаются."""
        data = copy.deepcopy(sample())
        data['messages']['SYS_STATUS']['onboard_control_sensors_health'] &= ~1
        data['messages']['SYS_STATUS']['onboard_control_sensors_present'] &= ~2
        checks = preflight.assess(data)
        self.assertEqual(checks['gyro']['state'], 'fault')
        self.assertEqual(checks['accel']['state'], 'pending')

    def test_incomplete_report_is_not_permission(self):
        """Даже успешное чтение датчиков не создаёт разрешение и зелёный сигнал."""
        with patch.object(preflight.preflight_link, 'fetch', return_value=sample()), \
             patch.object(preflight, 'signal', return_value=True) as signal, \
             patch.object(preflight, 'save') as save, redirect_stdout(io.StringIO()):
            self.assertEqual(preflight.main([]), 1)
            report = save.call_args.args[0]
            self.assertFalse(report['ready_for_mission_recording'])
            self.assertFalse(report['flight_authorized'])
            self.assertEqual([x.args[0] for x in signal.call_args_list], ['blue', 'yellow', 'yellow'])

    def test_connection_error_sets_red_and_no_permission(self):
        """Потеря связи фиксируется как ошибка, а не как успешный запуск."""
        with patch.object(preflight.preflight_link, 'fetch', side_effect=RuntimeError('нет связи')), \
             patch.object(preflight, 'signal', return_value=True) as signal, \
             patch.object(preflight, 'save') as save, redirect_stdout(io.StringIO()):
            self.assertEqual(preflight.main([]), 1)
            self.assertEqual(save.call_args.args[0]['checks']['connection']['state'], 'fault')
            self.assertEqual([x.args[0] for x in signal.call_args_list], ['blue', 'red'])

    def test_no_actuator_commands_in_diagnostic(self):
        """Отчёт запускает только опрос; модулей теста моторов он не вызывает."""
        with patch.object(preflight.preflight_link, 'fetch', return_value=sample()) as fetch, \
             patch.object(preflight, 'signal', return_value=True), patch.object(preflight, 'save'), \
             redirect_stdout(io.StringIO()):
            preflight.main([])
            fetch.assert_called_once_with()

    def test_bench_stops_when_motor_observation_repeats(self):
        """После неоднозначного наблюдения следующий мотор не запускается."""
        report = {'checks': preflight.assess(sample()), 'signals': []}
        with patch.object(preflight.sys.stdin, 'isatty', return_value=True), \
             patch('builtins.input', side_effect=['готово', 'правый передний', 'правый передний']), \
             patch.object(preflight, 'signal', return_value=True), \
             patch.object(preflight.yaw_start, 'start', return_value=0) as yaw, \
             patch.object(preflight.motor_start, 'start', return_value=0) as motor, \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                preflight.bench(report)
            yaw.assert_not_called()
            self.assertEqual([call.args for call in motor.call_args_list], [(True, 1), (True, 2)])
            self.assertEqual(report['checks']['motor_1']['state'], 'ok')
            self.assertEqual(report['checks']['motor_2']['state'], 'pending')

    def test_bench_requires_owner_observation_for_all_four(self):
        """Сначала моторы, затем выходы поворотов без силового аккумулятора."""
        report = {'checks': preflight.assess(sample()), 'signals': []}
        answers = ['готово', 'правый передний', 'правый задний',
                   'левый задний', 'левый передний', 'готово']
        with patch.object(preflight.sys.stdin, 'isatty', return_value=True), \
             patch('builtins.input', side_effect=answers), \
             patch.object(preflight, 'signal', return_value=True), \
             patch.object(preflight.yaw_start, 'start', return_value=0) as yaw, \
             patch.object(preflight.motor_start, 'start', return_value=0) as motor, \
             redirect_stdout(io.StringIO()):
            preflight.bench(report)
        self.assertEqual([call.args for call in motor.call_args_list], [(True, n) for n in range(1, 5)])
        self.assertTrue(all(report['checks'][f'motor_{n}']['state'] == 'ok' for n in range(1, 5)))
        yaw.assert_called_once_with()
        self.assertEqual(report['checks']['yaw_output_left']['state'], 'ok')
        self.assertEqual(report['checks']['throttle_output']['state'], 'ok')
        self.assertEqual(report['checks']['yaw_left']['state'], 'pending')
        self.assertEqual(report['checks']['throttle']['state'], 'pending')
        self.assertEqual(report['checks']['yaw_neutral']['state'], 'pending')
        self.assertEqual(len(report['signals']), 10)

    def test_bench_does_not_arm_if_warning_light_is_unavailable(self):
        """Отказ светофора блокирует команды ARM и двигателям."""
        report = {'checks': preflight.assess(sample()),
                  'signals': [{'event': 'diagnostics_start', 'color': 'blue', 'ack': False}]}
        with patch.object(preflight.yaw_start, 'start') as yaw, \
             patch.object(preflight.motor_start, 'start') as motor:
            with self.assertRaises(RuntimeError):
                preflight.bench(report)
            yaw.assert_not_called()
            motor.assert_not_called()


if __name__ == '__main__':
    unittest.main()
