#!/usr/bin/env python3
"""Только чтение: проверка UFI через USB Orange Pi, без настройки сетей."""

import glob
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path('/home/work/AI_Video_Map1/tmp/ufi-adb')
ADB = BASE / 'root/usr/bin/adb'
LIB = BASE / 'root/usr/lib/aarch64-linux-gnu/android'


def temperature():
    """Возвращает максимальную доступную температуру платы в градусах."""
    values = []
    for name in glob.glob('/sys/class/thermal/thermal_zone*/temp'):
        try:
            values.append(int(Path(name).read_text().strip()) / 1000)
        except (OSError, ValueError):
            continue
    if not values:
        raise RuntimeError('не удалось прочитать температуру Orange Pi')
    return max(values)


def command(args, env, timeout=15):
    """Запускает локальный ADB с ограничением времени и проверкой ошибки."""
    try:
        result = subprocess.run(args, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('ошибка запуска ADB: %s' % type(exc).__name__) from exc
    if result.returncode:
        raise RuntimeError('ADB завершился с кодом %s' % result.returncode)
    return result.stdout


def main():
    """Определяет модем, доступ к параметрам Wi-Fi и состояние подключения."""
    if os.geteuid() != 0:
        print('[ОШИБКА] Для чтения USB нужен sudo на Orange Pi', file=sys.stderr)
        return 1
    if not ADB.is_file() or not LIB.is_dir():
        print('[ОШИБКА] Временные инструменты ADB на Orange Pi не найдены', file=sys.stderr)
        return 1
    try:
        temp = temperature()
        print('[Температура] %.1f °C' % temp, flush=True)
        if temp >= 75:
            raise RuntimeError('температура 75 °C или выше, проверка остановлена')
        # Отдельный локальный сокет не использует TCP и не затрагивает другие серверы ADB.
        work = Path(tempfile.mkdtemp(prefix='diag-', dir=BASE))
        env = os.environ.copy()
        env['HOME'] = str(work)
        env['LD_LIBRARY_PATH'] = str(LIB)
        adb = [str(ADB), '-L', 'localfilesystem:' + str(work / 'adb.sock')]
        try:
            devices = command(adb + ['devices', '-l'], env)
            matches = [line.split() for line in devices.splitlines()
                       if len(line.split()) >= 2 and line.split()[0] == '0']
            if len(matches) != 1 or matches[0][1] != 'device':
                raise RuntimeError('UFI с идентификатором 0 недоступен для ADB или требует авторизации')
            # Команды ниже читают свойства и доступ к файлам, не включая Wi-Fi.
            def read(cmd):
                return command(adb + ['-s', '0', 'shell', cmd], env).strip()
            model = read('getprop ro.product.model')
            board = read('getprop ro.product.board')
            if model != 'UFI' or board != 'msm8916':
                raise RuntimeError('обнаружено другое устройство; проверка остановлена')
            print('[Модем] %s / %s / Android %s' %
                  (model, board, read('getprop ro.build.version.release')), flush=True)
            wifi = read('dumpsys wifi')
            for line in wifi.splitlines():
                if 'Wi-Fi is ' in line or 'curState=ApEnabledState' in line or 'curState=TetheredState' in line:
                    print('[Wi-Fi] ' + line.strip(), flush=True)
            for label, path in [('клиент wpa_supplicant', '/system/bin/wpa_supplicant'),
                                ('инструмент wpa_cli', '/system/bin/wpa_cli'),
                                ('настройка точки доступа', '/data/misc/wifi/softap.conf'),
                                ('настройка hostapd', '/data/misc/wifi/hostapd.conf')]:
                # Пути фиксированы в программе; содержимое и пароли не выводятся.
                value = read('if test -r %s; then echo доступно; else echo недоступно; fi' % path)
                print('[Доступ] %s: %s' % (label, value), flush=True)
            print('[Температура после проверки] %.1f °C' % temperature(), flush=True)
            print('[ГОТОВО] Диагностика завершена; настройки не менялись.', flush=True)
            return 0
        finally:
            try:
                subprocess.run(adb + ['kill-server'], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                print('[ОШИБКА] Не удалось остановить отдельный сервер ADB', file=sys.stderr)
    except (OSError, RuntimeError) as exc:
        print('[ОШИБКА] %s' % exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
