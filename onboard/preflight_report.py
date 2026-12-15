#!/usr/bin/env python3
"""Разобрать журнал предполётного теста без команд оборудованию."""

import argparse
import json
import math
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG = ROOT / 'logs' / 'latest.log'
ANSI = re.compile(r'\x1b\[[0-9;]*m')


def parse(text):
    """Выделить подтверждённые события, команды выходам и незавершённые шаги."""
    report = {'run_id': None, 'phase': 'unknown', 'temperature': None,
              'sensors': [], 'warnings': [], 'lights': [], 'motors_skipped': False,
              'motor_tests': [], 'motor_telemetry': [], 'observations': [],
              'arm_ack': None, 'disarm_confirmed': False,
              'outputs': [], 'result': None, 'owner_observation': 'unknown',
              'flight_ready': False, 'errors': []}
    current = None
    asked_observation = False
    for raw in text.splitlines():
        line = ANSI.sub('', raw).strip()
        marker = line.find('[ЭТАП] {')
        if marker >= 0:
            try:
                event = json.loads(line[marker + len('[ЭТАП] '):])
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            report['run_id'] = event.get('run_id') or report['run_id']
            report['phase'] = event.get('phase', report['phase'])
            prompt = str(event.get('prompt', ''))
            if event.get('phase') == 'waiting' and ('моторов на газ' in prompt or 'моторов при проверке газа' in prompt
                                                     or 'моторов на газ и команды стика' in prompt):
                asked_observation = True
            if event.get('phase') == 'complete' and asked_observation:
                report['owner_observation'] = 'confirmed'
            if event.get('phase') == 'error' and event.get('error'):
                report['errors'].append(str(event['error']))
            continue
        if line.startswith('[БК] Температура:'):
            match = re.search(r'(-?\d+(?:\.\d+)?)\s*°C', line)
            if match:
                report['temperature'] = float(match.group(1))
        elif line.startswith('[Датчик]'):
            report['sensors'].append(line[len('[Датчик]'):].strip())
        elif line.startswith('[Светофор]'):
            report['lights'].append({'stage': current or report['phase'],
                                     'detail': line[len('[Светофор]'):].strip()})
        elif line.startswith(('[Питание]', '[Навигация]', '[ВНИМАНИЕ]')):
            if line not in report['warnings']:
                report['warnings'].append(line)
        elif 'Отдельные моторные тесты пропущены' in line:
            report['motors_skipped'] = True
        elif line.startswith('[Мотор] Тест '):
            report['motor_tests'].append(line)
        elif line.startswith('[Телеметрия] {'):
            try:
                telemetry = json.loads(line[len('[Телеметрия] '):])
                if isinstance(telemetry, dict):
                    report['motor_telemetry'].append(telemetry)
            except json.JSONDecodeError:
                pass
        elif line.startswith('[Наблюдение]'):
            report['observations'].append(line[len('[Наблюдение]'):].strip())
        elif line.startswith('[ЭТАП] ') and not line.startswith('[ЭТАП] {'):
            current = line[len('[ЭТАП] '):].strip().rstrip('.').lower()
        elif line.startswith('[Полётник] Ответ ARM/DISARM:') and current == 'arm':
            try:
                report['arm_ack'] = int(line.rsplit(':', 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith('[ВЫХОДЫ] '):
            try:
                stages = json.loads(line[len('[ВЫХОДЫ] '):])
                if isinstance(stages, dict):
                    for label, detail in stages.items():
                        if isinstance(detail, dict):
                            report['outputs'].append({'stage': label, **detail})
            except json.JSONDecodeError:
                pass
        elif '[Итог] DISARM подтверждён.' in line or '[ЗАЩИТА] Полётник подтвердил DISARM.' in line:
            report['disarm_confirmed'] = True
        elif line.startswith('[Результат] '):
            try:
                result = json.loads(line[len('[Результат] '):])
                if isinstance(result, dict):
                    report['result'] = result
            except json.JSONDecodeError:
                pass
        elif line.startswith('[ОШИБКА]'):
            report['errors'].append(line[len('[ОШИБКА]'):].strip())
    return report


def pair_delta(values):
    """Вычислить разность диагональных пар команд выходам, а не оборотов."""
    if (not isinstance(values, list) or len(values) != 4 or
            any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                for v in values)):
        return None
    return (values[1] + values[2] - values[0] - values[3]) / 2


def partial_throttle_change(report):
    """Определить изменение команд по доступным этапам прерванного теста."""
    outputs = {stage.get('stage'): stage.get('outputs') for stage in report['outputs']}
    minimum, throttle = outputs.get('минимум'), outputs.get('малый газ')
    if pair_delta(minimum) is None or pair_delta(throttle) is None:
        return False
    return sum(throttle) / 4 - sum(minimum) / 4 > 5


def render(report):
    """Показать данные последовательно и обозначить пределы телеметрии."""
    print(f"[Прогон] {report['run_id'] or 'номер не найден'}; состояние: {report['phase']}")
    if report['temperature'] is not None:
        print(f"[БК] Температура Orange: {report['temperature']:.1f} °C")
    for sensor in report['sensors']:
        print('[Датчик] ' + sensor)
    for warning in report['warnings']:
        print(warning)
    if report['lights']:
        for signal in report['lights']:
            print(f"[Светофор] {signal['stage']}: {signal['detail']}")
    else:
        print('[Светофор] Подтверждения сигналов в этом журнале не записаны.')
    if report['motors_skipped']:
        print('[Моторы] Отдельные тесты в этом запуске пропущены; прежние результаты не перепроверены.')
    else:
        for item in report['motor_tests']:
            print(item)
        for sample in report['motor_telemetry']:
            print(f"[Мотор] Тест {sample.get('motor_test')}: команды выходам до {sample.get('output_max')}; "
                  f"сообщений ESC: {sample.get('esc_samples', 'нет данных')}")
        for observation in report['observations']:
            if observation.startswith('Двигатель '):
                print('[Наблюдение] ' + observation)
        if not report['motor_tests']:
            print('[Моторы] Отдельные моторные тесты в журнале не найдены.')
    if report['arm_ack'] is not None:
        print(f"[ARM] Ответ на команду: {report['arm_ack']} (0 — принята).")
    else:
        print('[ARM] Подтверждение команды в журнале не найдено.')
    for stage in report['outputs']:
        print(f"[Выходы] {stage.get('stage')}: газ={stage.get('rc_throttle')}, "
              f"поворот={stage.get('rc_yaw')}, команды моторам={stage.get('outputs')}")
    stages = {stage.get('stage'): pair_delta(stage.get('outputs')) for stage in report['outputs']}
    if all(stages.get(name) is not None for name in ('малый газ', 'влево', 'вправо')):
        print('[Сравнение] Для проверяемой конфигурации BF-X разность диагональных пар выходов: '
              f"газ {stages['малый газ']:+.1f}; влево {stages['влево']:+.1f}; "
              f"вправо {stages['вправо']:+.1f}. Это команды, а не обороты.")
    print('[DISARM] ' + ('подтверждён полётником.' if report['disarm_confirmed'] else 'не подтверждён журналом.'))
    if report['result'] is not None:
        def result_text(value):
            """Различить подтверждённую реакцию, отказ и отсутствие данных."""
            return 'подтверждена' if value is True else ('не подтверждена' if value is False else 'нет данных')
        print('[Реакция] По командам выходам: газ — ' +
              result_text(report['result'].get('commanded_throttle_response')) + ', повороты — ' +
              result_text(report['result'].get('commanded_yaw_response')) + '.')
        print('[Обороты] Команды выходам сами по себе не измеряют обороты двигателей.')
        maximum = report['result'].get('orange_max_temperature_c')
        if isinstance(maximum, (int, float)):
            print(f'[БК] Максимальная температура во время ARM и поворотов: {maximum:.1f} °C.')
    if report['owner_observation'] == 'confirmed':
        print('[Наблюдение] Владелец подтвердил изменение работы моторов.')
    for error in report['errors']:
        print('[ОШИБКА] ' + error)
    print('[Полёт] Готовность к полёту этим отчётом не подтверждается.')


def render_pilot(report, exit_code, expected_run):
    """Кратко доложить только то, что подтверждено журналом данного запуска."""
    print('\n[ДОКЛАД ПИЛОТА]')
    if report['run_id'] != expected_run:
        print('Журнал этого запуска неполон; результаты не подтверждены.')
        print('Готовность к вылету не подтверждена.')
        return
    result = report['result'] if isinstance(report['result'], dict) else {}
    stick_confirmed = result.get('stick_yaw_confirmed') is True
    passed = (exit_code == 0 and report['phase'] == 'complete' and
              report['arm_ack'] == 0 and report['disarm_confirmed'] and
              result.get('commanded_throttle_response') is True and
              (stick_confirmed or result.get('commanded_yaw_response') is True) and
              report['owner_observation'] == 'confirmed' and not report['errors'])
    print('Стендовый тест: ' + ('завершён.' if passed else 'не подтверждён полностью; проверь журнал.'))
    temperature = report['temperature']
    print('Температура БК: ' + (f'{temperature:.1f} °C.' if temperature is not None else 'нет данных.'))
    print('Датчики по самопроверке полётника:')
    readings = {}
    for sensor in report['sensors']:
        if ': ' in sensor:
            name, state = sensor.split(': ', 1)
            readings[name] = state
    for name in ('гироскоп', 'акселерометр', 'компас', 'барометр', 'PreArm',
                 'AHRS', 'GPS', 'оптический поток', 'дальномер', 'датчики препятствий'):
        print(f"  {name}: {readings.get(name, 'нет данных')}")
    print('Это самооценка полётника, а не проверка точности калибровки.')
    print('ARM: ' + ('команда принята.' if report['arm_ack'] == 0 else 'нет подтверждения принятия.'))
    for label, key in (('Газ', 'commanded_throttle_response'), ('Повороты', 'commanded_yaw_response')):
        if label == 'Повороты' and stick_confirmed:
            detail = 'команды стика подтверждены по RC_CHANNELS; реакция выходов отдельно не оценивалась.'
        elif result.get(key) is True:
            detail = 'реакция выходов подтверждена.'
        elif label == 'Газ' and partial_throttle_change(report):
            detail = 'команды выходам изменились; общий итог этапа не получен.'
        else:
            detail = 'не подтверждена.'
        print(label + ': ' + detail)
    if report['owner_observation'] == 'confirmed':
        observation = ('владелец заметил реакцию на газ и стик.' if stick_confirmed
                       else 'владелец подтвердил газ и оба поворота.')
    else:
        observation = 'нет подтверждения владельца.'
    print('Наблюдение моторов: ' + observation)
    print('DISARM: ' + ('подтверждён.' if report['disarm_confirmed'] else 'не подтверждён!'))
    if report['motors_skipped']:
        print('Отдельные проверки моторов в этом запуске пропущены.')
    else:
        print(f"Отдельные проверки моторов: записано наблюдений {sum(x.startswith('Двигатель ') for x in report['observations'])} из 4.")
    for warning in report['warnings']:
        print(warning)
    if not any(warning.startswith('[Питание]') for warning in report['warnings']):
        print('[Питание] Состояние мониторинга аккумулятора: нет данных.')
    if not any(warning.startswith('[Навигация]') for warning in report['warnings']):
        print('[Навигация] Камера, карта и точность локализации не проверялись.')
    lights_confirmed = any('ESP32 подтвердила сигнал' in item['detail'] for item in report['lights'])
    print('Светофор: ' + ('ответы ESP32 есть; видимость отдельно не подтверждена.'
          if lights_confirmed else 'подтверждений ESP32 не найдено в журнале.'))
    for error in report['errors']:
        print('Ошибка: ' + error)
    print('Команды выходам не измеряют обороты и не подтверждают точность калибровки.')
    print('Установка, калибровка и полётные отказы этим тестом полностью не проверены.')
    print('Готовность к вылету не подтверждена: полная проверка ещё не реализована.')


def main(argv=None):
    """Прочитать существующий журнал и вывести отчёт либо ошибку чтения."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log', nargs='?', type=Path, default=DEFAULT_LOG)
    parser.add_argument('--json', action='store_true', help='вывести структурированные данные')
    args = parser.parse_args(argv)
    try:
        report = parse(args.log.read_text(encoding='utf-8'))
        if not report['run_id']:
            raise ValueError('в файле нет журнала бортового предполётного теста')
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            render(report)
        return 0
    except (OSError, UnicodeError, ValueError) as error:
        print(f'[ОШИБКА] Не удалось прочитать журнал: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
