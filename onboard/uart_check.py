#!/usr/bin/env python3
"""Проверяет стартовый UART ESP32 и возвращает PPP в прежнее состояние."""

import base64
import getpass
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path('/home/work/AI_Video_Map1')
ESP_PORT = '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0'


def reset_esp32():
    """Перезапускает ESP32 через CH340, не записывая Flash."""
    env = os.environ.copy()
    env['PYTHONPATH'] = str(PROJECT / 'tmp/esp-tools')
    env['PYTHONPYCACHEPREFIX'] = str(PROJECT / 'tmp/pycache')
    args = [sys.executable, '-m', 'esptool', '--chip', 'auto', '--port', ESP_PORT,
            '--baud', '115200', '--before', 'default_reset', '--after', 'hard_reset',
            '--no-stub', 'flash_id']
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=18)
    if result.returncode or 'ESP32-D0WD-V3' not in result.stdout:
        raise RuntimeError('не удалось подтвердить и перезапустить ESP32 через CH340')
    print('[ESP32] Чип подтверждён и перезапущен; Flash не записывалась.', flush=True)


def main():
    """Запускает удалённый приём, затем сбрасывает ESP32 после готовности UART."""
    if len(sys.argv) != 2:
        raise RuntimeError('ожидается SSH-адрес Orange Pi')
    if not Path(ESP_PORT).is_char_device():
        raise RuntimeError('CH340 ESP32 на ноутбуке не найден')
    source = (PROJECT / 'onboard/opi_wifi.py').read_bytes()
    payload = base64.b64encode(source).decode('ascii')
    remote = "sudo -S -p '' python3 -u -c 'import base64; exec(compile(base64.b64decode(\"%s\"), \"opi_wifi.py\", \"exec\"))' uart-probe" % payload
    password = getpass.getpass('Пароль sudo Orange Pi (ввод скрыт): ')
    proc = subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                             sys.argv[1], remote], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write((password + '\n').encode())
        proc.stdin.flush()
        password = ''
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        pending = b''
        deadline = time.monotonic() + 130
        triggered = False
        reset_error = None
        while time.monotonic() < deadline:
            events = selector.select(timeout=1)
            if not events:
                if proc.poll() is not None:
                    break
                continue
            data = os.read(proc.stdout.fileno(), 4096)
            if not data:
                break
            pending += data
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                print(line.decode('utf-8', 'replace'), flush=True)
                if b'[UART_READY]' in line:
                    triggered = True
                    try:
                        reset_esp32()
                    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                        reset_error = error
                        print('[ESP32] Ошибка сброса: ' + str(error), flush=True)
        if pending:
            print(pending.decode('utf-8', 'replace'), flush=True)
        if proc.poll() is None:
            raise RuntimeError('проверка Orange Pi не завершилась вовремя')
        if proc.returncode != 0:
            raise RuntimeError('удалённая проверка не удалась; проверь журнал и службу PPP')
        if reset_error is not None:
            raise RuntimeError('не удалось перезапустить ESP32: ' + str(reset_error))
        if not triggered:
            raise RuntimeError('Orange Pi не сообщила о готовности UART')
    finally:
        password = ''
        proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print('[ОШИБКА] ' + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
