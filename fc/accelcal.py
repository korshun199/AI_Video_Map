#!/usr/bin/env python3
"""Пошаговая калибровка акселерометра по запросам ArduPilot."""

import argparse
from collections import deque
import datetime
import glob
import json
import math
import os
import select
import sys
import termios
import time
import tty
from pathlib import Path

import serial
from pymavlink.dialects.v20 import ardupilotmega as mavlink

ROOT = Path(__file__).resolve().parents[1]
POSITIONS = {
    1: ('РОВНО', 'Поставь дрон на ровную поверхность, как при обычном полёте.'),
    2: ('ЛЕВЫЙ БОК ВНИЗ', 'Поставь дрон на левый бок: левая сторона смотрит в пол.'),
    3: ('ПРАВЫЙ БОК ВНИЗ', 'Поставь дрон на правый бок: правая сторона смотрит в пол.'),
    4: ('НОС ВНИЗ', 'Направь нос дрона в пол и устойчиво поставь его.'),
    5: ('НОС ВВЕРХ', 'Направь нос дрона вверх, а хвост в пол; устойчиво поставь его.'),
    6: ('ВЕРХ ВНИЗ', 'Переверни дрон вверх дном: верхняя сторона смотрит в пол.'),
}
PARAMS = ('INS_ACC_ID', 'INS_ACCOFFS_X', 'INS_ACCOFFS_Y', 'INS_ACCOFFS_Z',
          'INS_ACCSCAL_X', 'INS_ACCSCAL_Y', 'INS_ACCSCAL_Z', 'AHRS_ORIENTATION')
BLUE, YELLOW, GREEN, RED, END = '\033[1;36m', '\033[1;33m', '\033[1;32m', '\033[1;31m', '\033[0m'


def main():
    """Проверяет связь, сохраняет параметры и ведёт один сеанс калибровки."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', action='store_true', help='разрешить интерактивный запуск')
    parser.add_argument('--port', help='последовательный порт полётника')
    args = parser.parse_args()
    if not args.start:
        parser.error('укажи --start для интерактивной калибровки')
    if not sys.stdin.isatty():
        raise RuntimeError('нужен интерактивный терминал для пробела и отмены')
    ports = [args.port] if args.port else glob.glob('/dev/serial/by-id/usb-ArduPilot*')
    if len(ports) != 1:
        raise RuntimeError('нужен ровно один USB-полётник ArduPilot; можно указать --port')
    print(f'{YELLOW}Аккумулятор отключён, контроллер закреплён стрелкой вперёд.{END}')
    print('Поставь дрон ровно и неподвижно. Успешная калибровка сохранит настройки.')
    print('Между шагами возвращать его ровно не нужно; если удобнее — можно.')
    print('ПРОБЕЛ — начать; q — выйти до начала.')
    old = termios.tcgetattr(sys.stdin.fileno())
    tty.setcbreak(sys.stdin.fileno())
    try:
        while True:
            key = sys.stdin.read(1).lower()
            if key == 'q':
                return 0
            if key == ' ':
                break
        with serial.Serial(ports[0], baudrate=115200, timeout=0.1, exclusive=True) as port:
            link = mavlink.MAVLink(port, srcSystem=255, srcComponent=190)
            link.robust_parsing = True
            last_heartbeat = 0.0

            def receive():
                """Получает сообщения, поддерживая связь наземной станции."""
                nonlocal last_heartbeat
                now = time.monotonic()
                if now - last_heartbeat >= 1:
                    link.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, mavlink.MAV_STATE_ACTIVE)
                    last_heartbeat = now
                return link.parse_buffer(port.read(max(1, port.in_waiting))) or []

            def find_message(predicate, seconds):
                """Ожидает сообщение заданного вида в ограниченное время."""
                until = time.monotonic() + seconds
                while time.monotonic() < until:
                    for msg in receive():
                        if predicate(msg):
                            return msg
                raise RuntimeError('нет ожидаемого ответа полётника')

            hb = find_message(lambda x: x.get_type() == 'HEARTBEAT' and x.autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA and x.type == mavlink.MAV_TYPE_QUADROTOR, 6)
            if hb.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                raise RuntimeError('полётник находится в состоянии ARM')
            system, component = hb.get_srcSystem(), hb.get_srcComponent()
            values = {}
            for name in PARAMS:
                link.param_request_read_send(system, component, name.encode(), -1)
                try:
                    msg = find_message(lambda x: x.get_type() == 'PARAM_VALUE' and str(x.param_id).rstrip('\0') == name and x.get_srcSystem() == system, 3)
                except RuntimeError as error:
                    raise RuntimeError(f'не удалось прочитать параметр {name}') from error
                values[name] = {'value': msg.param_value, 'type': msg.param_type}
            path = ROOT / 'tmp' / ('accel-before-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.json')
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w') as output:
                json.dump(values, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            print(f'{BLUE}Исходные параметры сохранены: {path}{END}')
            # Запрашиваем ускорение, чтобы до пробела заметить движение и похожие положения.
            link.command_long_send(system, component, mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                                   mavlink.MAVLINK_MSG_ID_RAW_IMU, 100000, 0, 0, 0, 0, 0)
            link.command_long_send(system, component, mavlink.MAV_CMD_PREFLIGHT_CALIBRATION, 0, 0, 0, 0, 0, 1, 0, 0)
            print(f'{YELLOW}Полётник сначала калибрует гироскоп. Не двигай дрон.{END}')
            position = None
            pending = False
            pending_sample = None
            accepted_samples = []
            imu_samples = deque()
            started_at = time.monotonic()
            last_board = time.monotonic()
            while True:
                for msg in receive():
                    if msg.get_srcSystem() != system:
                        continue
                    if msg.get_type() == 'HEARTBEAT':
                        last_board = time.monotonic()
                        if msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                            raise RuntimeError('полётник перешёл в ARM')
                    if msg.get_type() == 'RAW_IMU' and getattr(msg, 'id', 0) == 0:
                        now = time.monotonic()
                        imu_samples.append((now, (msg.xacc, msg.yacc, msg.zacc)))
                        while imu_samples and now - imu_samples[0][0] > 1.5:
                            imu_samples.popleft()
                    if msg.get_type() == 'COMMAND_ACK':
                        if msg.command == mavlink.MAV_CMD_PREFLIGHT_CALIBRATION and msg.result not in (mavlink.MAV_RESULT_ACCEPTED, mavlink.MAV_RESULT_IN_PROGRESS):
                            raise RuntimeError('полётник отклонил начало калибровки: код ' + str(msg.result))
                        if msg.command == mavlink.MAV_CMD_ACCELCAL_VEHICLE_POS and msg.result != mavlink.MAV_RESULT_ACCEPTED:
                            pending = False
                            pending_sample = None
                            print(f'{RED}Положение не принято: код {msg.result}. Проверь положение и нажми пробел.{END}')
                    if msg.get_type() == 'STATUSTEXT':
                        text = str(msg.text).rstrip('\0')
                        if 'calibra' in text.lower() and 'RX2:' not in text:
                            print(f'{BLUE}[Полётник] {text}{END}')
                    if msg.get_type() == 'COMMAND_LONG' and msg.command == mavlink.MAV_CMD_ACCELCAL_VEHICLE_POS:
                        step = int(msg.param1)
                        # После старой неудачи контроллер может повторять её итог,
                        # пока перед новым запуском калибрует гироскоп.
                        if position is None and step in (16777215, 16777216):
                            continue
                        if step == 16777215:
                            print(f'{GREEN}Калибровка успешно завершена и сохранена полётником!{END}')
                            return 0
                        if step == 16777216:
                            raise RuntimeError('полётник сообщил об ошибке калибровки')
                        if step not in POSITIONS:
                            raise RuntimeError('неизвестное положение: ' + str(step))
                        if step != position:
                            if pending_sample is not None:
                                accepted_samples.append((position, pending_sample))
                                pending_sample = None
                            position, pending = step, False
                            title, description = POSITIONS[step]
                            print(f'\n{YELLOW}[{step}/6] {title}{END}\n{description}')
                            print('Поставь дрон устойчиво, подожди секунду и нажми ПРОБЕЛ.')
                            print('После пробела не двигай дрон до следующей подсказки. Для выхода — q.')
                if position is None and time.monotonic() - started_at > 45:
                    raise RuntimeError('полётник не запросил первое положение')
                if time.monotonic() - last_board > 10:
                    raise RuntimeError('потеряна связь с полётником')
                if select.select([sys.stdin], [], [], 0)[0]:
                    key = sys.stdin.read(1).lower()
                    if key == 'q':
                        print(f'{YELLOW}Программа остановлена. Полётник может оставаться в режиме калибровки; успешное завершение не подтверждено.{END}')
                        return 1
                    if key == ' ' and position is not None and not pending:
                        now = time.monotonic()
                        recent = [(stamp, vector) for stamp, vector in imu_samples if now - stamp <= 1.0]
                        if len(recent) < 5 or now - recent[-1][0] > 0.4 or recent[-1][0] - recent[0][0] < 0.6:
                            print(f'{YELLOW}Жду свежие показания датчика: подожди секунду и снова нажми пробел.{END}')
                            continue
                        vectors = [item[1] for item in recent]
                        spread = max(max(v[i] for v in vectors) - min(v[i] for v in vectors) for i in range(3))
                        sample = tuple(sum(v[i] for v in vectors) / len(vectors) for i in range(3))
                        if spread > 80:
                            print(f'{YELLOW}Дрон ещё движется. Поставь его устойчиво, подожди секунду и снова нажми пробел.{END}')
                            continue
                        if not 700 <= math.sqrt(sum(v * v for v in sample)) <= 1300:
                            print(f'{YELLOW}Показания датчика необычны. Держи дрон неподвижно и повтори пробел.{END}')
                            continue
                        nearest = min(((math.dist(sample, previous), step) for step, previous in accepted_samples), default=None)
                        if nearest and nearest[0] < 900:
                            print(f'{YELLOW}Это положение слишком похоже на шаг {nearest[1]}. Поставь дрон указанной стороной и снова нажми пробел.{END}')
                            continue
                        print(f'{BLUE}[Датчик] X/Y/Z: {sample[0]:.0f}/{sample[1]:.0f}/{sample[2]:.0f}; размах {spread} мг.{END}')
                        link.command_long_send(system, component, mavlink.MAV_CMD_ACCELCAL_VEHICLE_POS, 0, position, 0, 0, 0, 0, 0, 0)
                        pending = True
                        pending_sample = sample
                        print(f'{BLUE}Снимаю показания. Не двигай дрон до следующей подсказки.{END}')
    finally:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, OSError, serial.SerialException) as error:
        print(f'{RED}[ОШИБКА] {error}{END}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print(f'\n{YELLOW}Остановлено. Завершение калибровки не подтверждено.{END}')
        sys.exit(130)
