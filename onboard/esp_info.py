#!/usr/bin/env python3
"""Читает сведения ESP32; кратко переключает чип в ROM-загрузчик."""

import glob
import hashlib
import os
import subprocess
import sys
from pathlib import Path

TOOLS = '/home/work/AI_Video_Map1/tmp/esp-tools'
PORT = '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0'
APP_OFFSET = 0x10000
APP_LIMIT = 1024 * 1024


def temperature():
    """Возвращает максимальную температуру Orange Pi в градусах."""
    values = []
    for path in glob.glob('/sys/class/thermal/thermal_zone*/temp'):
        try:
            values.append(int(Path(path).read_text().strip()) / 1000)
        except (OSError, ValueError):
            continue
    if not values:
        raise RuntimeError('не удалось проверить температуру Orange Pi')
    return max(values)


def esptool(arguments, timeout=120, baud=460800):
    """Выполняет esptool и скрывает MAC платы из журнала."""
    env = os.environ.copy()
    env['PYTHONPATH'] = TOOLS
    env['PYTHONPYCACHEPREFIX'] = '/home/work/AI_Video_Map1/tmp/pycache'
    command = [sys.executable, '-m', 'esptool', '--chip', 'auto', '--port', PORT,
               '--baud', str(baud), '--before', 'default_reset', '--after',
               'hard_reset'] + arguments
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=timeout)
    for line in result.stdout.splitlines():
        if not line.strip().lower().startswith('mac:'):
            print(line, flush=True)
    if result.returncode:
        raise RuntimeError('esptool завершился с кодом %s' % result.returncode)
    return result.stdout


def check_serial_target():
    """Подтверждает единственный CH340 и свободный порт перед обращением к ESP32."""
    if not Path(PORT).is_char_device():
        raise RuntimeError('ожидаемый CH340 ESP32 не подключён к Orange Pi')
    usb = subprocess.run(['lsusb', '-d', '1a86:7523'], capture_output=True,
                         text=True, timeout=5, check=False)
    if usb.returncode or len(usb.stdout.strip().splitlines()) != 1:
        raise RuntimeError('не удалось однозначно определить CH340 ESP32')
    busy = subprocess.run(['fuser', '-s', PORT], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=5, check=False)
    if busy.returncode != 1:
        raise RuntimeError('порт ESP32 занят или его доступность не удалось проверить')


def flash_app(image_path, expected_sha256, local=False):
    """Записывает и сверяет только приложение ESP32, сохраняя разделы и NVS."""
    image = Path(image_path)
    if not image.is_file():
        raise RuntimeError('временный образ приложения не найден: ' + str(image))
    image_size = image.stat().st_size
    if not 100_000 <= image_size <= APP_LIMIT:
        raise RuntimeError('размер образа приложения вне допустимого диапазона')
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    if digest.lower() != expected_sha256.lower():
        raise RuntimeError('SHA-256 образа не совпал; запись отменена')

    if not local:
        temp = temperature()
        print('[Температура] %.1f °C' % temp, flush=True)
        if temp >= 65:
            raise RuntimeError('температура 65 °C или выше; запись остановлена')
    check_serial_target()

    print('[ESP32] Проверяю модель и Flash перед записью.', flush=True)
    identity = esptool(['--no-stub', 'flash_id'], timeout=30, baud=115200)
    if 'ESP32-D0WD-V3' not in identity or '4MB' not in identity:
        raise RuntimeError('подключена не подтверждённая ESP32-D0WD-V3 с Flash 4 МБ')

    print('[ESP32] Записываю только приложение по адресу 0x10000; NVS не стираю.', flush=True)
    esptool(['write_flash', '--flash_mode', 'dio', '--flash_freq', '40m',
             '--flash_size', '4MB', hex(APP_OFFSET), str(image)], timeout=120)
    print('[ESP32] Проверяю записанное приложение чтением Flash.', flush=True)
    esptool(['verify_flash', '--flash_mode', 'dio', '--flash_freq', '40m',
             '--flash_size', '4MB', hex(APP_OFFSET), str(image)], timeout=120)
    if not local:
        print('[Температура после записи] %.1f °C' % temperature(), flush=True)
        image.unlink()
    print('[ГОТОВО] Приложение записано и сверено; раздел Wi-Fi NVS не записывался.', flush=True)


def main():
    """Читает сведения ESP32 либо выполняет явно выбранную запись приложения."""
    try:
        if len(sys.argv) > 1 and sys.argv[1] in ('flash', 'flash-local'):
            if len(sys.argv) != 4:
                raise RuntimeError('режиму flash нужны путь к образу и ожидаемый SHA-256')
            flash_app(sys.argv[2], sys.argv[3], local=sys.argv[1] == 'flash-local')
            return 0
        if len(sys.argv) > 1:
            raise RuntimeError('допустимы режимы без аргументов или flash')
        temp = temperature()
        print('[Температура] %.1f °C' % temp, flush=True)
        if temp >= 75:
            raise RuntimeError('температура 75 °C или выше; проверка остановлена')
        if not Path(PORT).is_char_device():
            raise RuntimeError('ожидаемый CH340 не найден')
        usb = subprocess.run(['lsusb', '-d', '1a86:7523'], capture_output=True,
                             text=True, timeout=5, check=False)
        if usb.returncode or len(usb.stdout.strip().splitlines()) != 1:
            raise RuntimeError('не удалось однозначно определить CH340')
        busy = subprocess.run(['fuser', '-s', PORT], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=5, check=False)
        if busy.returncode != 1:
            raise RuntimeError('порт занят или не удалось проверить его доступность')
        if not Path(TOOLS, 'esptool').is_dir():
            raise RuntimeError('подготовленный esptool на Orange Pi не найден')
        print('[ESP32] Читаю идентификатор чипа и Flash; запись не выполняется.', flush=True)
        esptool(['--no-stub', 'flash_id'], timeout=30)
        print('[Температура после проверки] %.1f °C' % temperature(), flush=True)
        print('[ГОТОВО] Информация прочитана; Flash не записывалась.', flush=True)
        return 0
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print('[ОШИБКА] %s' % exc, file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
