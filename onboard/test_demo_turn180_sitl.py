#!/usr/bin/env python3
"""Полный прогон onboard/demo_turn180.py в ArduCopter SITL 4.7.1 без GPS.

Сценарий точно повторяет живой тест владельца:
1) пилот вручную армирует в STABILIZE и взлетает на ~3 м;
2) щёлкает RC6 (2000 -> 999) в GUIDED_NOGPS (20);
3) demo_turn180.py удерживает горизонт/высоту и плавно разворачивает дрон на 180°;
4) пилот щёлкает RC6 обратно (999 -> 2000) в STABILIZE и забирает управление.
"""

import json
import math
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time

from pymavlink import mavutil

from demo_turn180 import MODE_GUIDED_NOGPS, angle_diff_deg
from sf_one_channel_sim import owned_udp, select_udp_port
from yaw_sim import BINARIES, DEFAULTS, available_instance, owned_listener

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / 'tmp' / 'demo-turn180-sitl'

# Параметры SITL: полностью без GPS, одноканальный тумблер RC6 (STABILIZE <-> GUIDED_NOGPS).
SITL_PARAMS = {
    'FRAME_CLASS': '1',
    # Модель SITL --model quad использует стандартный порядок X (FRAME_TYPE=1).
    'FRAME_TYPE': '1',
    'GPS1_TYPE': '2',
    'SIM_GPS1_ENABLE': '0',
    'EK3_SRC1_POSXY': '0',
    'EK3_SRC1_VELXY': '0',
    'EK3_SRC1_VELZ': '0',
    'FLTMODE_CH': '6',
    'FLTMODE1': str(MODE_GUIDED_NOGPS),  # RC6 ~ 999 -> GUIDED_NOGPS
    'FLTMODE2': '0',
    'FLTMODE3': '0',
    'FLTMODE4': '0',
    'FLTMODE5': '0',
    'FLTMODE6': '0',
    'RC_OPTIONS': '32',
    'RC_OVERRIDE_TIME': '3',
    'FS_THR_ENABLE': '0',
    'FS_GCS_ENABLE': '0',
    'GUID_OPTIONS': '0',
    'MOT_THST_HOVER': '0.39',
    'MOT_HOVER_LEARN': '2',
    'ARMING_SKIPCHK': '0',
    'BRD_SAFETY_DEFLT': '0',
    'SERIAL1_PROTOCOL': '2',
}


def prepare_defaults(folder):
    """Сформировать локальный файл параметров SITL без GPS."""
    if not DEFAULTS.is_file():
        raise RuntimeError(f'не найден {DEFAULTS}')
    defaults = folder / 'defaults-turn180.parm'
    lines = DEFAULTS.read_text().splitlines()
    kept = [
        line for line in lines
        if line.split() and line.split()[0].rstrip(',') not in SITL_PARAMS
    ]
    extra = [f'{k} {v}' for k, v in SITL_PARAMS.items()]
    defaults.write_text('\n'.join(kept + extra) + '\n', encoding='utf-8')
    return defaults


def send_rc(receiver, udp_port, thr=1000, rc6=2000, link=None):
    """Отправить 8 виртуальных RC-каналов в SITL (UDP + RC override для надёжности)."""
    channels = (1500, 1500, int(thr), 1500, 1500, int(rc6), 1000, 1000)
    receiver.sendto(struct.pack('<8H', *channels), ('127.0.0.1', udp_port))
    if link is not None:
        link.mav.rc_channels_override_send(1, 1, *channels)


def drain(link, state):
    """Вычитать свежие сообщения SITL и обновить словарь состояния."""
    while True:
        msg = link.recv_match(blocking=False)
        if msg is None:
            break
        t = msg.get_type()
        if t == 'HEARTBEAT' and msg.get_srcSystem() == 1:
            state['armed'] = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            state['mode'] = int(msg.custom_mode)
        elif t == 'ATTITUDE':
            state['roll'] = math.degrees(msg.roll)
            state['pitch'] = math.degrees(msg.pitch)
            state['yaw'] = float(msg.yaw)
        elif t == 'VFR_HUD':
            state['alt'] = float(msg.alt)
            state['climb'] = float(msg.climb)
        elif t == 'GLOBAL_POSITION_INT':
            state['rel_alt'] = float(msg.relative_alt) / 1000.0
        elif t == 'RC_CHANNELS':
            state['rc6_seen'] = int(msg.chan6_raw)
        elif t == 'EXTENDED_SYS_STATE':
            state['landed'] = int(msg.landed_state)
        elif t == 'SERVO_OUTPUT_RAW':
            state['s1'] = int(msg.servo1_raw)
        elif t == 'STATUSTEXT':
            state['texts'].append(msg.text)


def wait_for(link, receiver, udp_port, state, predicate, timeout_s, thr_fn, rc6=2000):
    """Крутить цикл телеметрии и RC до выполнения условия."""
    deadline = time.monotonic() + timeout_s
    next_rc = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_rc:
            send_rc(receiver, udp_port, thr=thr_fn(state), rc6=rc6, link=link)
            next_rc = now + 0.05
        drain(link, state)
        if predicate(state):
            return True
        time.sleep(0.02)
    return False


def main():
    """Запустить SITL без GPS и проверить полный сценарий demo_turn180.py."""
    binary = BINARIES['471']
    if not binary.is_file():
        raise RuntimeError(f'не найден собранный бинарник SITL arducopter: {binary}')

    RESULTS.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix='run-', dir=RESULTS))
    defaults = prepare_defaults(run_dir)
    instance, tcp_port = available_instance()
    second_tcp_port = tcp_port + 2
    udp_port = select_udp_port()
    sitl_log = run_dir / 'sitl.log'
    demo_log = run_dir / 'demo.log'
    sim = None
    demo = None
    link = None
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    state = {'armed': False, 'mode': -1, 'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0,
             'alt': 0.0, 'climb': 0.0, 'rel_alt': 0.0, 'rc6_seen': 0, 'landed': -1, 's1': 0, 'texts': []}

    try:
        print(f'[SITL] Запуск {binary.name} instance={instance} tcp={tcp_port}/{second_tcp_port} udp={udp_port}', flush=True)
        with sitl_log.open('w', encoding='utf-8') as log_f:
            sim = subprocess.Popen(
                [str(binary), '--model', 'quad', '--home=-35.363261,149.165230,584,0',
                 '--instance', str(instance), '--rc-in-port', str(udp_port),
                 '--defaults=' + str(defaults)],
                cwd=run_dir, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True,
            )
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if sim.poll() is not None:
                    raise RuntimeError(f'SITL завершился; см. {sitl_log}')
                if owned_listener(sim.pid, tcp_port):
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError('SITL не открыл основной TCP-порт SERIAL0')

            link = mavutil.mavlink_connection(f'tcp:127.0.0.1:{tcp_port}', source_system=254, autoreconnect=False)
            assert link.wait_heartbeat(timeout=20) is not None, 'нет heartbeat от SITL'

            # SERIAL1 (base+2) открывается после подключения SERIAL0.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if sim.poll() is not None:
                    raise RuntimeError(f'SITL завершился; см. {sitl_log}')
                if owned_listener(sim.pid, second_tcp_port):
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError(f'SITL не открыл второй TCP-порт SERIAL1 ({second_tcp_port})')
            for msg_id, iv in ((mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE, 50000),
                               (mavutil.mavlink.MAVLINK_MSG_ID_GLOBAL_POSITION_INT, 50000),
                               (mavutil.mavlink.MAVLINK_MSG_ID_VFR_HUD, 100000),
                               (mavutil.mavlink.MAVLINK_MSG_ID_RC_CHANNELS, 100000),
                               (mavutil.mavlink.MAVLINK_MSG_ID_EXTENDED_SYS_STATE, 200000),
                               (mavutil.mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW, 100000)):
                link.mav.command_long_send(1, 1, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                                           msg_id, iv, 0, 0, 0, 0, 0)

            # Ждём готовность EKF/ориентации/высоты (без GPS).
            required_ekf = (
                mavutil.mavlink.ESTIMATOR_ATTITUDE |
                mavutil.mavlink.ESTIMATOR_VELOCITY_VERT |
                mavutil.mavlink.ESTIMATOR_POS_VERT_ABS
            )
            state['ekf_flags'] = 0
            ekf_deadline = time.monotonic() + 45
            next_rc = 0.0
            next_req = 0.0
            while time.monotonic() < ekf_deadline:
                now = time.monotonic()
                if now >= next_rc:
                    send_rc(receiver, udp_port, thr=1000, rc6=2000)
                    next_rc = now + 0.05
                if now >= next_req:
                    link.mav.command_long_send(
                        1, 1, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0,
                        mavutil.mavlink.MAVLINK_MSG_ID_EKF_STATUS_REPORT,
                        0, 0, 0, 0, 0, 0,
                    )
                    next_req = now + 1.0
                while True:
                    m = link.recv_match(blocking=False)
                    if m is None:
                        break
                    if m.get_type() == 'EKF_STATUS_REPORT':
                        state['ekf_flags'] = int(m.flags)
                    else:
                        t = m.get_type()
                        if t == 'HEARTBEAT' and m.get_srcSystem() == 1:
                            state['armed'] = bool(m.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                            state['mode'] = int(m.custom_mode)
                        elif t == 'ATTITUDE':
                            state['roll'] = math.degrees(m.roll)
                            state['pitch'] = math.degrees(m.pitch)
                            state['yaw'] = float(m.yaw)
                        elif t == 'GLOBAL_POSITION_INT':
                            state['rel_alt'] = float(m.relative_alt) / 1000.0
                        elif t == 'STATUSTEXT':
                            state['texts'].append(m.text)
                if (state['ekf_flags'] & required_ekf) == required_ekf and any('yaw alignment complete' in x for x in state['texts']):
                    break
                time.sleep(0.05)
            # Даём EKF ещё пару секунд успокоиться после выравнивания.
            wait_for(link, receiver, udp_port, state, lambda s: False, 5.0, lambda s: 1000, rc6=2000)
            print(f'[SITL] До ARM: mode={state["mode"]}, ekf_flags={state["ekf_flags"]}, '
                  f'yaw={math.degrees(state["yaw"]):.1f}°, rel_alt={state["rel_alt"]:.2f} м', flush=True)

            # Запускаем нашу бортовую программу на втором TCP-порте SITL.
            demo_cmd = [
                sys.executable, '-B', '-u', str(ROOT / 'onboard' / 'demo_turn180.py'),
                '--port', f'tcp:127.0.0.1:{second_tcp_port}',
                '--no-led', '--rc6-min', '800', '--rc6-max', '1200',
                '--yaw-deg', '180', '--yaw-rate', '30', '--settle-sec', '1.0',
                '--max-sessions', '1', '--log', str(demo_log),
            ]
            demo = subprocess.Popen(demo_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            time.sleep(3.5)
            if demo.poll() is not None:
                out = demo.stdout.read() if demo.stdout else ''
                raise RuntimeError(f'demo_turn180 завершился раньше времени: {out}')

            # 1. Пилот армирует в STABILIZE (RC6=2000). Повторяем до 25 с, пока SITL закончит прогрев IMU.
            arm_deadline = time.monotonic() + 25.0
            armed_ok = False
            while time.monotonic() < arm_deadline and not armed_ok:
                link.mav.command_long_send(1, 1, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 0, 0, 0, 0, 0, 0)
                armed_ok = wait_for(link, receiver, udp_port, state, lambda s: s['armed'], 2.5, lambda s: 1000, rc6=2000)
            if not armed_ok:
                raise RuntimeError(f'SITL не заармился; texts={state["texts"][-5:]}')
            print('[ПИЛОТ] ARM подтверждён в STABILIZE.', flush=True)

            # 2. Пилот плавно взлетает в STABILIZE на ~5 м и выравнивает вертикальную скорость (vz ≈ 0).
            # Внимание: используем ALT_HOLD-подобный плавный ПД-регулятор газа пилота только для выхода в спокойное висение.
            def pilot_thr(s):
                err = 5.0 - s['rel_alt']
                return max(1150, min(1750, int(1460 + err * 120 - s['climb'] * 180)))

            climbed = wait_for(link, receiver, udp_port, state, lambda s: max(s['rel_alt'], s['alt'] - 584.0) >= 4.0, 22, pilot_thr, rc6=2000)
            if not climbed:
                raise RuntimeError(
                    f'не удалось набрать высоту: rel_alt={state["rel_alt"]:.2f} м, '
                    f'vfr_alt={state["alt"]:.2f} м, armed={state["armed"]}, mode={state["mode"]}, '
                    f'texts={state["texts"][-5:]}'
                )
            # Даём 4 с на спокойное висение перед переключением.
            wait_for(link, receiver, udp_port, state, lambda s: False, 4.0, pilot_thr, rc6=2000)
            hover_pwm = pilot_thr(state)
            start_yaw = state['yaw']
            start_alt = state['rel_alt']
            print(f'[ПИЛОТ] Вишу вручную: rel_alt={start_alt:.2f} м, vz={state["climb"]:.2f} м/с, yaw={math.degrees(start_yaw):.1f}°, hover_pwm={hover_pwm}, s1={state["s1"]}', flush=True)

            # 3. Пилот щёлкает RC6 -> 999 (GUIDED_NOGPS = 20)!
            switched = wait_for(link, receiver, udp_port, state, lambda s: s['mode'] == MODE_GUIDED_NOGPS,
                                5, lambda s: hover_pwm, rc6=999)
            if not switched:
                raise RuntimeError(f'не переключился в GUIDED_NOGPS: mode={state["mode"]}')
            print('[ПИЛОТ] Щёлкнул RC6=999 -> GUIDED_NOGPS! Отдаю управление программе.', flush=True)

            # 4. Наблюдаем работу demo_turn180.py (~9.5 с: 1 с стаб + 6 с поворот + 2.5 с удержание).
            alts = [start_alt]
            max_roll = 0.0
            max_pitch = 0.0
            end_t = time.monotonic() + 9.5
            next_print = 0.0
            while time.monotonic() < end_t:
                now = time.monotonic()
                send_rc(receiver, udp_port, thr=1500, rc6=999, link=link)
                drain(link, state)
                alts.append(state['rel_alt'])
                max_roll = max(max_roll, abs(state['roll']))
                max_pitch = max(max_pitch, abs(state['pitch']))
                if now >= next_print:
                    print(f'  [t] mode={state["mode"]} armed={state["armed"]} landed={state["landed"]} '
                          f'rc6={state["rc6_seen"]} s1={state["s1"]} '
                          f'alt={state["rel_alt"]:.2f} yaw={math.degrees(state["yaw"]):.1f}° '
                          f'r={state["roll"]:.1f} p={state["pitch"]:.1f}', flush=True)
                    next_print = now + 1.0
                time.sleep(0.05)

            after_yaw = state['yaw']
            after_alt = state['rel_alt']
            turned_deg = angle_diff_deg(after_yaw, start_yaw)
            print(f'[РЕЗУЛЬТАТ] Поворот={turned_deg:.1f}°, высота={start_alt:.2f}->{after_alt:.2f} м '
                  f'(мин {min(alts):.2f}, макс {max(alts):.2f}), макс |roll|={max_roll:.1f}°, |pitch|={max_pitch:.1f}°',
                  flush=True)
            if state['texts']:
                print('[STATUSTEXT]', state['texts'][-8:], flush=True)

            # 5. Пилот возвращает управление (RC6=2000 -> STABILIZE)!
            returned = wait_for(link, receiver, udp_port, state, lambda s: s['mode'] == 0,
                                5, pilot_thr, rc6=2000)
            if not returned:
                raise RuntimeError(f'не вернулся в STABILIZE: mode={state["mode"]}, rc6={state["rc6_seen"]}, texts={state["texts"][-5:]}')
            print('[ПИЛОТ] Щёлкнул RC6=2000 -> STABILIZE! Управление снова у меня.', flush=True)

            demo_rc = demo.wait(timeout=8)
            demo_out = demo.stdout.read() if demo.stdout else ''
            print('--- demo_turn180.py stdout ---\n' + demo_out.strip(), flush=True)

            turn_ok = abs(abs(turned_deg) - 180.0) <= 20.0
            alt_ok = (min(alts) >= start_alt - 1.5) and (max(alts) <= start_alt + 1.5)
            tilt_ok = max_roll <= 15.0 and max_pitch <= 15.0
            passed = (demo_rc == 0 and switched and returned and turn_ok and alt_ok and tilt_ok)

            report = {
                'passed': passed,
                'demo_rc': demo_rc,
                'switched_to_guided_nogps': switched,
                'returned_to_stabilize': returned,
                'start_yaw_deg': round(math.degrees(start_yaw), 1),
                'after_yaw_deg': round(math.degrees(after_yaw), 1),
                'turned_deg': round(turned_deg, 1),
                'start_alt_m': round(start_alt, 2),
                'after_alt_m': round(after_alt, 2),
                'alt_min_m': round(min(alts), 2),
                'alt_max_m': round(max(alts), 2),
                'max_abs_roll_deg': round(max_roll, 1),
                'max_abs_pitch_deg': round(max_pitch, 1),
                'turn_ok': turn_ok,
                'alt_ok': alt_ok,
                'tilt_ok': tilt_ok,
                'demo_log': str(demo_log),
                'sitl_log': str(sitl_log),
            }
            (run_dir / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            print('[ИТОГ] ' + json.dumps(report, ensure_ascii=False), flush=True)
            return 0 if passed else 2
    finally:
        receiver.close()
        if link is not None:
            link.close()
        for proc in (demo, sim):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


if __name__ == '__main__':
    sys.exit(main())
