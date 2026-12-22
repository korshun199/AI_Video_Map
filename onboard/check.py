#!/usr/bin/env python3
"""Один бортовой стендовый тест: датчики, ARM, газ, стики и DISARM."""

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import select
import shlex
import signal
import socket
import subprocess
import sys
import time
import uuid

os.environ.setdefault('MAVLINK20', '1')

ROOT = Path(__file__).resolve().parent.parent
REMOTE = '/home/work/AI_Video_Map1'
FOLDER = Path(REMOTE) / 'tmp' / 'check'
LOCK = Path(REMOTE) / 'tmp' / 'preflight' / 'board.lock'
PYTHON = REMOTE + '/tmp/venv/bin/python3'
FILES = ('check.py', 'fc_snapshot.py', 'heartbeat.py', 'preflight_scan.py',
         'yaw_bench_v2.py', 'bench_guard.py')
SSH_OPTIONS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
               '-o', 'StrictHostKeyChecking=yes']
REQUIRED = (('гироскоп', 1), ('акселерометр', 2), ('компас', 4),
            ('барометр', 8), ('PreArm', 268435456))
OPTIONAL = (('AHRS', 2097152), ('GPS', 32), ('оптический поток', 64),
            ('дальномер', 256), ('датчики препятствий', 67108864))
INDICATOR = ('192.168.11.1', 41414)
MAX_SECONDS = 90


class CheckTimeout(BaseException):
    """Прервать тест даже если библиотека связи перехватывает обычные ошибки."""


def valid_id(run_id):
    """Проверить идентификатор до использования в имени файла или команде."""
    return (len(run_id) == 32 and
            all(char in '0123456789abcdef' for char in run_id))


def status(run_id, phase, **details):
    """Атомарно записать и показать этап конкретного запуска."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    data = {'run_id': run_id, 'phase': phase, 'time': time.time(), **details}
    path = FOLDER / (run_id + '.status.json')
    temporary = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(temporary, path)
    print('[ЭТАП] ' + json.dumps(data, ensure_ascii=False), flush=True)


def video_devices():
    """Перечислить интерфейсы камер без открытия и захвата изображения."""
    cameras = []
    for node in sorted(Path('/sys/class/video4linux').glob('video[0-9]*')):
        try:
            if (node / 'index').read_text().strip() != '0':
                continue
            device = Path('/dev') / node.name
            if device.exists():
                cameras.append({'device': str(device), 'name': (node / 'name').read_text().strip()})
        except OSError:
            continue
    return cameras


def board_model():
    """Прочитать модель платы перед обращением к полётнику."""
    return Path('/proc/device-tree/model').read_bytes().replace(b'\0', b'').decode()


def sensor_state(data, bit):
    """Различить исправность, отключение и отсутствие датчика по SYS_STATUS."""
    keys = ('onboard_control_sensors_present', 'onboard_control_sensors_enabled',
            'onboard_control_sensors_health')
    if not isinstance(data, dict) or any(not isinstance(data.get(key), int) for key in keys):
        return 'нет данных'
    if not data[keys[0]] & bit:
        return 'не обнаружен'
    if not data[keys[1]] & bit:
        return 'отключён'
    return 'исправен по SYS_STATUS' if data[keys[2]] & bit else 'ошибка по SYS_STATUS'


class ProgressIndicator:
    """Мигать короткими зелёными сигналами, пока жив и работает цикл теста."""

    def __init__(self):
        self.pid = None
        self.writer = None
        self.last_beat = 0.0

    @staticmethod
    def _pulse(sender):
        """Отправить один зелёный импульс и проверить ответ ESP32."""
        message = b'msg green 1 3'
        sender.sendto(message, INDICATOR)
        reply, peer = sender.recvfrom(128)
        if peer[0] != INDICATOR[0] or reply != b'OK ' + message:
            raise RuntimeError('неверный ответ ESP32 на зелёный сигнал')

    @classmethod
    def _child(cls, reader, ready, parent):
        """Обновлять импульс без очереди и остановиться при сбое цикла."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.settimeout(1.0)
                cls._pulse(sender)
                os.write(ready, b'R')
                os.close(ready)
                ready = None
                last_beat = time.monotonic()
                next_pulse = last_beat + 1.15
                while True:
                    now = time.monotonic()
                    if os.getppid() != parent or now - last_beat > 2.0:
                        break
                    readable, _, _ = select.select([reader], [], [], min(.1, max(0, next_pulse - now)))
                    if readable:
                        data = os.read(reader, 4096)
                        if not data or b'Q' in data:
                            break
                        if b'B' in data:
                            last_beat = time.monotonic()
                    if time.monotonic() >= next_pulse:
                        cls._pulse(sender)
                        # ESP32 не принимает новую команду до конца предыдущего импульса.
                        next_pulse = time.monotonic() + 1.15
        except (OSError, RuntimeError) as error:
            print(f'[ОШИБКА] Зелёный сигнал ESP32: {error}', flush=True)
            if ready is not None:
                try:
                    os.write(ready, b'E')
                except OSError:
                    pass
        finally:
            if ready is not None:
                os.close(ready)
            os.close(reader)

    def start(self):
        """Запустить индикатор до ARM и дождаться ответа ESP32."""
        reader, writer = os.pipe()
        ready_read, ready_write = os.pipe()
        parent = os.getpid()
        try:
            pid = os.fork()
        except BaseException:
            for fd in (reader, writer, ready_read, ready_write):
                os.close(fd)
            raise
        if pid == 0:
            os.close(writer)
            os.close(ready_read)
            self._child(reader, ready_write, parent)
            os._exit(0)
        os.close(reader)
        os.close(ready_write)
        self.pid, self.writer = pid, writer
        os.set_blocking(writer, False)
        try:
            readable, _, _ = select.select([ready_read], [], [], 2.0)
            if not readable or os.read(ready_read, 1) != b'R':
                raise RuntimeError('ESP32 не подтвердила зелёный сигнал')
        except BaseException:
            self.stop()
            raise
        finally:
            os.close(ready_read)
        self.beat(force=True)
        print('[Светофор] ESP32 подтвердила сигнал green, 1 с; '
              'зелёные импульсы повторяются, видимость не проверена.', flush=True)

    def beat(self, force=False):
        """Проверить живость индикатора и подтвердить работу цикла."""
        now = time.monotonic()
        if not force and now - self.last_beat < .25:
            return
        if self.pid is None or self.writer is None:
            raise RuntimeError('индикатор выполнения остановился')
        pid, _ = os.waitpid(self.pid, os.WNOHANG)
        if pid:
            self.pid = None
            os.close(self.writer)
            self.writer = None
            raise RuntimeError('индикатор выполнения остановился')
        try:
            os.write(self.writer, b'B')
        except OSError as error:
            raise RuntimeError('нет связи с индикатором выполнения') from error
        self.last_beat = now

    def request_stop(self):
        """Неблокирующе запретить новые зелёные импульсы перед аварийным DISARM."""
        if self.writer is not None:
            try:
                os.write(self.writer, b'Q')
            except OSError:
                pass
            os.close(self.writer)
            self.writer = None

    def stop(self):
        """Завершить процесс индикатора до отправки итогового цвета."""
        self.request_stop()
        if self.pid is None:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                pid, _ = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self.pid = None
                return
            if pid:
                self.pid = None
                return
            time.sleep(.05)
        try:
            os.kill(self.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass
        self.pid = None


class LogCopy:
    """Продолжать вывод на экран и собирать записи одного управляющего цикла."""

    def __init__(self, stream):
        self.stream = stream
        self.copy = io.StringIO()

    def write(self, text):
        """Продублировать фрагмент журнала."""
        self.copy.write(text)
        return self.stream.write(text)

    def flush(self):
        """Сразу показать текущий фрагмент журнала."""
        self.stream.flush()


def output_changed(result, key):
    """Отметить изменение команд, не выдавая его за измеренные обороты."""
    values = result.get(key)
    if (not isinstance(values, list) or len(values) != 4 or
            any(isinstance(value, bool) or not isinstance(value, (int, float)) or
                not math.isfinite(value) for value in values)):
        return False
    return any(abs(value) > 5 for value in values)


def control_result(text):
    """Прочитать итог управления и проверить обе команды выходам."""
    result = None
    for line in text.splitlines():
        if line.startswith('[Результат] '):
            try:
                result = json.loads(line[len('[Результат] '):])
            except ValueError as error:
                raise RuntimeError('повреждён результат проверки стиков') from error
    if not isinstance(result, dict):
        raise RuntimeError('нет результата проверки стиков')
    if result.get('stick_yaw_confirmed') is not True:
        raise RuntimeError('обе команды стика не подтверждены')
    if result.get('commanded_throttle_response') is not True:
        raise RuntimeError('изменение выходов на газ не подтверждено')
    if not output_changed(result, 'motor_delta_left_from_low'):
        raise RuntimeError('изменение выходов на левый стик не подтверждено')
    if not output_changed(result, 'motor_delta_right_from_neutral'):
        raise RuntimeError('изменение выходов на правый стик не подтверждено')
    return result


def inspect_equipment(scan):
    """Показать все доступные состояния и вернуть причины запрета стендового ARM."""
    messages = scan.get('messages', {})
    if not isinstance(messages, dict):
        raise RuntimeError('неполный ответ полётника')
    print(f'[БК] Температура: {scan.get("temperature", "нет данных")} °C', flush=True)
    try:
        disk = os.statvfs(REMOTE)
        free_gib = disk.f_bavail * disk.f_frsize / (1024 ** 3)
        print(f'[БК] Свободно на носителе: {free_gib:.1f} ГиБ', flush=True)
    except OSError:
        print('[БК] Свободное место определить не удалось.', flush=True)
    print('[Полётник] ' + ('DISARM' if scan.get('armed') is False else 'состояние ARM неизвестно'), flush=True)
    failures = []
    if scan.get('armed') is not False:
        failures.append('не подтверждён исходный DISARM')
    sensor = messages.get('SYS_STATUS')
    for label, bit in REQUIRED + OPTIONAL:
        state = sensor_state(sensor, bit)
        print(f'[Датчик] {label}: {state}', flush=True)
        if (label, bit) in REQUIRED and state != 'исправен по SYS_STATUS':
            failures.append(f'{label}: {state}')
        if label == 'AHRS' and state == 'ошибка по SYS_STATUS':
            failures.append(f'{label}: {state}')
    required_fields = {
        'RAW_IMU': ('xacc', 'yacc', 'zacc', 'xgyro', 'ygyro', 'zgyro', 'xmag', 'ymag', 'zmag'),
        'SCALED_PRESSURE': ('press_abs',),
        'ATTITUDE': ('roll', 'pitch', 'yaw'),
        'SERVO_OUTPUT_RAW': ('servo1_raw', 'servo2_raw', 'servo3_raw', 'servo4_raw'),
    }
    for message, fields in required_fields.items():
        sample = messages.get(message)
        if (not isinstance(sample, dict) or
                any(isinstance(sample.get(field), bool) or
                    not isinstance(sample.get(field), (int, float)) or
                    not math.isfinite(sample[field]) for field in fields)):
            failures.append(f'нет полных свежих данных {message}')
        elif message == 'SCALED_PRESSURE' and sample['press_abs'] <= 0:
            failures.append('недостоверное давление барометра')
    imu = messages.get('RAW_IMU', {})
    pressure = messages.get('SCALED_PRESSURE', {})
    if isinstance(imu, dict):
        print('[IMU] аксель XYZ: ' + str([imu.get('xacc'), imu.get('yacc'), imu.get('zacc')]) +
              '; гироскоп XYZ: ' + str([imu.get('xgyro'), imu.get('ygyro'), imu.get('zgyro')]) +
              '; компас XYZ: ' + str([imu.get('xmag'), imu.get('ymag'), imu.get('zmag')]), flush=True)
    if isinstance(pressure, dict):
        print(f'[Барометр] Давление: {pressure.get("press_abs", "нет данных")} гПа', flush=True)
    battery = messages.get('BATT_MONITOR')
    if battery == 0:
        print('[Питание] Монитор аккумулятора отключён; напряжение и заряд неизвестны.', flush=True)
    elif battery is None:
        print('[Питание] Состояние монитора аккумулятора неизвестно.', flush=True)
    else:
        voltage = sensor.get('voltage_battery') if isinstance(sensor, dict) else None
        remaining = sensor.get('battery_remaining') if isinstance(sensor, dict) else None
        volts = f'{voltage / 1000:.2f} В' if isinstance(voltage, int) and 0 < voltage < 65535 else 'нет данных'
        charge = f'{remaining}%' if isinstance(remaining, int) and 0 <= remaining <= 100 else 'нет данных'
        print(f'[Питание] Напряжение: {volts}; остаток: {charge}.', flush=True)
    rc = messages.get('RC_CHANNELS')
    count = rc.get('chancount') if isinstance(rc, dict) else None
    rc_text = f'Активных каналов: {count}' if isinstance(count, int) else 'нет данных о каналах'
    print(f'[Пульт] {rc_text}; для бортового стендового теста пульт не обязателен.', flush=True)
    print('[Связь] Heartbeat полётнику БК передаёт во время теста; '
          'после завершения статус GCS-failsafe может измениться.', flush=True)
    print('[ESC] ' + ('Телеметрия получена при опросе.' if 'ESC_TELEMETRY_1_TO_4' in messages else
                       'Телеметрия оборотов при опросе не поступила.'), flush=True)
    cameras = video_devices()
    print('[Камера] ' + (', '.join(item['name'] + ' ' + item['device'] for item in cameras)
                         if cameras else 'USB-видеоустройство не обнаружено') +
          '; кадр не проверялся.', flush=True)
    for message in scan.get('status_text', []):
        print('[Полётник] Сообщение во время опроса: ' + str(message), flush=True)
    print('[Навигация] Камера, карта и точность положения в этом тесте не проверяются.', flush=True)
    print('[Датчик] Статус полётника не подтверждает точность калибровки.', flush=True)
    return failures


def board_run(run_id, inspect_only=False):
    """На Orange проверить оборудование и выполнить один защищённый цикл."""
    import preflight_scan
    import yaw_bench_v2 as yaw_bench

    started = time.monotonic()
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('другой предполётный тест уже выполняется') from error
        indicator = None
        scan_temperature = preflight_scan.temperature
        yaw_temperature = yaw_bench.temperature
        original_signal = yaw_bench.signal
        original_guard = yaw_bench.BenchGuard
        previous_alarm = signal.getsignal(signal.SIGALRM)

        def timeout_handler(_signum, _frame):
            """Прервать затянувшуюся проверку через обычный путь защиты."""
            raise CheckTimeout(f'время теста превысило {MAX_SECONDS} секунд')

        signal.signal(signal.SIGALRM, timeout_handler)
        signal.setitimer(signal.ITIMER_REAL, MAX_SECONDS)
        try:
            status(run_id, 'diagnostics')
            if board_model() != 'Orange Pi 5':
                raise RuntimeError('нужна Orange Pi 5')
            light_error = None
            if not inspect_only:
                try:
                    indicator = ProgressIndicator()
                    indicator.start()
                except (OSError, RuntimeError) as error:
                    light_error = f'нет ответа светофора: {error}'
                    print('[ОШИБКА] ' + light_error, flush=True)
                if not light_error:
                    def monitored_scan_temperature():
                        """Следить за зелёным индикатором во время опроса."""
                        indicator.beat()
                        return scan_temperature()
                    preflight_scan.temperature = monitored_scan_temperature
            scan = preflight_scan.scan()
            failures = inspect_equipment(scan)
            if light_error:
                failures.append(light_error)
            if failures:
                raise RuntimeError('; '.join(failures))
            if inspect_only:
                status(run_id, 'inspected', seconds=round(time.monotonic() - started, 1))
                return 0
            print('[Моторы] Отдельные моторные тесты пропущены.', flush=True)
            status(run_id, 'arm_throttle_yaw')

            def monitored_yaw_temperature():
                """Остановить управляющий цикл, если зелёный индикатор отказал."""
                indicator.beat()
                return yaw_temperature()

            def progress_signal(color, duration=1):
                """Вместо служебных синих импульсов поддерживать зелёный."""
                if color == 'blue':
                    indicator.beat(force=True)
                else:
                    original_signal(color, duration)

            class GuardWithIndicator(original_guard):
                """Остановить зелёный перед штатным аварийным DISARM."""
                def abort(self):
                    indicator.request_stop()
                    super().abort()

            yaw_bench.temperature = monitored_yaw_temperature
            yaw_bench.signal = progress_signal
            yaw_bench.BenchGuard = GuardWithIndicator
            captured = LogCopy(sys.stdout)
            with contextlib.redirect_stdout(captured):
                rc = yaw_bench.run_test(False, True)
            if rc != 0:
                raise RuntimeError('цикл ARM, газа, стиков или DISARM не завершился')
            if '[Итог] DISARM подтверждён.' not in captured.copy.getvalue():
                raise RuntimeError('DISARM не подтверждён')
            control_result(captured.copy.getvalue())
            indicator.beat(force=True)
            indicator.stop()
            original_signal('yellow', 5)
            status(run_id, 'complete', flight_ready=False, seconds=round(time.monotonic() - started, 1))
            return 0
        except (Exception, CheckTimeout) as error:
            signal.setitimer(signal.ITIMER_REAL, 0)
            if indicator is not None:
                indicator.stop()
            status(run_id, 'error', error=str(error))
            print('[ОШИБКА] ' + str(error), flush=True)
            if not inspect_only:
                try:
                    original_signal('red', 3)
                except (OSError, RuntimeError):
                    print('[ОШИБКА] Красный сигнал светофора не подтверждён.', flush=True)
            return 1
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm)
            preflight_scan.temperature = scan_temperature
            yaw_bench.temperature = yaw_temperature
            yaw_bench.signal = original_signal
            yaw_bench.BenchGuard = original_guard


def ssh(target, args, timeout=15):
    """Выполнить ограниченную SSH-команду и вернуть её текстовый ответ."""
    result = subprocess.run(['ssh', *SSH_OPTIONS, target, shlex.join(args)],
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'ошибка SSH')
    return result.stdout


def deploy(target):
    """Передать отдельную копию сценария на БК и сверить каждый файл."""
    expected = {name: hashlib.sha256((ROOT / 'onboard' / name).read_bytes()).hexdigest()
                for name in FILES}
    fingerprint = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()[:16]
    directory = REMOTE + '/tmp/check/app-' + fingerprint
    code = '''import fcntl,hashlib,json,os,sys
folder,lock,*names=sys.argv[1:]
os.makedirs(folder,exist_ok=True)
os.makedirs(os.path.dirname(lock),exist_ok=True)
with open(lock,'a') as guard:
 fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
 hashes={}
 for name in names:
  try:
   with open(os.path.join(folder,name),'rb') as f: hashes[name]=hashlib.sha256(f.read()).hexdigest()
  except FileNotFoundError: hashes[name]=None
 print(json.dumps(hashes))'''

    def installed():
        """Прочитать контрольные суммы только при свободной блокировке стенда."""
        try:
            value = json.loads(ssh(target, ['python3', '-c', code, directory, str(LOCK), *FILES], timeout=25))
        except ValueError as error:
            raise RuntimeError('неполный ответ проверки файлов Orange') from error
        if not isinstance(value, dict) or set(value) != set(FILES):
            raise RuntimeError('неполный список файлов Orange')
        return value

    if installed() != expected:
        result = subprocess.run(['scp', *SSH_OPTIONS, *(str(ROOT / 'onboard' / name) for name in FILES),
                                 target + ':' + directory + '/'],
                                capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or 'ошибка копирования на Orange')
        if installed() != expected:
            raise RuntimeError('контрольные суммы бортового сценария не совпадают')
        print('[БК] Отдельный сценарий записан и сверен.', flush=True)
    else:
        print('[БК] Бортовой сценарий уже сверен.', flush=True)
    return directory


def launch(target, directory, run_id):
    """Запустить цикл на БК независимо от продолжительности SSH-соединения."""
    logfile = shlex.quote(str(FOLDER / (run_id + '.log')))
    rcfile = shlex.quote(str(FOLDER / (run_id + '.rc')))
    args = [PYTHON, '-B', '-u', directory + '/check.py', '--board', run_id]
    shell = f'{shlex.join(args)}; code=$?; printf "%s\\n" "$code" > {rcfile}'
    command = f'nohup sh -c {shlex.quote(shell)} > {logfile} 2>&1 < /dev/null & echo $!'
    result = subprocess.run(['ssh', *SSH_OPTIONS, target, command], capture_output=True, text=True, timeout=15)
    if result.returncode or not result.stdout.strip().isdigit():
        raise RuntimeError('запуск не подтверждён: ' + result.stderr.strip())


def poll(target, run_id, offset):
    """Получить новый бортовой журнал и код завершения одного запуска."""
    code = '''import json,os,sys
base=sys.argv[1]; run=sys.argv[2]; offset=int(sys.argv[3])
out={'text':'','offset':offset,'state':None,'rc':None}
try:
 with open(os.path.join(base,run+'.log'),'rb') as f:
  f.seek(offset); data=f.read(); out['offset']=f.tell(); out['text']=data.decode('utf-8','replace')
except FileNotFoundError: pass
try:
 with open(os.path.join(base,run+'.status.json')) as f: out['state']=json.load(f)
except FileNotFoundError: pass
try:
 with open(os.path.join(base,run+'.rc')) as f: out['rc']=int(f.read().strip())
except FileNotFoundError: pass
print(json.dumps(out,ensure_ascii=False))'''
    try:
        value = json.loads(ssh(target, ['python3', '-c', code, str(FOLDER), run_id, str(offset)]))
    except ValueError as error:
        raise RuntimeError('неполный ответ чтения журнала Orange') from error
    if not isinstance(value, dict) or not isinstance(value.get('offset'), int):
        raise RuntimeError('некорректный ответ чтения журнала Orange')
    return value


def color_enabled():
    """Определить, нужно ли раскрашивать вывод для человека в терминале."""
    if os.environ.get('NO_COLOR'):
        return False
    if os.environ.get('AIVM_COLOR') == '1':
        return True
    return sys.stdout.isatty()


def color_code_for_line(line):
    """Выбрать ANSI-код цвета по смыслу строки журнала или доклада."""
    stripped = line.strip()
    if not stripped:
        return ''
    # Сначала критические ошибки и опасные состояния.
    if (stripped.startswith(('[ОШИБКА]', '[ОПАСНО]')) or
            'прерван или есть ошибка' in stripped or
            'ошибка по SYS_STATUS' in stripped or
            'не подтверждён' in stripped or
            'не подтверждено' in stripped or
            'нет подтверждения' in stripped or
            'не подтверждены' in stripped):
        return '1;31'
    # Предупреждения и ограничения, не являющиеся аварией.
    if (stripped.startswith('[ВНИМАНИЕ]') or
            'завершён с замечаниями' in stripped or
            'Готовность к вылету не подтверждена' in stripped or
            'отключён' in stripped or
            'не обнаружен' in stripped or
            'не проверена' in stripped or
            'не проверяются' in stripped or
            'не измеряются' in stripped or
            'не поступила' in stripped or
            'неизвестны' in stripped):
        return '1;33'
    # Успешные проверки и итоговый проход.
    if ('Стендовый тест: пройден' in stripped or
            'исправен по SYS_STATUS' in stripped or
            '[Итог] DISARM подтверждён' in stripped or
            '[ARM] подтверждён' in stripped or
            '[DISARM] подтверждён' in stripped or
            '[Газ] изменение команд выходам подтверждено' in stripped or
            '[Стик] левая и правая команды подтверждены' in stripped or
            'изменение команд есть' in stripped or
            stripped == '[Полётник] DISARM'):
        return '1;32'
    # Защита и момент армирования выделяем отдельно.
    if stripped.startswith('[ЗАЩИТА]') or stripped == '[ЭТАП] ARM.':
        return '1;35'
    # Подробные JSON-снимки приглушаем, чтобы не мешали читать ход теста.
    if stripped.startswith(('[ЗАПАС]', '[ВЫХОДЫ]', '[Результат]')):
        return '90'
    # Этапы, транспорт, БК и заголовок доклада.
    if stripped.startswith(('[ДОКЛАД]', '[ЭТАП]', '[UART]', '[БК]', '[Стенд]')):
        return '1;36'
    # Показания подсистем.
    if stripped.startswith(('[IMU]', '[Барометр]', '[Питание]', '[Пульт]', '[Связь]',
                            '[ESC]', '[Камера]', '[Навигация]', '[Светофор]',
                            '[Полётник]', '[Стик]', '[Датчик]', '[Моторы]')):
        return '36'
    return ''


def colorize_line(line):
    """Окрасить одну строку без изменения её смысла."""
    if not color_enabled():
        return line
    code = color_code_for_line(line)
    if not code:
        return line
    return f'\033[{code}m{line}\033[0m'


def colorize_chunk(text):
    """Построчно раскрасить фрагмент потока, сохранив исходные переводы строк."""
    if not color_enabled() or not text:
        return text
    out = []
    for part in text.splitlines(keepends=True):
        if part.endswith('\r\n'):
            body, ending = part[:-2], '\r\n'
        elif part.endswith('\n'):
            body, ending = part[:-1], '\n'
        else:
            body, ending = part, ''
        out.append(colorize_line(body) + ending)
    return ''.join(out)


def print_colored(line):
    """Вывести строку с учётом выбранного режима раскраски."""
    print(colorize_line(line), flush=True)


def print_prompt(text):
    """Окрасить приглашение к вводу, если включены цвета."""
    return f'\033[1;33m{text}\033[0m' if color_enabled() else text


def render_report(text, rc, run_id):
    """Вывести короткий доклад по фактам журнала, сохранив неопределённость."""
    import preflight_report

    report = preflight_report.parse(text)
    if report['run_id'] != run_id:
        print('\n[ДОКЛАД] Журнал текущего запуска не подтверждён.', flush=True)
        print('[DISARM] Состояние для этого запуска неизвестно.', flush=True)
        if '[ЭТАП] ARM.' in text:
            print('[ОПАСНО] Отключи аккумулятор; состояние полётника неизвестно.', flush=True)
        return False
    result = report['result'] if isinstance(report['result'], dict) else {}
    left_changed = output_changed(result, 'motor_delta_left_from_low')
    right_changed = output_changed(result, 'motor_delta_right_from_neutral')
    green_ack = any('ESP32 подтвердила сигнал green' in item['detail'] for item in report['lights'])
    complete = (rc == 0 and report['phase'] == 'complete' and
                report['arm_ack'] == 0 and report['disarm_confirmed'] and
                result.get('commanded_throttle_response') is True and
                result.get('stick_yaw_confirmed') is True and
                left_changed and right_changed and green_ack and not report['errors'])
    outcome = ('пройден' if complete else
               'завершён с замечаниями' if rc == 0 and report['phase'] == 'complete' else
               'прерван или есть ошибка')
    print('', flush=True)
    print_colored('[ДОКЛАД] Стендовый тест: ' + outcome + '.')
    for item in report['sensors']:
        print_colored('[Датчик] ' + item)
    print_colored('[ARM] ' + ('подтверждён полётником.' if '[ЭТАП] минимум.' in text
                               else 'не подтверждён.'))
    print_colored('[Газ] ' + ('изменение команд выходам подтверждено.' if result.get('commanded_throttle_response') is True
                               else 'нет подтверждения.'))
    print_colored('[Стик] ' + ('левая и правая команды подтверждены в RC-канале.' if result.get('stick_yaw_confirmed') is True
                                else 'обе команды не подтверждены.'))
    print_colored('[Выходы] При левом стике изменение команд ' +
                  ('есть' if left_changed else 'не подтверждено') + '; при правом — ' +
                  ('есть.' if right_changed else 'не подтверждено.'))
    initial_disarm = '[Полётник] DISARM' in text and '[ЭТАП] ARM.' not in text
    print_colored('[DISARM] ' + ('подтверждён.' if report['disarm_confirmed'] else
                                 'подтверждён до теста, ARM не выполнялся.' if initial_disarm else
                                 'не подтверждён!'))
    if '[ЭТАП] ARM.' in text and not report['disarm_confirmed']:
        print_colored('[ОПАСНО] Отключи аккумулятор; состояние полётника неизвестно.')
    print_colored('[Моторы] Обороты и физический отклик по выходным командам не измеряются.')
    for line in text.splitlines():
        if line.startswith(('[БК]', '[IMU]', '[Барометр]', '[Питание]', '[Пульт]', '[Связь]',
                            '[ESC]', '[Камера]', '[Навигация]')):
            print_colored(line)
    lights = any('ESP32 подтвердила сигнал' in item['detail'] for item in report['lights'])
    print_colored('[Светофор] ' + ('ESP32 ответила; видимость диодов не проверена.' if lights else
                                   'подтверждения ответа нет.'))
    for error in report['errors']:
        print_colored('[ОШИБКА] ' + error)
    print_colored('[Полёт] Готовность к вылету не подтверждена: точность калибровки и навигация не проверены.')
    return complete


def watch(target, run_id):
    """Читать журнал до окончания, учитывая поздний ответ аварийной защиты."""
    offset = 0
    parts = []
    start = time.monotonic()
    seen = False
    guard_deadline = None
    while True:
        item = poll(target, run_id, offset)
        offset = item['offset']
        chunk = item.get('text', '')
        if chunk:
            parts.append(chunk)
            print(colorize_chunk(chunk), end='', flush=True)
        state = item.get('state')
        if isinstance(state, dict) and state.get('run_id') == run_id:
            seen = True
        if item.get('rc') is not None:
            text = ''.join(parts)
            armed_step = '[ЭТАП] ARM.' in text
            disarmed = '[Итог] DISARM подтверждён.' in text or '[ЗАЩИТА] Полётник подтвердил DISARM.' in text
            if armed_step and not disarmed:
                if guard_deadline is None:
                    guard_deadline = time.monotonic() + 15
                if time.monotonic() < guard_deadline:
                    time.sleep(1)
                    continue
            return 0 if render_report(text, item['rc'], run_id) else 1
        if not seen and time.monotonic() - start > 30:
            raise RuntimeError('бортовой процесс не сообщил о запуске')
        if time.monotonic() - start > MAX_SECONDS + 15:
            raise RuntimeError('нет подтверждённого завершения теста')
        time.sleep(1)


def main(argv=None):
    """Запустить один тест или возобновить чтение его бортового журнала."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--resume', help='продолжить чтение журнала по номеру запуска')
    parser.add_argument('--board', help=argparse.SUPPRESS)
    parser.add_argument('--inspect', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    run_id = args.board or args.inspect or args.resume
    if run_id and not valid_id(run_id):
        print('[ОШИБКА] Неверный номер запуска.', flush=True)
        return 1
    if args.board or args.inspect:
        try:
            return board_run(run_id, inspect_only=bool(args.inspect))
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            print('[ОШИБКА] ' + str(error), flush=True)
            return 1
    started = False
    try:
        from pilot import orange_target
        target = orange_target()
        if not args.resume:
            if not sys.stdin.isatty():
                raise RuntimeError('нужен терминал для подтверждения условий стенда')
            answer = input(print_prompt('Винты сняты, аккумулятор подключён, дрон закреплён и ты рядом с разъёмом? Введи готово: '))
            if answer.strip().lower() != 'готово':
                raise RuntimeError('условия стенда не подтверждены')
            directory = deploy(target)
            run_id = uuid.uuid4().hex
            print_colored(f'[БК] Номер запуска: {run_id}')
            # После отправки команды запуск может состояться даже при потере SSH-ответа.
            started = True
            launch(target, directory, run_id)
        else:
            started = True
        return watch(target, run_id)
    except (EOFError, KeyboardInterrupt, ImportError, OSError, RuntimeError,
            subprocess.SubprocessError, TypeError, ValueError) as error:
        print_colored(f'[ОШИБКА] {error}')
        if started and run_id:
            print_colored('[ВНИМАНИЕ] Просмотр прерван; бортовой процесс может продолжаться.')
            print_colored(f'[ВНИМАНИЕ] Возобновить просмотр: ./run check --resume {run_id}')
            print_colored('[ВНИМАНИЕ] Если DISARM неизвестен или моторы не остановились, отключи аккумулятор.')
        return 1


if __name__ == '__main__':
    sys.exit(main())
