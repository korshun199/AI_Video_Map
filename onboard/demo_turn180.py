#!/usr/bin/env python3
"""Бортовой сценарий удержания горизонта/высоты и разворота на 180° в GUIDED_NOGPS.

Пилот сам армирует дрон, взлетает в ручном режиме (STABILIZE) и переключает
тумблер RC6 в GUIDED_NOGPS. Скрипт НИКОГДА не армирует, не дизармит, не меняет
режим полёта и не сажает дрон. При возврате тумблера пилотом отправка команд
прекращается мгновенно.
"""

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import socket
import sys
import time

os.environ.setdefault('MAVLINK20', '1')

# Номер режима ArduCopter: GUIDED_NOGPS (работает без GPS и позиции XY).
MODE_GUIDED_NOGPS = 20
# Бит GUID_OPTIONS: SetAttitudeTarget_ThrustAsThrust (если 1 — thrust это тяга, а не climb rate!).
GUID_OPT_THRUST_AS_THRUST = 1 << 3
# Маска SET_ATTITUDE_TARGET: игнорируем все 3 угловые скорости, передаём кватернион и thrust.
TYPE_MASK_ATTITUDE_AND_THRUST = 0b00000111
# Нейтральное значение thrust при выключенном бите SetAttitudeTarget_ThrustAsThrust = 0 м/с.
THRUST_HOLD_ALT = 0.5
# Светофор на ESP32 по PPP-линии Orange Pi <-> ESP32.
ESP_LED_ADDR = ('192.168.11.1', 41414)


def wrap_pi(angle_rad):
    """Нормализовать угол в диапазон [-pi, +pi]."""
    return (angle_rad + math.pi) % (2.0 * math.pi) - math.pi


def angle_diff_deg(target_rad, current_rad):
    """Вычислить кратчайшую разницу углов (target - current) в градусах."""
    return math.degrees(wrap_pi(target_rad - current_rad))


def quat_from_yaw(yaw_rad):
    """Построить единичный кватернион (w, x, y, z) для roll=0, pitch=0 и заданного yaw."""
    half = 0.5 * yaw_rad
    return [math.cos(half), 0.0, 0.0, math.sin(half)]


class LedBeacon:
    """Неблокирующий маяк светофора ESP32 (ошибка LED не влияет на управление)."""

    def __init__(self, enabled=True, addr=ESP_LED_ADDR):
        """Подготовить UDP-сокет, если светофор разрешён."""
        self.enabled = enabled
        self.addr = addr
        self.sock = None
        self.last_send = 0.0
        self.last_color = None
        if enabled:
            try:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.sock.setblocking(False)
            except OSError:
                self.sock = None

    def send(self, color, duration_s=1, period=2, force=False):
        """Отправить команду мигания без ожидания ответа, соблюдая паузу."""
        if not self.enabled or self.sock is None:
            return
        now = time.monotonic()
        if not force and color == self.last_color and now - self.last_send < 0.8:
            return
        payload = f'msg {color} {int(duration_s)} {int(period)}'.encode('ascii')
        try:
            self.sock.sendto(payload, self.addr)
            self.last_send = now
            self.last_color = color
        except OSError:
            # Сетевой сбой светофора не должен мешать контуру удержания.
            pass

    def close(self):
        """Закрыть UDP-сокет маяка."""
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


@dataclass
class Telemetry:
    """Последнее состояние полётного контроллера из MAVLink."""

    heartbeat_t: float = 0.0
    attitude_t: float = 0.0
    alt_t: float = 0.0
    rc_t: float = 0.0
    armed: bool = False
    custom_mode: int = -1
    roll_rad: float = 0.0
    pitch_rad: float = 0.0
    yaw_rad: float = 0.0
    alt_m: float = 0.0
    rc6_pwm: int = 0
    throttle_pct: int = 0


@dataclass
class SessionStats:
    """Сводка одного включения автомата пилотом."""

    start_t: float
    start_yaw_rad: float
    target_yaw_rad: float
    start_alt_m: float
    end_yaw_rad: float = 0.0
    end_alt_m: float = 0.0
    min_alt_m: float = 0.0
    max_alt_m: float = 0.0
    max_abs_roll_deg: float = 0.0
    max_abs_pitch_deg: float = 0.0
    packets_sent: int = 0
    reached_turn: bool = False
    exit_reason: str = ''

    def to_dict(self, now_t):
        """Сериализовать статистику для журнала JSON."""
        return {
            'duration_s': round(now_t - self.start_t, 2),
            'start_yaw_deg': round(math.degrees(self.start_yaw_rad), 1),
            'target_yaw_deg': round(math.degrees(self.target_yaw_rad), 1),
            'end_yaw_deg': round(math.degrees(self.end_yaw_rad), 1),
            'turned_deg': round(angle_diff_deg(self.end_yaw_rad, self.start_yaw_rad), 1),
            'start_alt_m': round(self.start_alt_m, 2),
            'end_alt_m': round(self.end_alt_m, 2),
            'alt_min_m': round(self.min_alt_m, 2),
            'alt_max_m': round(self.max_alt_m, 2),
            'max_abs_roll_deg': round(self.max_abs_roll_deg, 1),
            'max_abs_pitch_deg': round(self.max_abs_pitch_deg, 1),
            'packets_sent': self.packets_sent,
            'reached_turn': self.reached_turn,
            'exit_reason': self.exit_reason,
        }


def compute_cmd_yaw(start_yaw_rad, elapsed_turn_s, total_delta_rad, yaw_rate_rads):
    """Вычислить промежуточный курс для плавного разворота без рывка.

    Возвращает (cmd_yaw_rad, done).
    """
    total_abs = abs(total_delta_rad)
    if total_abs < 1e-6:
        return wrap_pi(start_yaw_rad), True
    sign = 1.0 if total_delta_rad >= 0.0 else -1.0
    step = max(0.0, elapsed_turn_s) * abs(yaw_rate_rads)
    if step >= total_abs:
        return wrap_pi(start_yaw_rad + total_delta_rad), True
    return wrap_pi(start_yaw_rad + sign * step), False


def rc6_allows(rc6_pwm, rc6_min, rc6_max):
    """Проверить, попадает ли RC6 в заданный диапазон автомата."""
    if rc6_min is None or rc6_max is None:
        return True
    return rc6_min <= rc6_pwm <= rc6_max


def update_telemetry(tel, msg, now, target_sys, target_comp):
    """Обновить снимок телеметрии из одного входящего пакета MAVLink."""
    if (msg.get_srcSystem(), msg.get_srcComponent()) != (target_sys, target_comp):
        return
    mtype = msg.get_type()
    if mtype == 'HEARTBEAT':
        tel.heartbeat_t = now
        tel.armed = bool(msg.base_mode & 128)  # MAV_MODE_FLAG_SAFETY_ARMED
        tel.custom_mode = int(msg.custom_mode)
    elif mtype == 'ATTITUDE':
        tel.attitude_t = now
        tel.roll_rad = float(msg.roll)
        tel.pitch_rad = float(msg.pitch)
        tel.yaw_rad = float(msg.yaw)
    elif mtype == 'VFR_HUD':
        tel.alt_t = now
        tel.alt_m = float(msg.alt)
        tel.throttle_pct = int(msg.throttle)
    elif mtype == 'GLOBAL_POSITION_INT':
        tel.alt_t = now
        tel.alt_m = float(msg.relative_alt) / 1000.0
    elif mtype == 'RC_CHANNELS':
        tel.rc_t = now
        tel.rc6_pwm = int(msg.chan6_raw)


def read_param(link, target, name, timeout_s=2.0):
    """Прочитать один параметр полётника (только чтение, без записи)."""
    from pymavlink import mavutil

    for _ in range(3):
        link.mav.param_request_read_send(*target, name.encode('ascii'), -1)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                    mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
            msg = link.recv_match(type='PARAM_VALUE', blocking=True, timeout=0.2)
            if (msg and (msg.get_srcSystem(), msg.get_srcComponent()) == target
                    and msg.param_id == name):
                return float(msg.param_value)
    return None


def request_streams(link, target):
    """Запросить регулярные потоки ATTITUDE, VFR_HUD, GLOBAL_POSITION_INT и RC_CHANNELS."""
    from pymavlink import mavutil

    # Дублируем классическим request_data_stream для совместимости с разными SERIAL-профилями.
    for stream_id, rate_hz in (
        (mavutil.mavlink.MAV_DATA_STREAM_EXTRA1, 15),
        (mavutil.mavlink.MAV_DATA_STREAM_EXTRA2, 10),
        (mavutil.mavlink.MAV_DATA_STREAM_POSITION, 10),
        (mavutil.mavlink.MAV_DATA_STREAM_RC_CHANNELS, 10),
    ):
        link.mav.request_data_stream_send(*target, stream_id, rate_hz, 1)

    # Интервалы в микросекундах: ATTITUDE 20 Гц, остальные 10 Гц.
    intervals = (
        (mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE, 50000),
        (mavutil.mavlink.MAVLINK_MSG_ID_VFR_HUD, 100000),
        (mavutil.mavlink.MAVLINK_MSG_ID_GLOBAL_POSITION_INT, 100000),
        (mavutil.mavlink.MAVLINK_MSG_ID_RC_CHANNELS, 100000),
    )
    for msg_id, interval_us in intervals:
        link.mav.command_long_send(
            *target, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
            msg_id, interval_us, 0, 0, 0, 0, 0,
        )


def log_line(text, log_file=None):
    """Вывести строку с меткой времени в консоль и при необходимости в файл."""
    stamp = time.strftime('%H:%M:%S')
    line = f'[{stamp}] {text}'
    print(line, flush=True)
    if log_file is not None:
        log_file.write(line + '\n')
        log_file.flush()


def send_attitude_hold(link, target, boot_ms, yaw_rad):
    """Отправить команду удержания горизонта, заданного yaw и нулевой вертикальной скорости."""
    q = quat_from_yaw(yaw_rad)
    link.mav.set_attitude_target_send(
        int(boot_ms) & 0xFFFFFFFF,
        target[0], target[1],
        TYPE_MASK_ATTITUDE_AND_THRUST,
        q,
        0.0, 0.0, 0.0,
        THRUST_HOLD_ALT,
    )


def run_selftest():
    """Проверить математику углов, кватернионов и логику шагов без подключения к порту."""
    assert abs(angle_diff_deg(math.pi, 0.0)) == 180.0
    assert abs(angle_diff_deg(math.radians(-170), math.radians(170)) - 20.0) < 1e-9
    q = quat_from_yaw(math.radians(90))
    norm = sum(x * x for x in q)
    assert abs(norm - 1.0) < 1e-9
    y1, d1 = compute_cmd_yaw(0.0, 0.0, math.pi, math.radians(30))
    assert abs(y1) < 1e-9 and not d1
    y2, d2 = compute_cmd_yaw(0.0, 3.0, math.pi, math.radians(30))
    assert abs(math.degrees(y2) - 90.0) < 1e-9 and not d2
    y3, d3 = compute_cmd_yaw(0.0, 6.0, math.pi, math.radians(30))
    assert abs(abs(math.degrees(y3)) - 180.0) < 1e-9 and d3
    assert rc6_allows(999, 800, 1200) and not rc6_allows(2000, 800, 1200)
    assert rc6_allows(2000, None, None)
    print('SELFTEST_OK')
    return 0


def parse_args(argv=None):
    """Разобрать аргументы командной строки."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', default='/dev/ttyS4', help='порт MAVLink (например /dev/ttyS4 или tcp:127.0.0.1:5760)')
    parser.add_argument('--baud', type=int, default=57600, help='скорость UART')
    parser.add_argument('--yaw-deg', type=float, default=180.0, help='угол разворота в градусах (+ по часовой)')
    parser.add_argument('--yaw-rate', type=float, default=30.0, help='скорость разворота в град/с')
    parser.add_argument('--settle-sec', type=float, default=1.0, help='пауза стабилизации перед разворотом, с')
    parser.add_argument('--rate-hz', type=float, default=10.0, help='частота отправки команд в GUIDED_NOGPS, Гц')
    parser.add_argument('--rc6-min', type=int, default=None, help='нижняя граница RC6 автомата (необязательно)')
    parser.add_argument('--rc6-max', type=int, default=None, help='верхняя граница RC6 автомата (необязательно)')
    parser.add_argument('--max-sessions', type=int, default=0, help='остановиться после N включений (0 = бесконечно)')
    parser.add_argument('--dry-run', action='store_true', help='только наблюдать и логировать, не слать SET_ATTITUDE_TARGET')
    parser.add_argument('--no-led', action='store_true', help='не слать команды светофору ESP32')
    parser.add_argument('--log', default='', help='путь к файлу журнала (дополнительно к консоли)')
    parser.add_argument('--selftest', action='store_true', help='проверить математику без порта')
    return parser.parse_args(argv)


def main(argv=None):
    """Запустить цикл ожидания и разворота на 180° в GUIDED_NOGPS."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()
    if args.yaw_rate <= 0.0 or args.yaw_rate > 90.0:
        raise SystemExit('yaw-rate должен быть в диапазоне (0, 90] град/с')
    if args.rate_hz < 4.0 or args.rate_hz > 25.0:
        raise SystemExit('rate-hz должен быть в диапазоне [4, 25] Гц')
    if (args.rc6_min is None) != (args.rc6_max is None):
        raise SystemExit('нужно задавать оба параметра --rc6-min и --rc6-max либо ни одного')

    from pymavlink import mavutil

    log_file = None
    if args.log:
        path = Path(args.log)
        path.parent.mkdir(parents=True, exist_ok=True)
        log_file = path.open('a', encoding='utf-8')

    led = LedBeacon(enabled=not args.no_led)
    link = None
    try:
        log_line(f'Подключение к {args.port} (baud={args.baud}, dry_run={args.dry_run})...', log_file)
        if args.port.startswith(('tcp:', 'udp:', 'udpin:', 'udpout:')):
            link = mavutil.mavlink_connection(args.port, source_system=255, source_component=191, autoreconnect=False)
        else:
            link = mavutil.mavlink_connection(args.port, baud=args.baud, source_system=255, source_component=191)

        deadline = time.monotonic() + 20.0
        hb = None
        while time.monotonic() < deadline and hb is None:
            link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                    mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
            hb = link.recv_match(type='HEARTBEAT', blocking=True, timeout=0.5)
        if hb is None:
            log_line('ОШИБКА: нет HEARTBEAT от полётника', log_file)
            return 1

        target = (hb.get_srcSystem(), hb.get_srcComponent())
        log_line(f'Связь установлена: sys={target[0]} comp={target[1]}', log_file)

        # Проверяем GUID_OPTIONS: нельзя работать с thrust=0.5, если включён сырой thrust.
        guid_opts = read_param(link, target, 'GUID_OPTIONS')
        if guid_opts is None:
            log_line('ОШИБКА: не удалось прочитать GUID_OPTIONS', log_file)
            return 1
        if int(guid_opts) & GUID_OPT_THRUST_AS_THRUST:
            log_line(f'ОШИБКА: GUID_OPTIONS={int(guid_opts)} содержит SetAttitudeTarget_ThrustAsThrust (бит 8). Выход.', log_file)
            return 2
        log_line(f'Проверка GUID_OPTIONS={int(guid_opts)}: OK (thrust=0.5 означает удержание высоты).', log_file)

        request_streams(link, target)
        t0 = time.monotonic()
        tel = Telemetry()
        update_telemetry(tel, hb, t0, target[0], target[1])

        state = 'WAIT'
        phase_t = 0.0
        stats = None
        sessions = 0
        next_hb = 0.0
        next_cmd = 0.0
        cmd_period = 1.0 / args.rate_hz
        total_delta_rad = math.radians(args.yaw_deg)
        yaw_rate_rads = math.radians(args.yaw_rate)

        log_line(
            f'Готов: жду ARMED + GUIDED_NOGPS(20)'
            + (f' + RC6=[{args.rc6_min}..{args.rc6_max}]' if args.rc6_min is not None else '')
            + f'. Разворот {args.yaw_deg:+.0f}° со скоростью {args.yaw_rate:.0f}°/с.',
            log_file,
        )

        while True:
            now = time.monotonic()
            # Читаем все накопившиеся пакеты, чтобы реакция на перехват была мгновенной.
            while True:
                msg = link.recv_match(blocking=False)
                if msg is None:
                    break
                update_telemetry(tel, msg, now, target[0], target[1])

            if now >= next_hb:
                link.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                        mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
                next_hb = now + 0.5

            att_fresh = (now - tel.attitude_t) <= 1.0
            hb_fresh = (now - tel.heartbeat_t) <= 2.0
            rc_ok = True if args.rc6_min is None else ((now - tel.rc_t) <= 1.0 and rc6_allows(tel.rc6_pwm, args.rc6_min, args.rc6_max))
            trigger = hb_fresh and att_fresh and tel.armed and (tel.custom_mode == MODE_GUIDED_NOGPS) and rc_ok

            if state == 'WAIT':
                if trigger:
                    state = 'HOLD_START'
                    phase_t = now
                    next_cmd = now
                    stats = SessionStats(
                        start_t=now,
                        start_yaw_rad=tel.yaw_rad,
                        target_yaw_rad=wrap_pi(tel.yaw_rad + total_delta_rad),
                        start_alt_m=tel.alt_m,
                        end_yaw_rad=tel.yaw_rad,
                        end_alt_m=tel.alt_m,
                        min_alt_m=tel.alt_m,
                        max_alt_m=tel.alt_m,
                    )
                    log_line(
                        f'АВТОМАТ ВКЛЮЧЁН: start_yaw={math.degrees(tel.yaw_rad):.1f}°, '
                        f'target_yaw={math.degrees(stats.target_yaw_rad):.1f}°, '
                        f'alt={tel.alt_m:.2f} м, rc6={tel.rc6_pwm}',
                        log_file,
                    )
                    led.send('green', duration_s=1, period=2, force=True)
            else:
                # Обновляем телеметрию прогона до проверки выхода.
                stats.end_yaw_rad = tel.yaw_rad
                stats.end_alt_m = tel.alt_m
                stats.min_alt_m = min(stats.min_alt_m, tel.alt_m)
                stats.max_alt_m = max(stats.max_alt_m, tel.alt_m)
                stats.max_abs_roll_deg = max(stats.max_abs_roll_deg, abs(math.degrees(tel.roll_rad)))
                stats.max_abs_pitch_deg = max(stats.max_abs_pitch_deg, abs(math.degrees(tel.pitch_rad)))

                if not trigger:
                    reason = (
                        'потеря HEARTBEAT' if not hb_fresh else
                        'потеря ATTITUDE' if not att_fresh else
                        'DISARM' if not tel.armed else
                        f'смена режима ({tel.custom_mode})' if tel.custom_mode != MODE_GUIDED_NOGPS else
                        f'RC6 вышел из диапазона ({tel.rc6_pwm})'
                    )
                    stats.exit_reason = reason
                    led.send('yellow', duration_s=3, period=1, force=True)
                    log_line('ПЕРЕХВАТ / ВЫХОД: ' + json.dumps(stats.to_dict(now), ensure_ascii=False), log_file)
                    state = 'WAIT'
                    stats = None
                    sessions += 1
                    if args.max_sessions and sessions >= args.max_sessions:
                        log_line(f'Завершено сессий: {sessions}. Выход.', log_file)
                        return 0
                else:
                    if state == 'HOLD_START':
                        cmd_yaw = stats.start_yaw_rad
                        led.send('green', duration_s=1, period=2)
                        if now - phase_t >= args.settle_sec:
                            state = 'TURNING'
                            phase_t = now
                            log_line(f'НАЧАЛО РАЗВОРОТА на {args.yaw_deg:+.0f}°...', log_file)
                    elif state == 'TURNING':
                        cmd_yaw, done = compute_cmd_yaw(
                            stats.start_yaw_rad, now - phase_t, total_delta_rad, yaw_rate_rads
                        )
                        led.send('green', duration_s=1, period=2)
                        if done:
                            state = 'HOLD_END'
                            phase_t = now
                            stats.reached_turn = True
                            log_line(
                                f'РАЗВОРОТ ЗАВЕРШЁН: yaw={math.degrees(tel.yaw_rad):.1f}° '
                                f'(цель {math.degrees(stats.target_yaw_rad):.1f}°). Держу горизонт и высоту.',
                                log_file,
                            )
                            led.send('yellow', duration_s=1, period=3, force=True)
                    else:  # HOLD_END
                        cmd_yaw = stats.target_yaw_rad
                        led.send('yellow', duration_s=1, period=3)

                    if now >= next_cmd:
                        if not args.dry_run:
                            send_attitude_hold(link, target, (now - t0) * 1000.0, cmd_yaw)
                        stats.packets_sent += 1
                        next_cmd = now + cmd_period

            time.sleep(0.01)
    except KeyboardInterrupt:
        log_line('Остановлено оператором (Ctrl+C).', log_file)
        return 0
    finally:
        led.close()
        if link is not None:
            link.close()
        if log_file is not None:
            log_file.close()


if __name__ == '__main__':
    sys.exit(main())
