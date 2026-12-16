#!/usr/bin/env python3
"""Единая стендовая проверка, выполняемая на Orange Pi без пульта."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import sys
import time
import uuid

os.environ.setdefault('MAVLINK20', '1')

import motor_bench
import preflight_scan
import yaw_bench
from fc_snapshot import temperature

ROOT = Path('/home/work/AI_Video_Map1')
FOLDER = ROOT / 'tmp' / 'preflight'
STATUS = FOLDER / 'board-status.json'
ANSWER = FOLDER / 'board-answer.json'
LOCK = FOLDER / 'board.lock'
EXPECTED = ('правый передний', 'правый задний', 'левый задний', 'левый передний')
RUN_ID = None


def store(path, value):
    """Атомарно сохранить состояние или ответ в каталоге проекта."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def status(phase, **data):
    """Опубликовать этап без зависимости от подключения наблюдателя."""
    info = {'phase': phase, 'time': time.time(), 'run_id': RUN_ID, **data}
    store(STATUS, info)
    print('[ЭТАП] ' + json.dumps(info, ensure_ascii=False), flush=True)


def ask(prompt, accepted):
    """На неподвижном стенде дождаться наблюдения, проверяя температуру БК."""
    token = uuid.uuid4().hex
    status('waiting', token=token, prompt=prompt)
    deadline = time.monotonic() + 300
    warned = False
    while time.monotonic() < deadline:
        temperature()
        try:
            data = json.loads(ANSWER.read_text(encoding='utf-8'))
        except FileNotFoundError:
            data = {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            # Повреждённый старый ответ не относится к текущему запросу.
            if not warned:
                print('[Внимание] Старый ответ повреждён; жду новый ответ.', flush=True)
                warned = True
            data = {}
        except OSError as error:
            raise RuntimeError(f'не удалось прочитать ответ: {error}') from error
        if data.get('token') == token:
            value = str(data.get('answer', '')).strip().lower()
            if value not in accepted:
                raise RuntimeError(f'наблюдение не совпало с ожидаемым: {value}')
            return value
        time.sleep(.25)
    raise RuntimeError('не получено наблюдение владельца за 5 минут')


def confirm(token, value):
    """Передать ответ уже работающей проверке с защитой от устаревшего этапа."""
    data = json.loads(STATUS.read_text(encoding='utf-8'))
    if data.get('phase') != 'waiting' or data.get('token') != token:
        raise RuntimeError('этап ожидания изменился; ответ не отправлен')
    store(ANSWER, {'token': token, 'answer': value.strip().lower()})
    print('[БК] Ответ принят для обработки.', flush=True)


def verify_sensors(data):
    """Проверить свежий DISARM и состояние доступных датчиков полётника."""
    print(f'[БК] Температура: {data.get("temperature", "нет данных")} °C', flush=True)
    if isinstance(data.get('temperature'), (int, float)) and data['temperature'] >= 65:
        print('[ВНИМАНИЕ] Температура Orange достигла 65 °C.', flush=True)
    if data.get('armed') is not False:
        raise RuntimeError('нет подтверждённого DISARM')
    sensor = data.get('messages', {}).get('SYS_STATUS')
    if not isinstance(sensor, dict):
        raise RuntimeError('нет SYS_STATUS полётника')
    for label, bit in (('гироскоп', 1), ('акселерометр', 2), ('компас', 4),
                       ('барометр', 8), ('PreArm', 268435456)):
        if not all(sensor.get(key, 0) & bit for key in ('onboard_control_sensors_present',
                                                       'onboard_control_sensors_enabled',
                                                       'onboard_control_sensors_health')):
            print(f'[Датчик] {label}: нет подтверждения исправности', flush=True)
            raise RuntimeError(f'{label}: нет подтверждения исправности')
        print(f'[Датчик] {label}: исправен по SYS_STATUS', flush=True)
    for kind in ('RAW_IMU', 'SCALED_PRESSURE', 'ATTITUDE', 'SERVO_OUTPUT_RAW'):
        if kind not in data['messages']:
            raise RuntimeError(f'нет свежих данных {kind}')
    print('[Датчик] Это статус полётника, а не проверка точности калибровки.', flush=True)
    for label, bit in (('GPS', 32), ('оптический поток', 64), ('дальномер', 256),
                       ('AHRS', 2097152), ('датчики препятствий', 67108864)):
        present = bool(sensor.get('onboard_control_sensors_present', 0) & bit)
        enabled = bool(sensor.get('onboard_control_sensors_enabled', 0) & bit)
        healthy = bool(sensor.get('onboard_control_sensors_health', 0) & bit)
        if label == 'AHRS' and present and enabled and not healthy:
            raise RuntimeError('AHRS сообщает неисправность')
        state = 'исправен по SYS_STATUS' if present and enabled and healthy else 'нет подтверждения'
        print(f'[Датчик] {label}: {state}', flush=True)
    print('[Питание] Монитор аккумулятора: ' +
          ('выключен' if data['messages'].get('BATT_MONITOR') == 0 else 'не проверен измерением'), flush=True)
    print('[Навигация] Камера, карта и точность локализации в этом тесте не проверяются.', flush=True)


def run(after_motors=False):
    """Выполнить один последовательный тест; команды генерирует сама Orange."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    with LOCK.open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('на БК уже выполняется предполётный тест') from error
        try:
            status('diagnostics')
            yaw_bench.signal('blue')
            verify_sensors(preflight_scan.scan())
            yaw_bench.signal('blue')
            if after_motors:
                print('[Моторы] Отдельные моторные тесты пропущены: результаты получены ранее.', flush=True)
            else:
                for number, expected in enumerate(EXPECTED, 1):
                    status('motor', number=number)
                    yaw_bench.signal('blue')
                    if motor_bench.run_test(True, False, number, True) != 0:
                        raise RuntimeError(f'двигатель {number}: нет подтверждения окончания')
                    yaw_bench.signal('blue')
                    observed = ask(f'Какой двигатель вращался в тесте {number}?', {expected})
                    print(f'[Наблюдение] Двигатель {number}: {observed}', flush=True)
            status('arm_throttle_yaw')
            yaw_bench.signal('blue')
            if yaw_bench.run_test(False, True) != 0:
                raise RuntimeError('проверка ARM, газа, поворотов или DISARM не пройдена')
            yaw_bench.signal('blue')
            observed = ask('Было видно или слышно реакцию моторов на газ и команды стика?', {'да'})
            print(f'[Наблюдение] Реакция моторов на газ и стик: {observed}', flush=True)
            status('complete', flight_ready=False, motor_tests_in_this_run=not after_motors,
                   note='ARM, газ и приём команд стика пройдены; готовность к полёту не подтверждена')
            # Итог показываем дольше только после подтверждённого DISARM.
            yaw_bench.signal('yellow', 5)
            return 0
        except BaseException as error:
            status('error', error=str(error))
            try:
                yaw_bench.signal('red', 3)
            except (OSError, RuntimeError):
                print('[ОШИБКА] Красный сигнал не подтверждён.', flush=True)
            raise


def main(argv=None):
    """Запустить тест на БК или передать ответ текущему этапу."""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--run', action='store_true')
    group.add_argument('--confirm', nargs=2, metavar=('ЭТАП', 'ОТВЕТ'))
    parser.add_argument('--id', help='идентификатор конкретного запуска')
    parser.add_argument('--after-motors', action='store_true', help='не повторять отдельные моторные тесты')
    args = parser.parse_args(argv)
    try:
        if args.confirm:
            confirm(*args.confirm)
            return 0
        global RUN_ID
        if not args.id or len(args.id) != 32 or any(ch not in '0123456789abcdef' for ch in args.id):
            raise RuntimeError('нужен идентификатор запуска')
        RUN_ID = args.id
        return run(args.after_motors)
    except (OSError, RuntimeError, TypeError, ValueError, ImportError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
