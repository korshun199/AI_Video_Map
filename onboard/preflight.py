#!/usr/bin/env python3
"""Подготовительный предполётный отчёт: диагностика без команд моторам."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
import sys

import preflight_link
import motor_start
import yaw_start
from esp_led import run_message

ROOT = Path(__file__).resolve().parent.parent
RESULT = ROOT / 'tmp' / 'preflight' / 'latest.json'
SENSORS = {'gyro': ('Гироскоп', 1), 'accel': ('Акселерометр', 2),
           'compass': ('Компас', 4), 'baro': ('Барометр', 8)}
PENDING = {
    'battery': 'Питание аккумулятора и его контроль',
    'calibration': 'Точность калибровки и установка датчиков',
    'camera': 'Камера и свежесть кадров',
    'navigation': 'Локализация, карта и её точность',
    'failsafe': 'Проверенная реакция на отказы',
    'arm': 'Стендовый ARM → DISARM',
    'motor_1': 'Двигатель 1 и наблюдение владельца',
    'motor_2': 'Двигатель 2 и наблюдение владельца',
    'motor_3': 'Двигатель 3 и наблюдение владельца',
    'motor_4': 'Двигатель 4 и наблюдение владельца',
    'throttle': 'Минимальный газ',
    'throttle_output': 'Команды выходам при малом газе',
    'esc_telemetry': 'Телеметрия реальных оборотов моторов',
    'yaw_left': 'Реакция на поворот влево',
    'yaw_right': 'Реакция на поворот вправо',
    'yaw_output_left': 'Команды выходам при повороте влево',
    'yaw_output_right': 'Команды выходам при повороте вправо',
    'yaw_neutral': 'Поведение при нейтрали рыскания',
    'led_latched_fault': 'Непрерывный красный до снятия критической ошибки',
}


def entry(label, state, detail):
    """Создать одну проверку с явным источником и состоянием."""
    return {'label': label, 'state': state, 'detail': detail}


def assess(data):
    """Отделить показания полётника от ещё не выполненных проверок."""
    checks = {}
    temperature = data.get('temperature')
    if not isinstance(temperature, (int, float)) or not -40 <= temperature < 70:
        checks['temperature'] = entry('Температура БК', 'fault', 'нет достоверного безопасного показания')
    elif temperature >= 65:
        checks['temperature'] = entry('Температура БК', 'pending', f'{temperature:.1f} °C, предупредительный порог')
    else:
        checks['temperature'] = entry('Температура БК', 'ok', f'{temperature:.1f} °C')
    armed = data.get('armed')
    checks['disarmed'] = entry('Полётник DISARM', 'ok' if armed is False else 'fault',
                                'телеметрия полётника' if armed is not None else 'нет данных')
    messages = data.get('messages', {})
    status = messages.get('SYS_STATUS') if isinstance(messages, dict) else None
    present = enabled = health = 0
    if isinstance(status, dict):
        present = int(status.get('onboard_control_sensors_present', 0))
        enabled = int(status.get('onboard_control_sensors_enabled', 0))
        health = int(status.get('onboard_control_sensors_health', 0))
    for key, (label, bit) in SENSORS.items():
        if not present & bit or not enabled & bit:
            state = 'pending'
        else:
            state = 'ok' if health & bit else 'fault'
        checks[key] = entry(label, state, 'статус SYS_STATUS, точность и калибровка не проверены')
    bit = 268435456
    state = 'pending' if not present & bit or not enabled & bit else ('ok' if health & bit else 'fault')
    checks['prearm'] = entry('Проверки PreArm полётника', state,
                              'SYS_STATUS; GCS failsafe возможен без стендового heartbeat')
    for key, label, kind in (('imu_data', 'Свежие данные IMU', 'RAW_IMU'),
                             ('pressure_data', 'Свежие данные барометра', 'SCALED_PRESSURE'),
                             ('attitude_data', 'Свежие данные ориентации', 'ATTITUDE'),
                             ('output_data', 'Данные выходов полётника', 'SERVO_OUTPUT_RAW')):
        checks[key] = entry(label, 'ok' if kind in messages else 'pending',
                            'получены от полётника' if kind in messages else 'нет свежих данных')
    if 'SERVO_OUTPUT_RAW' in messages:
        checks['output_data']['detail'] = 'получены команды выходам, реальные обороты ими не подтверждаются'
    for key, label in PENDING.items():
        checks[key] = entry(label, 'pending', 'в этом запуске ещё не проверено')
    if isinstance(data.get('gcs_profile'), dict):
        checks['failsafe']['detail'] = 'профиль GCS считан; реакция на потерю команд не проверена на дроне'
    if messages.get('BATT_MONITOR') == 0:
        checks['battery']['detail'] = 'мониторинг аккумулятора полётником выключен'
    esc_values = {name: messages[name] for name in ('SERVO_BLH_BDMASK', 'SERVO_DSHOT_ESC', 'SERVO_BLH_AUTO')
                  if name in messages}
    if esc_values:
        checks['esc_telemetry']['detail'] = f'параметры {esc_values}; реальные обороты не проверены'
    if 'ESC_TELEMETRY_1_TO_4' in messages:
        checks['esc_telemetry']['detail'] += '; получено сообщение ESC, актуальность оборотов при вращении не проверена'
    return checks


def signal(color, duration=1):
    """Передать сигнал ESP32 и вернуть результат подтверждения команды."""
    try:
        run_message([color, str(duration), '3'])
        return True
    except (OSError, RuntimeError) as error:
        print(f'[Светофор] Не удалось передать {color}: {error}', flush=True)
        return False


def save(report):
    """Записать текущий отчёт в проекте, без старого разрешения на выполнение."""
    RESULT.parent.mkdir(parents=True, exist_ok=True)
    temporary = RESULT.with_suffix('.partial')
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(RESULT)


def bench(report):
    """Проверить моторы, затем ARM и выходы при отключённой силовой батарее."""
    print('[Ограничение] Этот сценарий не проверяет общий газ и повороты на вращающихся моторах.', flush=True)
    print('[Ограничение] После отдельных моторных тестов потребуется отключить аккумулятор.', flush=True)
    checks = report['checks']
    required = ('temperature', 'disarmed', 'gyro', 'accel', 'compass', 'baro', 'prearm')
    if any(checks.get(key, {}).get('state') != 'ok' for key in required):
        raise RuntimeError('нет подтверждённых условий для проверки ARM и моторов')
    if any(not item['ack'] for item in report['signals']):
        raise RuntimeError('светофор не подтвердил предыдущие сигналы')
    if not sys.stdin.isatty():
        raise RuntimeError('для стенда нужен интерактивный терминал и наблюдение владельца')

    def stage_signal(event):
        """Подать и записать информационный сигнал этапа."""
        ack = signal('blue')
        report['signals'].append({'event': event, 'color': 'blue', 'ack': ack})
        if not ack:
            raise RuntimeError('светофор не подтвердил сигнал этапа')

    if input('[Моторы] Аккумулятор подключён, винты сняты, владелец наблюдает. Введи готово: ').strip().lower() != 'готово':
        raise RuntimeError('моторный тест отменён владельцем')
    positions = {'правый передний', 'правый задний', 'левый задний', 'левый передний'}
    seen = set()
    for number in range(1, 5):
        print(f'[Мотор {number}] Один мотор, 5%, 3 секунды.', flush=True)
        stage_signal(f'motor_{number}_start')
        if motor_start.start(True, number) != 0:
            raise RuntimeError(f'тест мотора {number} не завершён с DISARM')
        position = input(f'[Мотор {number}] Какой вращался относительно носа? ').strip().lower()
        if position not in positions or position in seen:
            raise RuntimeError('положение мотора неизвестно либо повторилось; проверка остановлена')
        seen.add(position)
        checks[f'motor_{number}'] = entry(PENDING[f'motor_{number}'], 'ok',
                                           f'завершение и DISARM подтверждены; владелец: {position}')
        stage_signal(f'motor_{number}_complete')
    if input('[Повороты] Аккумулятор отключён, USB подключён, винты сняты. Введи готово: ').strip().lower() != 'готово':
        raise RuntimeError('проверка выходов отменена владельцем')
    stage_signal('yaw_start')
    if yaw_start.start() != 0:
        raise RuntimeError('проверка выходов или подтверждение DISARM не завершены')
    checks['arm'] = entry(PENDING['arm'], 'ok', 'ARM и последующий DISARM подтверждены полётником')
    checks['throttle_output'] = entry(PENDING['throttle_output'], 'ok', 'выходы изменились без силового аккумулятора')
    checks['yaw_output_left'] = entry(PENDING['yaw_output_left'], 'ok', 'выходы изменились без силового аккумулятора')
    checks['yaw_output_right'] = entry(PENDING['yaw_output_right'], 'ok', 'выходы изменились без силового аккумулятора')
    for key in ('throttle', 'yaw_left', 'yaw_right'):
        checks[key]['detail'] = 'реакция вращающихся моторов на этом этапе не проверена'
    checks['yaw_neutral']['detail'] = 'выходы в нейтрали требуют отдельного анализа, вращение не проверено'
    stage_signal('yaw_complete')


def main(argv=None):
    """Проверить телеметрию, показать отсутствие завершённых этапов и сохранить отчёт."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench', action='store_true', help='интерактивно выполнить ARM и отдельные моторные тесты')
    args = parser.parse_args(argv)
    report = {'timestamp_utc': datetime.now(timezone.utc).isoformat(),
              'kind': 'ground_preflight_draft', 'checks': {},
              'signals': [], 'ready_for_mission_recording': False,
              'flight_authorized': False,
              'limitations': ['ARM, двигатели, газ и повороты в этом запуске не выполняются',
                              'Непрерывный критический красный пока не реализован',
                              'Это не разрешение на полёт; после установки пропеллеров требуется проверка']}
    exit_code = 1
    try:
        print('[Предполётный тест] Этап 1: диагностика. Синий — выполняется.', flush=True)
        report['signals'].append({'event': 'diagnostics_start', 'color': 'blue', 'ack': signal('blue')})
        try:
            data = preflight_link.fetch()
            report['checks'] = assess(data)
            report['controller_messages'] = data.get('status_text', [])
            report['gcs_profile'] = data.get('gcs_profile')
            messages = data.get('messages', {})
            names = ('RC_OPTIONS', 'RC_OVERRIDE_TIME', 'RCMAP_ROLL', 'RCMAP_PITCH',
                     'RCMAP_THROTTLE', 'RCMAP_YAW', 'RC3_MIN', 'RC3_MAX', 'RC4_MIN', 'RC4_MAX',
                     'MOT_SPIN_ARM', 'MOT_SPIN_MIN', 'FS_THR_ENABLE')
            report['control_parameters'] = {name: messages[name] for name in names if name in messages}
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            report['checks'] = {'connection': entry('Связь с БК', 'fault', str(error))}
        for item in report['checks'].values():
            print(f"[{item['state'].upper()}] {item['label']}: {item['detail']}", flush=True)
        diagnostic_fault = any(value['state'] == 'fault' for value in report['checks'].values())
        color = 'red' if diagnostic_fault else 'yellow'
        duration = 3 if diagnostic_fault else 1
        report['signals'].append({'event': 'diagnostics_result', 'color': color,
                                  'ack': signal(color, duration)})
        indicator_fault = any(not item['ack'] for item in report['signals'])
        if indicator_fault:
            report['checks']['indicator'] = entry('Светофор', 'fault', 'нет подтверждения сигнала ESP32')
        if args.bench and not diagnostic_fault and not indicator_fault:
            report['limitations'][0] = 'Общий газ и повороты в этом запуске не выполняются'
            try:
                bench(report)
                report['limitations'][0] = 'Повороты проверены по выходам без аккумулятора; реальные обороты и момент не измерены'
            except (EOFError, OSError, RuntimeError) as error:
                print(f'[ОШИБКА] Стендовый этап остановлен: {error}', flush=True)
                report['checks']['bench_error'] = entry('Стендовый этап', 'fault', str(error))
                report['signals'].append({'event': 'bench_error', 'color': 'red', 'ack': signal('red', 3)})
        if report['checks'].get('yaw_output_left', {}).get('state') == 'ok':
            print('[Предполётный тест] Газ и повороты проверены по выходам без аккумулятора.', flush=True)
        else:
            print('[Предполётный тест] Этап 2: общий газ и повороты не выполнены.', flush=True)
        if not any(item['state'] == 'fault' for item in report['checks'].values()):
            report['signals'].append({'event': 'motors_pending', 'color': 'yellow', 'ack': signal('yellow')})
            if not report['signals'][-1]['ack']:
                report['checks']['indicator'] = entry('Светофор', 'fault', 'нет подтверждения сигнала ESP32')
        print('[Итог] Общий тест с работающими моторами не завершён.', flush=True)
        print('[Итог] Непрерывный красный при критической ошибке пока не реализован.', flush=True)
    finally:
        try:
            save(report)
            print(f'[Отчёт] {RESULT}', flush=True)
        except OSError as error:
            print(f'[ОШИБКА] Не удалось сохранить отчёт: {error}', flush=True)
            exit_code = 1
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
