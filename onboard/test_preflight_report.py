"""Проверки интерпретации журнала предполётного теста."""

import io
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import preflight_report as report


class ReportTest(unittest.TestCase):
    """Отделить команды и наблюдения от неподтверждённой готовности."""

    def test_completed_run_keeps_real_evidence_separate(self):
        """Показать пропуск моторов, команды, DISARM и подтверждение владельца."""
        log = '''[ЭТАП] {"phase":"diagnostics","run_id":"abc"}
[БК] Температура: 28.7 °C
[Моторы] Отдельные моторные тесты пропущены: результаты получены ранее.
[ЭТАП] ARM.
[Полётник] Ответ ARM/DISARM: 0
[Светофор] ESP32 подтвердила сигнал blue, 1 с; видимость не проверена.
[ВЫХОДЫ] {"влево":{"rc_throttle":1131,"rc_yaw":1475,"outputs":[1197,1157,1155,1160]}}
[Итог] DISARM подтверждён. Выходы не подтверждают вращение моторов.
[Результат] {"commanded_throttle_response":true,"commanded_yaw_response":true,"real_motors_verified":false}
[ЭТАП] {"phase":"waiting","prompt":"Было видно изменение работы моторов на газ и оба поворота?"}
[ЭТАП] {"phase":"complete","flight_ready":false}'''
        data = report.parse(log)
        self.assertEqual(data['temperature'], 28.7)
        self.assertTrue(data['motors_skipped'])
        self.assertEqual(data['arm_ack'], 0)
        self.assertEqual(data['lights'][0]['stage'], 'arm')
        self.assertTrue(data['disarm_confirmed'])
        self.assertEqual(data['outputs'][0]['outputs'], [1197, 1157, 1155, 1160])
        self.assertEqual(data['owner_observation'], 'confirmed')
        self.assertFalse(data['flight_ready'])
        with redirect_stdout(io.StringIO()) as output:
            report.render(data)
        self.assertIn('не измеряют обороты', output.getvalue())
        self.assertIn('не подтверждается', output.getvalue())

    def test_unfinished_run_does_not_invent_confirmation(self):
        """Ожидание владельца и команда ARM не означают завершения и DISARM."""
        log = '''[ЭТАП] ARM.
[Полётник] Ответ ARM/DISARM: 0
[ЭТАП] {"phase":"waiting","prompt":"Было видно изменение работы моторов на газ и оба поворота?"}'''
        data = report.parse(log)
        self.assertEqual(data['phase'], 'waiting')
        self.assertFalse(data['disarm_confirmed'])
        self.assertEqual(data['owner_observation'], 'unknown')
        self.assertFalse(data['flight_ready'])

    def test_corrupt_json_is_not_success(self):
        """Повреждённые записи не создают успешный результат."""
        data = report.parse('[Результат] {ошибка}\n[ЭТАП] {ошибка}')
        self.assertIsNone(data['result'])
        self.assertEqual(data['phase'], 'unknown')

    def test_motor_telemetry_and_owner_observation_are_distinct(self):
        """Команда выходу и наблюдение двигателя записываются отдельно."""
        log = '''[Мотор] Тест 1: 5%, 3 секунды, один мотор.
[Телеметрия] {"motor_test":1,"output_max":[1000,1050,1000,1000],"esc_samples":0}
[Наблюдение] Двигатель 1: правый передний'''
        data = report.parse(log)
        self.assertEqual(data['motor_telemetry'][0]['esc_samples'], 0)
        self.assertEqual(data['observations'], ['Двигатель 1: правый передний'])
        self.assertFalse(data['disarm_confirmed'])

    def test_unrelated_log_is_not_reported_as_a_preflight_run(self):
        """Посторонний журнал не выдаётся за результат теста."""
        with tempfile.TemporaryDirectory(dir=report.ROOT / 'tmp') as folder:
            log = Path(folder) / 'log'
            log.write_text('Другая команда завершена успешно.\n', encoding='utf-8')
            with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO):
                self.assertEqual(report.main([str(log)]), 1)

    def test_pair_comparison_uses_commands_and_rejects_bad_data(self):
        """Сравнивать реальные числовые выходы, не выдавая их за обороты."""
        self.assertEqual(report.pair_delta([1157.5, 1152, 1157.5, 1150]), 1.0)
        self.assertEqual(report.pair_delta([1184, 1150, 1173, 1166]), -13.5)
        self.assertEqual(report.pair_delta([1187, 1155, 1190, 1150]), 4.0)
        self.assertIsNone(report.pair_delta([True, 1, 2, 3]))
        self.assertIsNone(report.pair_delta([1, 2, 3]))

    def test_pilot_report_requires_full_evidence_for_bench_success(self):
        """Положительный код без DISARM и реакции не становится успехом."""
        data = report.parse('[ЭТАП] {"run_id":"abc","phase":"complete"}')
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(data, 0, 'abc')
        self.assertIn('не подтверждён полностью', output.getvalue())
        self.assertIn('Готовность к вылету не подтверждена', output.getvalue())
        self.assertIn('DISARM: не подтверждён', output.getvalue())

    def test_interrupted_run_reports_partial_throttle_evidence(self):
        """Изменение газа не теряется, но прерванный тест не считается успешным."""
        log = '''[ЭТАП] {"run_id":"abc","phase":"arm_throttle_yaw"}
[ВЫХОДЫ] {"минимум":{"outputs":[1000,1000,1000,1000]}}
[ВЫХОДЫ] {"малый газ":{"outputs":[1245,1236,1160,1150]}}
[ОШИБКА] превышен предел
[ЗАЩИТА] Полётник подтвердил DISARM.'''
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(report.parse(log), 137, 'abc')
        self.assertIn('Газ: команды выходам изменились', output.getvalue())
        self.assertIn('общий итог этапа не получен', output.getvalue())
        self.assertIn('Повороты: не подтверждена', output.getvalue())
        self.assertIn('Стендовый тест: не подтверждён полностью', output.getvalue())

    def test_duplicated_warning_is_reported_once(self):
        """Повтор предупреждения в итоговом докладе не дублирует его при разборе."""
        data = report.parse('[Питание] Монитор выключен\n[Питание] Монитор выключен')
        self.assertEqual(data['warnings'], ['[Питание] Монитор выключен'])

    def test_pilot_report_rejects_other_run(self):
        """Старые сведения не выдаются за результат текущего запуска."""
        data = report.parse('[ЭТАП] {"run_id":"old","phase":"complete"}')
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(data, 0, 'new')
        self.assertIn('Журнал этого запуска неполон', output.getvalue())
        self.assertNotIn('Стендовый тест: завершён', output.getvalue())

    def test_pilot_report_does_not_confuse_led_error_with_ack(self):
        """Строка об ошибке светодиода не становится подтверждением ESP32."""
        data = report.parse('[ЭТАП] {"run_id":"abc","phase":"error"}\n'
                            '[Светофор] Ошибка передачи сигнала.')
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(data, 1, 'abc')
        self.assertIn('подтверждений ESP32 не найдено', output.getvalue())

    def test_pilot_report_names_unavailable_systems(self):
        """Непроверенные системы остаются видимы даже при ранней ошибке."""
        data = report.parse('[ЭТАП] {"run_id":"abc","phase":"error"}\n'
                            '[Датчик] гироскоп: нет подтверждения исправности')
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(data, 1, 'abc')
        text = output.getvalue()
        self.assertIn('гироскоп: нет подтверждения исправности', text)
        self.assertIn('компас: нет данных', text)
        self.assertIn('Температура БК: нет данных', text)
        self.assertIn('Состояние мониторинга аккумулятора: нет данных', text)
        self.assertIn('Камера, карта и точность локализации не проверялись', text)

    def test_pilot_distinguishes_stick_feedback_from_motor_output(self):
        """Приём RC-команд и наблюдение владельца не выдают за замер оборотов."""
        log = '''[ЭТАП] {"run_id":"abc","phase":"diagnostics"}
[ЭТАП] ARM.
[Полётник] Ответ ARM/DISARM: 0
[Итог] DISARM подтверждён.
[Результат] {"commanded_throttle_response":true,"commanded_yaw_response":null,"stick_yaw_confirmed":true}
[ЭТАП] {"phase":"waiting","prompt":"Было видно или слышно реакцию моторов на газ и команды стика?"}
[ЭТАП] {"phase":"complete"}'''
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(report.parse(log), 0, 'abc')
        text = output.getvalue()
        self.assertIn('Стендовый тест: завершён', text)
        self.assertIn('команды стика подтверждены по RC_CHANNELS', text)
        self.assertIn('реакция выходов отдельно не оценивалась', text)
        self.assertIn('владелец заметил реакцию на газ и стик', text)
        self.assertIn('не измеряют обороты', text)

    def test_pilot_report_on_recorded_run(self):
        """Все необходимые свидетельства дают стендовый, но не лётный успех."""
        log = '''[ЭТАП] {"run_id":"abc","phase":"diagnostics"}
[Датчик] гироскоп: исправен по SYS_STATUS
[Моторы] Отдельные моторные тесты пропущены: результаты получены ранее.
[ЭТАП] ARM.
[Полётник] Ответ ARM/DISARM: 0
[Итог] DISARM подтверждён.
[Результат] {"commanded_throttle_response":true,"commanded_yaw_response":true}
[ЭТАП] {"phase":"waiting","prompt":"Было видно изменение работы моторов на газ и оба поворота?"}
[ЭТАП] {"phase":"complete"}'''
        with redirect_stdout(io.StringIO()) as output:
            report.render_pilot(report.parse(log), 0, 'abc')
        self.assertIn('Стендовый тест: завершён', output.getvalue())
        self.assertIn('в этом запуске пропущены', output.getvalue())
        self.assertIn('Готовность к вылету не подтверждена', output.getvalue())


if __name__ == '__main__':
    unittest.main()
