"""Проверки различения ошибки и неподтверждённой готовности Маши-пилота."""

import copy
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import pilot


def sample():
    """Создать пример только что полученной исправной телеметрии."""
    sensor_mask = 268435471  # Четыре основных датчика и статус pre-arm.
    return {'ok': True, 'temperature': 25.0, 'armed': False, 'status_text': [],
            'messages': {'SYS_STATUS': {'onboard_control_sensors_present': sensor_mask,
                                         'onboard_control_sensors_enabled': sensor_mask,
                                         'onboard_control_sensors_health': sensor_mask},
                         'RAW_IMU': {}, 'SCALED_PRESSURE': {}, 'ATTITUDE': {},
                         'RC_CHANNELS': {'chancount': 8}, 'BATT_MONITOR': 1}}


class PilotTest(unittest.TestCase):
    """Проверить случаи, которые могут неверно включить сигнал готовности."""

    def report(self, data):
        """Скрыть тестовый вывод и вернуть цвет результата."""
        with redirect_stdout(io.StringIO()):
            return pilot.report(data)

    def test_partial_never_green(self):
        """Даже исправные датчики не подтверждают всю готовность к полёту."""
        self.assertEqual(self.report(sample()), 'yellow')

    def test_unhealthy_sensor_is_red(self):
        """Отказ включённого датчика отмечается красным."""
        data = sample()
        data['messages']['SYS_STATUS']['onboard_control_sensors_health'] &= ~1
        self.assertEqual(self.report(data), 'red')

    def test_prearm_failure_is_red(self):
        """Непройденная проверка перед ARM не становится готовностью."""
        data = sample()
        data['messages']['SYS_STATUS']['onboard_control_sensors_health'] &= ~268435456
        self.assertEqual(self.report(data), 'red')

    def test_missing_status_is_unknown(self):
        """Отсутствие SYS_STATUS не считается исправностью датчиков."""
        data = sample()
        del data['messages']['SYS_STATUS']
        self.assertEqual(self.report(data), 'yellow')

    def test_optional_gps_is_not_required(self):
        """Неисправный GPS не запрещает без-GPS проект только из-за GPS."""
        data = sample()
        status = data['messages']['SYS_STATUS']
        status['onboard_control_sensors_present'] |= 32
        status['onboard_control_sensors_enabled'] |= 32
        self.assertEqual(self.report(data), 'yellow')

    def test_failed_signal_is_not_success(self):
        """Неуспешная отправка сигнала не выдаётся за успешный запуск."""
        with patch.object(pilot, 'fetch', return_value=copy.deepcopy(sample())), \
             patch.object(pilot, 'signal_result', return_value=False), redirect_stdout(io.StringIO()):
            self.assertEqual(pilot.main(), 1)

    def test_failed_connection_signals_red(self):
        """Потеря доступа к БК сообщает об ошибке и запрашивает красный сигнал."""
        with patch.object(pilot, 'fetch', side_effect=RuntimeError('нет связи')), \
             patch.object(pilot, 'signal_result', return_value=True) as signal, redirect_stdout(io.StringIO()):
            self.assertEqual(pilot.main(), 1)
            signal.assert_called_once_with('red')


if __name__ == '__main__':
    unittest.main()
