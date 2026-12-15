#!/usr/bin/env python3
"""Стендовая проверка БК и полётника с понятным отчётом и сигналом ESP32."""

import base64
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

from esp_led import run_message


ROOT = Path(__file__).resolve().parent.parent
COLORS = {'red': '\033[1;31m', 'yellow': '\033[1;33m', 'green': '\033[1;32m'}
RESET = '\033[0m'
SENSORS = [('Гироскоп', 1), ('Акселерометр', 2), ('Компас', 4), ('Барометр', 8)]
OPTIONAL_SENSORS = [
    ('Дифференциальное давление', 16), ('GPS', 32), ('Оптический поток', 64),
    ('Визуальная позиция', 128), ('Дальномер', 256), ('Второй гироскоп', 131072),
    ('Второй акселерометр', 262144), ('Второй компас', 524288), ('AHRS', 2097152),
    ('Датчики препятствий', 67108864),
]


def say(color, message):
    """Показать строку результата цветом в терминале и журнале."""
    print(f'{COLORS[color]}{message}{RESET}', flush=True)


def orange_target():
    """Получить адрес Orange из существующего алиаса пользователя."""
    result = subprocess.run(['bash', '-ic', 'alias ssh_orange_pi5'], capture_output=True,
                            text=True, timeout=5, check=True)
    match = re.fullmatch(r"alias ssh_orange_pi5='ssh ([A-Za-z0-9._-]+@[A-Za-z0-9._-]+)'\s*", result.stdout)
    if not match:
        raise RuntimeError('не найден адрес Orange в ssh_orange_pi5')
    return match.group(1)


def fetch():
    """Однократно выполнить опрос на Orange по SSH, не сохраняя там файлы."""
    folder = ROOT / 'onboard'
    helper = base64.b64encode((folder / 'fc_snapshot.py').read_bytes()).decode('ascii')
    scanner = base64.b64encode((folder / 'pilot_scan.py').read_bytes()).decode('ascii')
    code = (f'import sys,types,base64; m=types.ModuleType("fc_snapshot"); '
            f'exec(compile(base64.b64decode({helper!r}),"fc_snapshot.py","exec"),m.__dict__); '
            f'sys.modules["fc_snapshot"]=m; '
            f'exec(compile(base64.b64decode({scanner!r}),"pilot_scan.py","exec"))')
    python = '/home/work/AI_Video_Map1/tmp/venv/bin/python3'
    remote = shlex.join([python, '-B', '-u', '-c', code])
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                             '-o', 'StrictHostKeyChecking=yes', orange_target(), remote],
                            capture_output=True, text=True, timeout=22)
    try:
        data = json.loads(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError('нет корректного ответа Orange по SSH') from error
    if not isinstance(data, dict) or not isinstance(data.get('ok'), bool):
        raise RuntimeError('неполный ответ Orange')
    if not data['ok']:
        raise RuntimeError(str(data.get('error', 'ошибка проверки БК')))
    if result.returncode != 0:
        raise RuntimeError('проверка Orange завершилась с ошибкой')
    return data


def report(data):
    """Разобрать статусы, отделив подтверждённую неисправность от неизвестного."""
    errors = []
    warnings = []
    print(f'[БК] Температура: {data["temperature"]:.1f} °C', flush=True)
    if data['temperature'] >= 65:
        warnings.append('температура Orange достигла предупредительного порога 65 °C')
    print('[Полётник] ' + ('ARM' if data['armed'] else 'DISARM'), flush=True)
    if data['armed']:
        warnings.append('полётник вооружён; стендовая проверка не означает разрешение на полёт')
    messages = data.get('messages', {})
    status = messages.get('SYS_STATUS')
    if not isinstance(status, dict):
        warnings.append('не получен SYS_STATUS — состояние датчиков неизвестно')
    else:
        present = int(status['onboard_control_sensors_present'])
        enabled = int(status['onboard_control_sensors_enabled'])
        health = int(status['onboard_control_sensors_health'])
        for label, bit in SENSORS:
            if not present & bit or not enabled & bit:
                warnings.append(f'{label}: не обнаружен или выключен по SYS_STATUS')
                say('yellow', f'[Датчик] {label}: нет подтверждения')
            elif not health & bit:
                errors.append(f'{label}: полётник сообщает неисправность')
                say('red', f'[Датчик] {label}: ошибка по SYS_STATUS')
            else:
                say('green', f'[Датчик] {label}: исправен по SYS_STATUS')
        for label, bit in OPTIONAL_SENSORS:
            if not present & bit:
                continue
            if not enabled & bit:
                print(f'[Датчик] {label}: присутствует, выключен по SYS_STATUS', flush=True)
            elif health & bit:
                print(f'[Датчик] {label}: исправен по SYS_STATUS', flush=True)
            elif label == 'GPS':
                warnings.append('GPS сообщает проблему; для текущего проекта GPS не обязателен')
            else:
                errors.append(f'{label}: полётник сообщает неисправность')
        bit = 268435456  # Признак статуса проверок перед ARM в SYS_STATUS.
        if not present & bit or not enabled & bit:
            warnings.append('статус проверок перед ARM неизвестен')
        elif not health & bit:
            errors.append('полётник сообщает, что проверки перед ARM не пройдены')
    for kind, label in [('RAW_IMU', 'IMU'), ('SCALED_PRESSURE', 'барометр'), ('ATTITUDE', 'ориентация')]:
        if kind not in messages:
            warnings.append(f'{label}: свежие показания не получены')
    radio = messages.get('RC_CHANNELS', {})
    count = radio.get('chancount', 0) if isinstance(radio, dict) else 0
    if not count:
        warnings.append('нет активных RC-каналов: пульт может быть выключен или связи нет')
    else:
        print(f'[Пульт] Полётник сообщает {count} каналов; движения стиков не проверялись', flush=True)
    battery = messages.get('BATT_MONITOR')
    if battery is None:
        warnings.append('настройка мониторинга аккумулятора неизвестна')
    elif battery == 0:
        warnings.append('мониторинг аккумулятора выключен')
    for text in data.get('status_text', []):
        print(f'[Полётник] {text}', flush=True)
    # Камера, навигация, питание, failsafe и калибровка ещё не проверяются этим опросом.
    warnings.append('камера, навигация и полная готовность к полёту не проверены')
    for item in errors:
        say('red', '[ОШИБКА] ' + item)
    for item in warnings:
        say('yellow', '[ВНИМАНИЕ] ' + item)
    return 'red' if errors else 'yellow'


def signal_result(color):
    """Отправить ограниченный световой сигнал; подтвердить только ответ ESP32."""
    try:
        run_message([color, '3', '3'])
        print('[Сигнал] ESP32 подтвердила команду; видимость диода не проверена.', flush=True)
        return True
    except (OSError, RuntimeError) as error:
        say('red', f'[Сигнал] Не удалось передать команду ESP32: {error}')
        return False


def main():
    """Проверить стенд и включить красный или жёлтый сигнал результата."""
    try:
        data = fetch()
        color = report(data)
    except (KeyError, OSError, RuntimeError, subprocess.SubprocessError, TypeError, ValueError) as error:
        say('red', f'[ОШИБКА] Проверка не завершена: {error}')
        signal_result('red')
        return 1
    signal_ok = signal_result(color)
    if color == 'red':
        say('red', '[Итог] Найдена ошибка. Непрерывная критическая индикация пока не реализована.')
        return 1
    say('yellow', '[Итог] Проверка неполная; готовность к полёту не подтверждена.')
    return 0 if signal_ok else 1


if __name__ == '__main__':
    sys.exit(main())
