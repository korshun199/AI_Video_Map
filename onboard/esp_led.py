#!/usr/bin/env python3
"""Передаёт ESP32 короткие и длительные команды светодиодной индикации."""

import socket
import sys
import time

# Адрес ESP32 в домашней сети и порт её UDP-приёмника.
ESP32_HOST = '192.168.20.109'
ESP32_PORT = 41414
COLORS = {'red', 'blue', 'yellow', 'green'}
MAX_DURATION_SECONDS = 300
MAX_FREQUENCY_HZ = 10


def send_udp(message, expected):
    """Посылает UDP-команду и требует точного подтверждения от ESP32."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.settimeout(4.0)
        started = time.monotonic()
        sender.sendto(message.encode('ascii'), (ESP32_HOST, ESP32_PORT))
        response, peer = sender.recvfrom(64)
    elapsed = time.monotonic() - started
    if peer[0] != ESP32_HOST or response.decode('ascii', errors='replace') != expected:
        raise RuntimeError('ESP32 вернула неожиданный ответ')
    return elapsed


def run_message(arguments):
    """Запускает выбранный цвет на ограниченное время и частоту."""
    if len(arguments) != 3:
        raise RuntimeError('использование: ./run msg <red|blue|yellow|green> <секунды> <раз/с>')
    color = arguments[0]
    if color not in COLORS:
        raise RuntimeError('цвет должен быть red, blue, yellow или green')
    try:
        duration = int(arguments[1], 10)
        frequency = int(arguments[2], 10)
    except ValueError as error:
        raise RuntimeError('длительность и частота должны быть целыми числами') from error
    if not 1 <= duration <= MAX_DURATION_SECONDS:
        raise RuntimeError('длительность должна быть от 1 до %d секунд' % MAX_DURATION_SECONDS)
    if not 1 <= frequency <= MAX_FREQUENCY_HZ:
        raise RuntimeError('частота должна быть от 1 до %d раз/с' % MAX_FREQUENCY_HZ)

    message = 'msg %s %d %d' % (color, duration, frequency)
    expected = 'OK ' + message
    elapsed = send_udp(message, expected)
    time.sleep(max(0.0, duration - elapsed))
    print('[ESP32 LED] %s: %d Гц, %d с, %d миганий завершено.' %
          (color, frequency, duration, frequency * duration), flush=True)


def run_legacy(arguments):
    """Сохраняет старые короткие команды цветов и теста всех LED."""
    color = arguments[0] if arguments else 'blue'
    if len(arguments) > 1 or color not in COLORS | {'test'}:
        raise RuntimeError('использование: ./run esp-led [red|blue|yellow|green|test]')
    expected = 'OK ' + color
    send_udp(color, expected)
    print('[ESP32 LED] Короткая команда %s подтверждена.' % color, flush=True)


def main():
    """Выбирает новую длительную команду или прежний короткий тест."""
    arguments = sys.argv[1:]
    if arguments and arguments[0] == 'msg':
        run_message(arguments[1:])
    else:
        run_legacy(arguments)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError) as error:
        print('[ОШИБКА] ' + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
