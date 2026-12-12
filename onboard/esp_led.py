#!/usr/bin/env python3
"""Посылает ESP32 короткую команду индикации через домашний Wi-Fi."""

import socket
import sys

ESP32_HOST = '192.168.20.131'
ESP32_PORT = 41414
COLORS = {'red', 'blue', 'yellow', 'green'}


def main():
    """Посылает один разрешённый цвет и проверяет подтверждение ESP32."""
    arguments = sys.argv[1:]
    color = arguments[0] if arguments else 'blue'
    if len(arguments) > 1 or color not in COLORS | {'test'}:
        raise RuntimeError('использование: ./run esp-led [red|blue|yellow|green|test]')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.settimeout(4.0)
        sender.sendto(color.encode('ascii'), (ESP32_HOST, ESP32_PORT))
        response, peer = sender.recvfrom(64)
    expected = ('OK ' + color).encode('ascii')
    if peer[0] != ESP32_HOST or response != expected:
        raise RuntimeError('ESP32 вернула неожиданный ответ')
    print('[ESP32 LED] Команда %s подтверждена; ESP32 мигнула.' % color, flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError) as error:
        print('[ОШИБКА] ' + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
