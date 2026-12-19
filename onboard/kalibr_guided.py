#!/usr/bin/env python3
"""Отдельная стендовая запись камеры и IMU для калибровки."""
import os, json, statistics, threading, time, tempfile, signal, subprocess, argparse, shutil, select, sys
from pathlib import Path
import cv2
import serial
from pymavlink.dialects.v20 import ardupilotmega as mavlink

signal.signal(signal.SIGHUP, signal.SIG_IGN)
args = argparse.ArgumentParser(description='Стендовая запись камеры и IMU')
args.add_argument('--seconds', type=int, default=300, choices=range(30, 301), metavar='30..300')
options = args.parse_args()
base = Path('/home/work/AI_Video_Map1/tmp')
folder = Path(tempfile.mkdtemp(prefix='cam-imu-', dir=base))
camera = None
process = None
port = serial.Serial(port=None, baudrate=115200, timeout=0.02, dsrdtr=False, rtscts=False)
port.dtr = False
port.rts = False
ports = list(Path('/dev/serial/by-id').glob('usb-ArduPilot*'))
if len(ports) != 1:
    raise SystemExit('Ожидается один USB-порт ArduPilot')
port.port = str(ports[0])
parser = mavlink.MAVLink(None, srcSystem=250, srcComponent=191)
parser.robust_parsing = True
sender = mavlink.MAVLink(port, srcSystem=250, srcComponent=191)
messages = []
stop = threading.Event()
frames = []
camera_errors = []
prior = None
changed = False
system = component = None
result = {'directory': str(folder), 'restore': None}

def receive(timeout):
    deadline = time.monotonic() + timeout
    while not messages and time.monotonic() < deadline:
        data = port.read(max(1, min(port.in_waiting, 4096)))
        now = time.monotonic_ns()
        for msg in parser.parse_buffer(data) or []:
            if msg.get_type() != 'BAD_DATA':
                messages.append((now, msg))
    return messages.pop(0) if messages else (None, None)

def wait(predicate, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        _, msg = receive(.1)
        if msg is not None and predicate(msg):
            return msg
    raise RuntimeError('нет ожидаемого ответа полётника')

def command(code, p1, p2=0):
    sender.command_long_send(system, component, code, 0, p1, p2, 0, 0, 0, 0, 0)

def interval():
    command(mavlink.MAV_CMD_GET_MESSAGE_INTERVAL, 27)
    return int(wait(lambda m: m.get_type() == 'MESSAGE_INTERVAL' and m.message_id == 27 and m.get_srcSystem() == system).interval_us)

def set_rate(us):
    command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 27, us)
    ack = wait(lambda m: m.get_type() == 'COMMAND_ACK' and m.command == mavlink.MAV_CMD_SET_MESSAGE_INTERVAL and m.get_srcSystem() == system)
    if ack.result != 0:
        raise RuntimeError('SET_MESSAGE_INTERVAL отклонён: ' + str(ack.result))

def capture():
    global process
    try:
        with open(folder / 'v4l2.log', 'w') as log:
            process = subprocess.Popen(['stdbuf', '-oL', '-eL', 'v4l2-ctl', '-d', '/dev/video0', '--stream-mmap=4', '--stream-to=' + str(folder / 'video.yuyv'), '--verbose'], stdout=log, stderr=subprocess.STDOUT)
            code = process.wait(timeout=options.seconds + 20)
            if code not in (0, -signal.SIGINT):
                raise RuntimeError('v4l2-ctl завершился с кодом ' + str(code))
    except Exception as error:
        camera_errors.append(str(error))
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
    finally:
        stop.set()

worker = None
try:
    temp = int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) / 1000
    if temp >= 65:
        raise RuntimeError('температура >=65 °C')
    fmt = subprocess.check_output(['v4l2-ctl', '-d', '/dev/video0', '--get-fmt-video'], text=True)
    if '640/480' not in fmt or "'YUYV'" not in fmt:
        raise RuntimeError('Ожидался формат 640x480 YUYV: ' + fmt)
    if shutil.disk_usage(folder).free < 8 * 1024**3:
        raise RuntimeError('свободно менее 8 ГиБ для записи с паузами')
    port.open()
    hb = wait(lambda m: m.get_type() == 'HEARTBEAT' and m.autopilot == 3, 5)
    if hb.base_mode & 128:
        raise RuntimeError('полётник в ARM')
    system, component = hb.get_srcSystem(), hb.get_srcComponent()
    prior = interval()
    if prior == 0 or prior < -1:
        raise RuntimeError('исходный интервал не определён')
    changed = True
    set_rate(5000)
    worker = threading.Thread(target=capture)
    worker.start()
    print(json.dumps({'event':'recording','directory':str(folder),'limit_s':options.seconds}, ensure_ascii=False), flush=True)
    steps = []
    offsets = []
    imu = []
    pending = {}
    deadline = time.monotonic() + options.seconds
    next_sync = 0
    last_hb = time.monotonic()
    next_guard = 0
    while time.monotonic() < deadline and not stop.is_set():
        if time.monotonic() >= next_guard:
            if int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) >= 70000:
                raise RuntimeError('температура достигла 70 °C')
            if shutil.disk_usage(folder).free < 1024**3:
                raise RuntimeError('на диске осталось менее 1 ГиБ')
            next_guard = time.monotonic() + 2
        if select.select([sys.stdin], [], [], 0)[0]:
            text = sys.stdin.readline()
            if not text:
                raise RuntimeError('потерян канал управления записью')
            text = text.strip()
            if text == 'finish':
                break
            if text.startswith('mark '):
                entry = {'label': text[5:85], 'monotonic_ns': time.monotonic_ns()}
                steps.append(entry)
                print(json.dumps({'event':'mark','entry':entry},ensure_ascii=False),flush=True)
        if time.monotonic() >= next_sync:
            token = time.monotonic_ns()
            pending[token] = token
            sender.timesync_send(0, token)
            next_sync = time.monotonic() + .4
        now, msg = receive(.05)
        if time.monotonic() - last_hb > 3:
            raise RuntimeError('нет HEARTBEAT')
        if msg is None:
            continue
        if msg.get_type() == 'HEARTBEAT' and msg.get_srcSystem() == system:
            last_hb = time.monotonic()
            if msg.base_mode & 128:
                raise RuntimeError('полётник перешёл в ARM')
        if time.monotonic() - last_hb > 3:
            raise RuntimeError('нет HEARTBEAT')
        if msg.get_type() == 'RAW_IMU' and msg.get_srcSystem() == system:
            imu.append({'receive_monotonic_ns': now, 'time_usec': msg.time_usec, 'xacc': msg.xacc, 'yacc': msg.yacc, 'zacc': msg.zacc, 'xgyro': msg.xgyro, 'ygyro': msg.ygyro, 'zgyro': msg.zgyro})
        if msg.get_type() == 'TIMESYNC' and msg.tc1 and msg.ts1 in pending and msg.get_srcSystem() == system:
            t0 = pending.pop(msg.ts1)
            offsets.append({'rtt_ms': (now-t0)/1e6, 'fc_minus_local_ms': (msg.tc1-(t0+now)//2)/1e6})
    if process is not None and process.poll() is None:
        process.send_signal(signal.SIGINT)
    worker.join(timeout=8)
    stop.set()
    if worker.is_alive() or camera_errors:
        raise RuntimeError('ошибка камеры: ' + str(camera_errors))
    lines = (folder/'v4l2.log').read_text(errors='replace').splitlines()
    frames = [line for line in lines if line.startswith('cap dqbuf:')]
    (folder/'format.txt').write_text(fmt)
    if len(frames) < 30 or any('ts-monotonic, ts-src-soe' not in line for line in frames):
        raise RuntimeError('неполный поток или неожиданные флаги временных меток')
    (folder/'steps.json').write_text(json.dumps(steps,ensure_ascii=False,indent=2))
    (folder/'imu.json').write_text(json.dumps(imu))
    (folder/'timesync.json').write_text(json.dumps(offsets))
    best = sorted(offsets, key=lambda x:x['rtt_ms'])[:5]
    result.update({'frames':len(frames), 'imu':len(imu), 'sync_replies':len(offsets), 'best_rtt_ms':best[0]['rtt_ms'] if best else None, 'offset_fc_minus_local_ms_median_best5':statistics.median(x['fc_minus_local_ms'] for x in best) if best else None, 'camera_timestamp':'V4L2 monotonic SOE; строки и номера кадров в v4l2.log', 'imu_timestamp':'time_usec полётника', 'temperature_c':temp})
except Exception as error:
    result['error'] = str(error)
finally:
    stop.set()
    if process is not None and process.poll() is None:
        process.terminate()
    if worker is not None:
        worker.join(timeout=5)
    if changed and prior is not None and port.is_open:
        try:
            set_rate(prior)
            after = interval()
            result['restore'] = {'before_us':prior,'after_us':after,'ok':prior == after}
        except Exception as error:
            result['restore'] = {'ok':False,'error':str(error)}
    if port.is_open:
        port.close()
    print(json.dumps(result,ensure_ascii=False),flush=True)
if result.get('error') or not (result.get('restore') or {}).get('ok'):
    raise SystemExit(1)
