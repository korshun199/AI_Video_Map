#!/usr/bin/env python3
"""Экспериментальная проверка рыскания; запуск с питанием заблокирован."""

import argparse
import json
import math
from pathlib import Path
import socket
import statistics
import time
from fc_snapshot import temperature
from heartbeat import ControlFreshness, HeartbeatGate, find_port, parent_lost, read_profile, verify_profile
from bench_guard import BenchGuard

READY_SECONDS = 7.0
STAGE_SECONDS = 3.0
YAW_SECONDS = 5.0


def output_headroom(samples, limits):
    """Вычислить максимумы свежих команд и запас до аварийных пределов."""
    if not samples or len(limits) != 4 or any(len(row) != 4 for row in samples):
        raise ValueError('нет полного набора команд выходам для расчёта запаса')
    peaks = [max(row[index] for row in samples) for index in range(4)]
    return {'samples': len(samples), 'peaks': peaks,
            'limits': list(limits),
            'headroom': [limit - peak for limit, peak in zip(limits, peaks)]}


def powered_yaw_step(deadzone, maximum):
    """Выбрать ранее проверенную ограниченную команду за мёртвой зоной."""
    if deadzone < 0 or maximum < 10 or deadzone >= maximum:
        raise RuntimeError('малая команда поворота не выходит из мёртвой зоны')
    return maximum


def signal(color, duration=1):
    """Подать сигнал ESP32 напрямую по локальному PPP и проверить ответ."""
    message = f'msg {color} {duration} 3'.encode('ascii')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.settimeout(1.5)
        sender.sendto(message, ('192.168.11.1', 41414))
        reply, peer = sender.recvfrom(128)
    if peer[0] != '192.168.11.1' or reply != b'OK ' + message:
        raise RuntimeError('светофор не подтвердил сигнал')
    print(f'[Светофор] ESP32 подтвердила сигнал {color}, {duration} с; видимость не проверена.', flush=True)


def signal_begin(color):
    """Начать сигнал без паузы управления между короткими поворотами."""
    message = f'msg {color} 1 3'.encode('ascii')
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sender.settimeout(1.5)
    try:
        sender.sendto(message, ('192.168.11.1', 41414))
    except BaseException:
        sender.close()
        raise
    return sender, message


def signal_finish(pending):
    """После DISARM проверить ответ на асинхронный сигнал."""
    sender, message = pending
    try:
        reply, peer = sender.recvfrom(128)
        if peer[0] != '192.168.11.1' or reply != b'OK ' + message:
            raise RuntimeError('светофор не подтвердил сигнал поворота')
        print('[Светофор] ESP32 подтвердила сигнал поворота; видимость не проверена.', flush=True)
    finally:
        sender.close()


def run_test(watch_parent=False, powered=False):
    """Выполнить один цикл ARM, выходы, DISARM без смены параметров полётника."""
    from pymavlink import mavutil

    # Отдельный силовой сценарий; запускать только после подтверждения условий.
    if not powered:
        raise RuntimeError('Этот отдельный сценарий предназначен для силового стенда')
    guarded = True
    model = Path('/proc/device-tree/model').read_bytes().replace(b'\x00', b'').decode()
    if model != 'Orange Pi 5':
        raise RuntimeError('нужна Orange Pi 5')
    maximum = temperature()
    conn = mavutil.mavlink_connection(find_port(), baud=115200, source_system=250, autoreconnect=False)
    target = None
    arm_sent = False
    disarmed = False
    channels = [65535] * 8
    throttle_channel = None
    throttle_min = None
    owned_channels = []
    guard = None
    output_limits = []
    pending_signal = None
    try:
        initial = conn.wait_heartbeat(timeout=8)
        if (initial is None or initial.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA or
                initial.type != mavutil.mavlink.MAV_TYPE_QUADROTOR or initial.custom_mode != 0 or
                initial.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            raise RuntimeError('нужен разоружённый ArduCopter в Stabilize')
        target = (initial.get_srcSystem(), initial.get_srcComponent())
        conn.mav.srcSystem = verify_profile(read_profile(conn, target, mavutil))
        gate = HeartbeatGate(time.monotonic())
        latest_heartbeat = 0.0
        armed = False
        prearm = False
        ground = False
        status_at = ground_at = 0.0
        samples = []
        rc_samples = []
        last_request = last_control = 0.0
        freshness = ControlFreshness(command_timeout=.5, feedback_timeout=1.5)
        collecting = False
        collect_started = 0.0
        warning = False

        def update(timeout, output=False):
            """Однократно обработать входящие данные, связь и температуру."""
            nonlocal latest_heartbeat, armed, prearm, ground, status_at, ground_at, maximum, warning
            if watch_parent and parent_lost():
                raise RuntimeError('канал запуска закрыт')
            if guard is not None:
                guard.beat()
            msg = conn.recv_match(blocking=True, timeout=timeout)
            now = time.monotonic()
            fc_seen = False
            if msg is not None and (msg.get_srcSystem(), msg.get_srcComponent()) == target:
                kind = msg.get_type()
                if kind == 'HEARTBEAT':
                    if msg.custom_mode != 0:
                        raise RuntimeError('полётник вышел из Stabilize')
                    armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    if armed and not arm_sent:
                        raise RuntimeError('неожиданный ARM')
                    latest_heartbeat = now
                    fc_seen = True
                elif kind == 'SYS_STATUS':
                    bit = 268435456
                    status_at = now
                    prearm = bool(msg.onboard_control_sensors_present & bit and
                                  msg.onboard_control_sensors_enabled & bit and
                                  msg.onboard_control_sensors_health & bit)
                elif kind == 'EXTENDED_SYS_STATE':
                    ground_at = now
                    ground = msg.landed_state == mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND
                elif output and kind == 'SERVO_OUTPUT_RAW' and msg.port == 0:
                    freshness.record_feedback(now)
                    values = [msg.servo1_raw, msg.servo2_raw, msg.servo3_raw, msg.servo4_raw]
                    if guarded and any(value > limit for value, limit in zip(values, output_limits)):
                        raise RuntimeError(f'превышен стендовый предел команд моторам: {values}')
                    samples.append((now, values))
                elif kind == 'RC_CHANNELS':
                    rc_samples.append(msg)
                elif kind == 'STATUSTEXT' and msg.text:
                    print(f'[Полётник] {msg.text}', flush=True)
                elif kind == 'COMMAND_ACK' and msg.command == mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
                    print(f'[Полётник] Ответ ARM/DISARM: {msg.result}', flush=True)
                    if not armed and msg.result not in (mavutil.mavlink.MAV_RESULT_ACCEPTED,
                                                       mavutil.mavlink.MAV_RESULT_IN_PROGRESS):
                        raise RuntimeError('команда ARM или DISARM отклонена')
            maximum = max(maximum, temperature())
            if maximum >= 65 and not warning:
                print(f'[ВНИМАНИЕ] Температура Orange {maximum:.1f} °C.', flush=True)
                warning = True
            healthy = not collecting or now - collect_started < 1.5 or freshness.healthy(now)
            if gate.tick(now, fc_seen, healthy, maximum):
                conn.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                        mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                                        mavutil.mavlink.MAV_STATE_ACTIVE)
            return msg

        def read_parameter(name):
            """Прочитать параметр, продолжая проверку состояния и heartbeat."""
            for _ in range(3):
                conn.mav.param_request_read_send(*target, name.encode(), -1)
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    msg = update(.1)
                    if (msg and (msg.get_srcSystem(), msg.get_srcComponent()) == target
                            and msg.get_type() == 'PARAM_VALUE' and msg.param_id == name):
                        return msg.param_value
            raise RuntimeError('нет параметра ' + name)

        names = ('FRAME_CLASS', 'FRAME_TYPE', 'SERVO1_FUNCTION', 'SERVO2_FUNCTION',
                 'SERVO3_FUNCTION', 'SERVO4_FUNCTION', 'RC_OPTIONS', 'RC_OVERRIDE_TIME',
                 'RCMAP_ROLL', 'RCMAP_PITCH', 'RCMAP_THROTTLE', 'RCMAP_YAW')
        params = {name: read_parameter(name) for name in names}
        expected = {'FRAME_CLASS': 1, 'FRAME_TYPE': 12, 'SERVO1_FUNCTION': 33,
                    'SERVO2_FUNCTION': 34, 'SERVO3_FUNCTION': 35, 'SERVO4_FUNCTION': 36}
        if any(params.get(k) != v for k, v in expected.items()):
            raise RuntimeError('назначение моторов не соответствует проверенной конфигурации')
        if guarded:
            for number in range(1, 5):
                low = read_parameter(f'SERVO{number}_MIN')
                high = read_parameter(f'SERVO{number}_MAX')
                if not (900 <= low <= 1100 and 1900 <= high <= 2100 and high - low >= 800):
                    raise RuntimeError(f'неподходящий диапазон выхода SERVO{number}')
                # Аварийный предел выходного сигнала, а не процент оборотов мотора.
                output_limits.append(low + (high - low) * .30)
            print(f'[ЗАЩИТА] Предел команд выходам: {output_limits}', flush=True)
        if int(params['RC_OPTIONS']) & 2 or not 0 < params['RC_OVERRIDE_TIME'] <= 3:
            raise RuntimeError('MAVLink-управление выключено или его тайм-аут не ограничен')
        mapping = [int(params[k]) for k in ('RCMAP_ROLL', 'RCMAP_PITCH', 'RCMAP_THROTTLE', 'RCMAP_YAW')]
        if any(params[k] != int(params[k]) for k in ('RCMAP_ROLL', 'RCMAP_PITCH', 'RCMAP_THROTTLE', 'RCMAP_YAW')) or len(set(mapping)) != 4 or any(n < 1 or n > 8 for n in mapping):
            raise RuntimeError('некорректное назначение каналов')
        owned_channels = mapping
        calibration = {}
        for number in mapping:
            for suffix in ('MIN', 'MAX', 'TRIM', 'REVERSED', 'DZ'):
                key = f'RC{number}_{suffix}'
                calibration[key] = read_parameter(key)
            low, high = calibration[f'RC{number}_MIN'], calibration[f'RC{number}_MAX']
            trim, reverse = calibration[f'RC{number}_TRIM'], calibration[f'RC{number}_REVERSED']
            if not (800 <= low < high <= 2200 and high - low >= 400 and low <= trim <= high and reverse in (0, 1)):
                raise RuntimeError(f'неподходящая калибровка RC{number}')
        roll, pitch, throttle_channel, yaw_channel = mapping
        for number in (roll, pitch, yaw_channel):
            channels[number - 1] = int(calibration[f'RC{number}_TRIM'])
        t_low = int(calibration[f'RC{throttle_channel}_MIN'])
        t_high = int(calibration[f'RC{throttle_channel}_MAX'])
        t_reverse = bool(calibration[f'RC{throttle_channel}_REVERSED'])
        throttle_min = t_high if t_reverse else t_low
        throttle_deadzone = int(calibration[f'RC{throttle_channel}_DZ'])
        step = throttle_deadzone + 1 if guarded else min(40, max(1, (t_high - t_low) // 20))
        if guarded and not 0 <= throttle_deadzone < step <= 40:
            raise RuntimeError('малая команда газа не выходит из мёртвой зоны')
        throttle_test = throttle_min - step if t_reverse else throttle_min + step
        y_low = int(calibration[f'RC{yaw_channel}_MIN'])
        y_high = int(calibration[f'RC{yaw_channel}_MAX'])
        y_center = int(calibration[f'RC{yaw_channel}_TRIM'])
        yaw_deadzone = int(calibration[f'RC{yaw_channel}_DZ'])
        yaw_maximum = min(25 if guarded else 80, (y_high - y_low) // 10,
                          y_center - y_low, y_high - y_center)
        y_step = powered_yaw_step(yaw_deadzone, yaw_maximum) if guarded else yaw_maximum
        if y_step < 10:
            raise RuntimeError('нет диапазона для малого поворота')
        y_reverse = bool(calibration[f'RC{yaw_channel}_REVERSED'])
        left = y_center + y_step if y_reverse else y_center - y_step
        right = y_center - y_step if y_reverse else y_center + y_step
        channels[throttle_channel - 1] = throttle_min

        def send_controls(throttle, yaw):
            """Отправить ограниченные значения каналов на полётник."""
            channels[throttle_channel - 1] = throttle
            channels[yaw_channel - 1] = yaw
            conn.mav.rc_channels_override_send(*target, *channels)
            freshness.record_command(time.monotonic())

        def pump(seconds, throttle, yaw, need_armed, collect=False, break_on_state=False,
                 label=None, verify_stick=False):
            """Посылать команды и получать свежие данные в одном ограниченном цикле."""
            nonlocal last_request, last_control, collecting, collect_started
            start = time.monotonic()
            collecting = collect
            collect_started = start
            samples.clear()
            rc_samples.clear()
            # Новая команда выдаётся в начале этапа, а не спустя до 0,1 с.
            send_controls(throttle, yaw)
            last_control = time.monotonic()
            while time.monotonic() - start < seconds:
                now = time.monotonic()
                if now - last_control >= .1:
                    send_controls(throttle, yaw)
                    last_control = now
                if now - last_request >= (.1 if guarded and collect else .25):
                    for mid in ((1, 245, 36) if collect or guarded else (1, 245)):
                        conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                                   0, mid, 0, 0, 0, 0, 0, 0)
                    if verify_stick:
                        conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                                   0, 65, 0, 0, 0, 0, 0, 0)
                    last_request = now
                update(.1, output=collect or guarded)
                if break_on_state and armed == need_armed and latest_heartbeat >= start:
                    return []
                if collect and not armed:
                    raise RuntimeError('ARM потерян во время проверки выходов')
            if need_armed != armed or time.monotonic() - latest_heartbeat > 3:
                raise RuntimeError('состояние ARM не подтверждено')
            if verify_stick:
                received = [getattr(message, f'chan{yaw_channel}_raw', None) for message in rc_samples]
                matched = [value for value in received if isinstance(value, int) and abs(value - yaw) <= 5]
                if not matched:
                    raise RuntimeError(f'{label}: полётник не подтвердил команду стика RC{yaw_channel}')
                print(f'[Стик] {label}: RC{yaw_channel}={matched[-1]}, команда={yaw}', flush=True)
            if collect:
                recent = [row for stamp, row in samples if stamp >= time.monotonic() - 1.2]
                if len(recent) < 2:
                    raise RuntimeError('не получены свежие выходы полётника')
                if guarded:
                    # Лимит контролирует каждый отсчёт; медианы скрывают пики.
                    details = output_headroom([row for _, row in samples], output_limits)
                    details['stage'] = label
                    print('[ЗАПАС] ' + json.dumps(details, ensure_ascii=False), flush=True)
                collecting = False
                return [round(statistics.median(row[i] for row in recent), 1) for i in range(4)]
            return []

        print('[ЭТАП] Проверка готовности стенда.', flush=True)
        ready_deadline = time.monotonic() + 30
        ready = False
        while time.monotonic() < ready_deadline:
            pump(READY_SECONDS, throttle_min, y_center, False)
            now = time.monotonic()
            if prearm and ground and now - status_at <= 2 and now - ground_at <= 2:
                ready = True
                break
        if not ready:
            raise RuntimeError('нет свежих подтверждений PreArm и положения на земле')
        signal('blue')
        if guarded:
            guard = BenchGuard(conn, target, channels.copy(), indicator=('192.168.11.1', 41414))
            guard.start()
            print('[ЗАЩИТА] Сторожевой процесс запущен до ARM.', flush=True)
        print('[ЭТАП] ARM.', flush=True)
        arm_sent = True
        conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 0, 0, 0, 0, 0, 0)
        pump(8, throttle_min, y_center, True, break_on_state=True)
        signal('blue')
        if guarded:
            # Сначала проверяем команды стика на минимальном газе, до проверки газа.
            # Между поворотами опускаем газ до минимума, затем возвращаем малый.
            stages = [('минимум', throttle_min, y_center, 1.5),
                      ('газ 1', (throttle_min + throttle_test) // 2, y_center, 0.8),
                      ('малый газ', throttle_test, y_center, 0.8),
                      ('влево', throttle_test, left, 0.8),
                      ('нейтраль', throttle_min, y_center, 1.0),
                      ('малый газ после', throttle_test, y_center, 0.8),
                      ('вправо', throttle_test, right, 0.8)]
        else:
            stages = [('минимум', throttle_min, y_center, STAGE_SECONDS),
                      ('малый газ', throttle_test, y_center, STAGE_SECONDS),
                      ('влево', throttle_test, left, YAW_SECONDS),
                      ('вправо', throttle_test, right, YAW_SECONDS)]
            stages.insert(-1, ('нейтраль', throttle_test, y_center, STAGE_SECONDS))
        results = {}
        for label, throttle, yaw, duration in stages:
            print(f'[ЭТАП] {label}.', flush=True)
            results[label] = {'rc_throttle': throttle, 'rc_yaw': yaw,
                              'outputs': pump(duration, throttle, yaw, True, collect=True, label=label,
                                              verify_stick=guarded and label in ('влево', 'вправо'))}
            print('[ВЫХОДЫ] ' + json.dumps({label: results[label]}, ensure_ascii=False), flush=True)
            # Во время силовых этапов не блокируем цикл управления ожиданием UDP.
            if not guarded:
                signal('blue')
        print('[ЭТАП] DISARM.', flush=True)
        collecting = False
        send_controls(throttle_min, y_center)
        deadline = time.monotonic() + 25
        last_disarm = 0.0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now - last_disarm >= 1:
                conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 0, 0, 0, 0, 0, 0, 0)
                last_disarm = now
            if now - last_control >= .1:
                send_controls(throttle_min, y_center)
                last_control = now
            if guarded and now - last_request >= .25:
                conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
                                           0, 36, 0, 0, 0, 0, 0, 0)
                last_request = now
            update(.1, output=guarded)
            if not armed and time.monotonic() - latest_heartbeat < 2:
                disarmed = True
                break
        if not disarmed:
            raise RuntimeError('DISARM не подтверждён')
        if guard is not None:
            guard.finish()
            guard = None
        if pending_signal is not None:
            signal_finish(pending_signal)
            pending_signal = None
        signal('blue')
        left_values = results['влево']['outputs']
        right_values = results['вправо']['outputs']
        minimum_values = results['минимум']['outputs']
        throttle_values = results['малый газ']['outputs']
        throttle_response = statistics.mean(throttle_values) - statistics.mean(minimum_values) > 5
        def delta(values):
            """Сравнить диагональные пары для подтверждённого типа рамы BF-X."""
            return (values[1] + values[2] - values[0] - values[3]) / 2
        left_delta, right_delta = delta(left_values), delta(right_values)
        neutral_delta = delta(results['нейтраль']['outputs'])
        if guarded:
            # Завершение обоих этапов означает подтверждённые RC_CHANNELS.
            response = None
            stick_confirmed = True
        else:
            response = left_delta < -5 and right_delta > 5
            stick_confirmed = None
        print('[Итог] DISARM подтверждён. Выходы не подтверждают вращение моторов.', flush=True)
        print('[Результат] ' + json.dumps({'stages': results, 'real_motors_verified': False,
                                          'powered_bench': powered,
                                          'left_delta': left_delta, 'right_delta': right_delta,
                                          'neutral_delta': neutral_delta, 'neutral_interpretation_verified': False,
                                          'orange_max_temperature_c': round(maximum, 1),
                                          'commanded_throttle_response': throttle_response,
                                          'commanded_yaw_response': response,
                                          'motor_delta_left_from_low': [a-b for a, b in zip(left_values, throttle_values)],
                                          'motor_delta_right_from_neutral': [a-b for a, b in zip(right_values, results['малый газ после']['outputs'])] if guarded else [a-b for a, b in zip(right_values, results['нейтраль']['outputs'])],
                                          'stick_yaw_confirmed': stick_confirmed}, ensure_ascii=False), flush=True)
        if not throttle_response:
            raise RuntimeError('изменение выходов на малый газ не подтверждено')
        if not guarded and not response:
            raise RuntimeError('изменение выходов на левый и правый поворот не подтверждено')
        return 0
    except BaseException as error:
        # Сообщить причину до передачи управления защитнику: он может завершить этот процесс.
        print(f'[ОШИБКА] Стендовый цикл: {error}', flush=True)
        raise
    finally:
        if pending_signal is not None:
            pending_signal[0].close()
        if guard is not None:
            guard.abort()
        if arm_sent and not disarmed and target:
            try:
                if throttle_channel is not None and throttle_min is not None:
                    channels[throttle_channel - 1] = throttle_min
                    conn.mav.rc_channels_override_send(*target, *channels)
                conn.mav.command_long_send(*target, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                                           0, 0, 0, 0, 0, 0, 0, 0)
                print('[ОШИБКА] Запрошен DISARM; обязательно проверить его отдельно.', flush=True)
            except (OSError, RuntimeError) as error:
                print(f'[ОШИБКА] Не удалось передать DISARM: {error}', flush=True)
        if target and owned_channels and (disarmed or not arm_sent):
            release = [65535] * 8
            for number in owned_channels:
                release[number - 1] = 0
            conn.mav.rc_channels_override_send(*target, *release)
        conn.close()


def main():
    """Выбрать стендовый режим без винтов и обработать отказ."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--no-battery', action='store_true')
    mode.add_argument('--powered-bench', action='store_true')
    parser.add_argument('--watch-parent', action='store_true')
    args = parser.parse_args()
    try:
        return run_test(args.watch_parent, args.powered_bench)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(f'[ОТКАЗ] {error}', flush=True)
        try:
            signal('red', 3)
        except (OSError, RuntimeError):
            print('[ОШИБКА] Красный сигнал светофора не подтверждён.', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
