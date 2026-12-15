"""Проверить защиту зависшего процесса на отдельном ArduPilot SITL."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import yaw_sim

ROOT = Path(__file__).resolve().parent.parent
WORKER = r'''
import sys, time
from pymavlink import mavutil
from bench_guard import BenchGuard

link = mavutil.mavlink_connection(sys.argv[1], baud=115200, source_system=255)
hb = link.wait_heartbeat(timeout=15)
if hb is None: raise RuntimeError('нет heartbeat модели')
target = (hb.get_srcSystem(), hb.get_srcComponent())
def hb_gcs():
    link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS, mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
def controls(throttle, yaw):
    link.mav.rc_channels_override_send(*target, 1500, 1500, throttle, yaw, 65535,65535,65535,65535)
deadline = time.monotonic() + 30
prearm = False
last_request = 0
while time.monotonic() < deadline:
    hb_gcs(); controls(1000, 1500)
    if time.monotonic() - last_request > 1:
        link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,0,1,0,0,0,0,0,0)
        last_request = time.monotonic()
    msg = link.recv_match(blocking=True, timeout=.1)
    if msg and msg.get_type() == 'STATUSTEXT': print('[SITL]', msg.text, flush=True)
    if msg and msg.get_type() == 'SYS_STATUS':
        bit = 268435456
        prearm = bool(msg.onboard_control_sensors_present & bit and msg.onboard_control_sensors_enabled & bit and msg.onboard_control_sensors_health & bit)
        if prearm: break
if not prearm: raise RuntimeError('модель не прошла PreArm')
link.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,0,1,0,0,0,0,0,0)
deadline = time.monotonic() + 15
armed = False
while time.monotonic() < deadline:
    hb_gcs(); controls(1000, 1500)
    msg = link.recv_match(blocking=True, timeout=.2)
    if msg and msg.get_type() == 'STATUSTEXT': print('[SITL]', msg.text, flush=True)
    if msg and msg.get_type() == 'COMMAND_ACK': print('[SITL] ACK', msg.command, msg.result, flush=True)
    if msg and msg.get_type() == 'HEARTBEAT' and msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
        armed = True
        break
if not armed: raise RuntimeError('модель не выполнила обычный ARM')
print('[SITL] ARM подтверждён', flush=True)
guard = BenchGuard(link, target, [1500,1500,1000,1500,65535,65535,65535,65535], timeout=1.5)
guard.start()
deadline = time.monotonic() + 3
while time.monotonic() < deadline:
    hb_gcs(); controls(1200, 1600); guard.beat(); time.sleep(.1)
print('[SITL] Имитирую зависание основного цикла', flush=True)
time.sleep(20)
'''

YAW_WORKER = r'''
import io, sys
from unittest.mock import patch
import yaw_bench
from bench_guard import BenchGuard
class Model:
    def read_bytes(self): return b'Orange Pi 5\0'
with patch.object(yaw_bench, 'Path', return_value=Model()), \
     patch.object(yaw_bench, 'find_port', return_value='tcp:127.0.0.1:' + sys.argv[1]), \
     patch.object(yaw_bench, 'temperature', return_value=25.0), \
     patch.object(yaw_bench, 'signal', side_effect=lambda *a: print('[SITL] LED', a, flush=True)), \
     patch.object(yaw_bench, 'signal_begin', return_value=(io.StringIO(), b'OK')), \
     patch.object(yaw_bench, 'signal_finish'), \
     patch.object(yaw_bench, 'BenchGuard', side_effect=lambda conn, target, channels, indicator=None: BenchGuard(conn, target, channels)), \
     patch.object(yaw_bench, 'READY_SECONDS', 3.0), \
     patch.object(yaw_bench, 'STAGE_SECONDS', 2.0):
    sys.exit(yaw_bench.run_test(False, True))
'''


class GuardSitlTest(unittest.TestCase):
    """Зависающий процесс управления и защитник делят только модельный канал."""

    def test_stalled_controller_is_disarmed(self):
        """Реальный бинарный SITL должен подтвердить DISARM после зависания клиента."""
        binary, defaults = yaw_sim.BINARIES['471'], yaw_sim.DEFAULTS
        if not binary.is_file() or not defaults.is_file():
            self.skipTest('нет локальной сборки ArduPilot SITL')
        base = ROOT / 'tmp' / 'guard-sim'
        base.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix='run-', dir=base))
        overrides = {'FRAME_CLASS': '1', 'FRAME_TYPE': '12', 'RC_OPTIONS': '1',
                     'ARMING_CHECK': '0', 'FS_THR_ENABLE': '0', 'FS_GCS_ENABLE': '0',
                     'SIM_ENGINE_FAIL': '15', 'SIM_ENGINE_MUL': '0'}
        lines = defaults.read_text().splitlines()
        kept = [line for line in lines if line.split() and line.split()[0].rstrip(',') not in overrides]
        config = folder / 'defaults.parm'
        config.write_text('\n'.join(kept + [f'{k} {v}' for k, v in overrides.items()]) + '\n')
        instance, port = yaw_sim.available_instance()
        log_path = folder / 'sitl.log'
        with log_path.open('w') as log:
            sim = subprocess.Popen([str(binary), '--model', 'quad', '--home=-35.363261,149.165230,584,0',
                                    '--instance', str(instance), '--defaults=' + str(config)],
                                   cwd=folder, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if sim.poll() is not None:
                        self.fail(f'SITL завершился: {log_path}')
                    if (f'SERIAL0 on TCP port {port}' in log_path.read_text(errors='replace')
                            and yaw_sim.owned_listener(sim.pid, port)):
                        break
                    time.sleep(.1)
                else:
                    self.fail(f'SITL не открыл собственный порт: {log_path}')
                env = os.environ.copy()
                env['PYTHONPATH'] = str(ROOT / 'onboard')
                # PTY-переход моделирует последовательный USB-порт Orange, а не только TCP.
                serial_port = folder / 'serial'
                bridge = subprocess.Popen(['socat', f'PTY,link={serial_port},raw,echo=0',
                                           f'TCP:127.0.0.1:{port}'],
                                          stdout=log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not serial_port.exists():
                        if bridge.poll() is not None:
                            self.fail('виртуальный последовательный порт закрылся')
                        time.sleep(.1)
                    if not serial_port.exists():
                        self.fail('виртуальный последовательный порт не создан')
                    result = subprocess.run([sys.executable, '-u', '-c', WORKER, str(serial_port)],
                                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
                finally:
                    bridge.terminate()
                    try:
                        bridge.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        bridge.kill()
                        bridge.wait(timeout=5)
                (folder / 'guard.log').write_text(result.stdout + result.stderr)
                self.assertEqual(result.returncode, -9, result.stdout + result.stderr)
                self.assertIn('[SITL] ARM подтверждён', result.stdout)
                self.assertIn('Имитирую зависание', result.stdout)
                self.assertIn('Полётник подтвердил DISARM', result.stdout)
            finally:
                sim.terminate()
                try:
                    sim.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    sim.kill()
                    sim.wait(timeout=5)

    def test_powered_sequence_in_sitl(self):
        """Весь защищённый цикл ARM, газ, повороты и DISARM на модели ArduPilot."""
        binary, defaults = yaw_sim.BINARIES['471'], yaw_sim.DEFAULTS
        if not binary.is_file() or not defaults.is_file():
            self.skipTest('нет локальной сборки ArduPilot SITL')
        base = ROOT / 'tmp' / 'guard-sim'
        base.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix='yaw-', dir=base))
        overrides = {'FRAME_CLASS': '1', 'FRAME_TYPE': '12', 'RC_OPTIONS': '33',
                     'ARMING_SKIPCHK': '64', 'FS_THR_ENABLE': '0', 'FS_GCS_ENABLE': '5',
                     'FS_GCS_TIMEOUT': '5', 'FS_OPTIONS': '0', 'RC_OVERRIDE_TIME': '3',
                     'SIM_ENGINE_FAIL': '15', 'SIM_ENGINE_MUL': '0'}
        for n in range(1, 5):
            overrides.update({f'RC{n}_MIN': '1100', f'RC{n}_MAX': '1900',
                              f'RC{n}_TRIM': '1100' if n == 3 else '1500',
                              f'RC{n}_REVERSED': '0', f'RC{n}_DZ': '30' if n == 3 else '20',
                              f'SERVO{n}_MIN': '1000', f'SERVO{n}_MAX': '2000'})
        kept = [line for line in defaults.read_text().splitlines()
                if line.split() and line.split()[0].rstrip(',') not in overrides]
        config = folder / 'defaults.parm'
        config.write_text('\n'.join(kept + [f'{k} {v}' for k, v in overrides.items()]) + '\n')
        instance, port = yaw_sim.available_instance()
        log_path = folder / 'sitl.log'
        with log_path.open('w') as log:
            sim = subprocess.Popen([str(binary), '--model', 'quad', '--home=-35.363261,149.165230,584,0',
                                    '--instance', str(instance), '--defaults=' + str(config)],
                                   cwd=folder, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if sim.poll() is not None:
                        self.fail(f'SITL завершился: {log_path}')
                    if (f'SERIAL0 on TCP port {port}' in log_path.read_text(errors='replace')
                            and yaw_sim.owned_listener(sim.pid, port)):
                        break
                    time.sleep(.1)
                else:
                    self.fail(f'SITL не открыл собственный порт: {log_path}')
                env = os.environ.copy()
                env['PYTHONPATH'] = str(ROOT / 'onboard')
                env['MAVLINK20'] = '1'
                result = subprocess.run([sys.executable, '-u', '-c', YAW_WORKER, str(port)],
                                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=100)
                (folder / 'yaw.log').write_text(result.stdout + result.stderr)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('[ЗАЩИТА] Сторожевой процесс запущен до ARM', result.stdout)
                self.assertIn('DISARM подтверждён', result.stdout)
                self.assertIn('"commanded_throttle_response": true', result.stdout)
                self.assertIn('"commanded_yaw_response": true', result.stdout)
            finally:
                sim.terminate()
                try:
                    sim.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    sim.kill()
                    sim.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
