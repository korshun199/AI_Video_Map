#!/usr/bin/env python3
"""Ограниченный стендовый heartbeat БК; не управляет ARM и двигателями."""

import argparse
import math
import select
from pathlib import Path
import subprocess
import sys
import time

from fc_snapshot import temperature


HEARTBEAT_PERIOD = 1.0
MAX_LOOP_GAP = 2.0
MAX_FC_AGE = 3.0


class ControlFreshness:
    """Оценивать свежесть команды и обратной связи без собственных потоков."""

    def __init__(self, command_timeout, feedback_timeout):
        if (not math.isfinite(command_timeout) or command_timeout <= 0 or
                not math.isfinite(feedback_timeout) or feedback_timeout <= 0):
            raise ValueError('нужны положительные интервалы свежести')
        self.command_timeout = command_timeout
        self.feedback_timeout = feedback_timeout
        self.command_at = None
        self.feedback_at = None

    def record_command(self, now):
        """Запомнить успешную отправку команды управления."""
        if not math.isfinite(now) or (self.command_at is not None and now < self.command_at):
            raise ValueError('некорректное время команды')
        self.command_at = now

    def record_feedback(self, now):
        """Запомнить получение свежей обратной связи."""
        if not math.isfinite(now) or (self.feedback_at is not None and now < self.feedback_at):
            raise ValueError('некорректное время обратной связи')
        self.feedback_at = now

    def healthy(self, now):
        """Вернуть False при неизвестном, будущем или устаревшем событии."""
        if not math.isfinite(now) or self.command_at is None or self.feedback_at is None:
            return False
        return (0 <= now - self.command_at <= self.command_timeout and
                0 <= now - self.feedback_at <= self.feedback_timeout)


class HeartbeatGate:
    """Разрешать heartbeat только при свежем полётнике и работающем цикле."""

    def __init__(self, now):
        self.last_tick = now
        self.last_fc = now
        self.last_send = now - HEARTBEAT_PERIOD

    def tick(self, now, fc_seen, control_ok, temp):
        """Проверить здоровье и вернуть True, когда пора передать heartbeat."""
        if not math.isfinite(now) or now < self.last_tick or now - self.last_tick > MAX_LOOP_GAP:
            raise RuntimeError('цикл БК остановился или задержался')
        if not control_ok:
            raise RuntimeError('цикл управления сообщил об ошибке')
        if not math.isfinite(temp) or temp < -40 or temp >= 70:
            raise RuntimeError('недопустимая температура БК')
        if fc_seen:
            self.last_fc = now
        if now - self.last_fc > MAX_FC_AGE:
            raise RuntimeError('устарел HEARTBEAT полётника')
        self.last_tick = now
        if now - self.last_send >= HEARTBEAT_PERIOD:
            self.last_send = now
            return True
        return False


def verify_profile(values):
    """Проверить профиль и получить единственный распознаваемый GCS system ID."""
    required = ('FS_GCS_ENABLE', 'FS_GCS_TIMEOUT', 'FS_OPTIONS',
                'MAV_GCS_SYSID', 'MAV_GCS_SYSID_HI')
    if any(name not in values or not math.isfinite(values[name]) for name in required):
        raise RuntimeError('неполный профиль GCS-failsafe')
    if values['FS_GCS_ENABLE'] != 5:
        raise RuntimeError('GCS-failsafe настроен не на LAND')
    if not 3 <= values['FS_GCS_TIMEOUT'] <= 10:
        raise RuntimeError('неподходящий тайм-аут GCS-failsafe')
    options = values['FS_OPTIONS']
    if options != int(options) or int(options) & (2 | 16):
        raise RuntimeError('FS_OPTIONS может скрыть GCS-failsafe')
    sysid = values['MAV_GCS_SYSID']
    high = values['MAV_GCS_SYSID_HI']
    if sysid != int(sysid) or high != int(high) or not 1 <= sysid <= 255 or not 0 <= high <= sysid:
        raise RuntimeError('GCS system ID не определён однозначно')
    return int(sysid)


def find_port():
    """Найти единственный USB-порт текущего TBF81 и отклонить занятый порт."""
    directory = Path('/dev/serial/by-id')
    # Допускаем рабочую прошивку и её вариант с аналоговым OSD.
    ports = sorted(port for pattern in ('usb-ArduPilot_AIVM-TBF81-QMC_*',
                                        'usb-ArduPilot_AIVM-TBF81-QMC-OSD_*')
                   for port in directory.glob(pattern))
    if len(ports) != 1:
        raise RuntimeError(f'USB-портов TBF81-QMC найдено: {len(ports)}')
    try:
        used = subprocess.run(['fuser', str(ports[0])], capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError('не удалось проверить занятость порта') from error
    if used.returncode != 1:
        raise RuntimeError('порт занят либо его занятость неизвестна')
    return str(ports[0])


def read_profile(connection, target, mavutil):
    """Считать параметры без записи; прервать проверку при ARM или перегреве."""
    names = ('FS_GCS_ENABLE', 'FS_GCS_TIMEOUT', 'FS_OPTIONS', 'MAV_GCS_SYSID', 'MAV_GCS_SYSID_HI')
    values = {}
    for name in names:
        for _ in range(3):
            connection.mav.param_request_read_send(*target, name.encode('ascii'), -1)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                temperature()
                message = connection.recv_match(blocking=True, timeout=.2)
                if message is None or (message.get_srcSystem(), message.get_srcComponent()) != target:
                    continue
                if message.get_type() == 'HEARTBEAT' and message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                    raise RuntimeError('полётник вооружён')
                if message.get_type() == 'PARAM_VALUE' and message.param_id == name:
                    values[name] = message.param_value
                    break
            if name in values:
                break
        if name not in values:
            raise RuntimeError('не получен параметр ' + name)
    return values


def parent_lost():
    """Определить закрытие канала стендового запуска, не читая данные."""
    poller = select.poll()
    poller.register(sys.stdin.fileno(), select.POLLHUP | select.POLLERR | select.POLLNVAL)
    return bool(poller.poll(0))


def run_bench(seconds, watch_parent=False):
    """Один ограниченный прогон с единственным потоком и без ARM-команд."""
    from pymavlink import mavutil

    if not math.isfinite(seconds) or not 1 <= seconds <= 20:
        raise RuntimeError('длительность стендового прогона должна быть 1–20 секунд')
    maximum = temperature()
    connection = mavutil.mavlink_connection(find_port(), baud=115200,
                                             source_system=250, autoreconnect=False)
    try:
        initial = connection.wait_heartbeat(timeout=8)
        if (initial is None or initial.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
                or initial.type != mavutil.mavlink.MAV_TYPE_QUADROTOR
                or initial.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            raise RuntimeError('нет разоружённого ArduCopter')
        target = (initial.get_srcSystem(), initial.get_srcComponent())
        sysid = verify_profile(read_profile(connection, target, mavutil))
        # После чтения параметров необходимо новое сообщение от полётника.
        deadline = time.monotonic() + MAX_FC_AGE
        fresh = False
        while time.monotonic() < deadline:
            maximum = max(maximum, temperature())
            message = connection.recv_match(blocking=True, timeout=.2)
            if message is None or (message.get_srcSystem(), message.get_srcComponent()) != target:
                continue
            if message.get_type() == 'HEARTBEAT':
                if message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                    raise RuntimeError('полётник вооружён')
                fresh = True
                break
        if not fresh:
            raise RuntimeError('нет свежего HEARTBEAT полётника')
        if watch_parent and parent_lost():
            raise RuntimeError('канал стендового запуска закрыт')
        # Значение задаёт источник сообщений Orange, не параметр полётника.
        connection.mav.srcSystem = sysid
        started = time.monotonic()
        gate = HeartbeatGate(started)
        sent = 0
        status_texts = set()
        prearm = None
        while time.monotonic() - started < seconds:
            if watch_parent and parent_lost():
                raise RuntimeError('канал стендового запуска закрыт')
            message = connection.recv_match(blocking=True, timeout=.1)
            fc_seen = False
            if message is not None and (message.get_srcSystem(), message.get_srcComponent()) == target:
                if message.get_type() == 'HEARTBEAT':
                    if message.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                        raise RuntimeError('полётник вооружён; стендовый heartbeat остановлен')
                    fc_seen = True
                elif message.get_type() == 'STATUSTEXT' and message.text:
                    if message.text not in status_texts:
                        print(f'[Полётник] {message.text}', flush=True)
                        status_texts.add(message.text)
                elif message.get_type() == 'SYS_STATUS':
                    bit = 268435456  # Состояние проверок перед ARM из SYS_STATUS.
                    if (message.onboard_control_sensors_present & bit and
                            message.onboard_control_sensors_enabled & bit):
                        prearm = bool(message.onboard_control_sensors_health & bit)
            maximum = max(maximum, temperature())
            if gate.tick(time.monotonic(), fc_seen, True, maximum):
                connection.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                              mavutil.mavlink.MAV_AUTOPILOT_INVALID,
                                              0, 0, mavutil.mavlink.MAV_STATE_ACTIVE)
                sent += 1
        print(f'[БК] Стендовый heartbeat: отправлено {sent}, ID {sysid}; максимум {maximum:.1f} °C', flush=True)
        print(f'[Полётник] PreArm по SYS_STATUS: {prearm}; None — нет данных.', flush=True)
        print('[БК] ARM и команды моторам не отправлялись; heartbeat остановлен.', flush=True)
        return 0
    finally:
        connection.close()


def main():
    """Принять явный стендовый режим и ограниченную длительность."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench', action='store_true', required=True,
                        help='Стенд: аккумулятор отключён, пропеллеры сняты')
    parser.add_argument('--seconds', required=True, type=float, help='Длительность 1–20 секунд')
    parser.add_argument('--watch-parent', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        return run_bench(args.seconds, watch_parent=args.watch_parent)
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError, TypeError, ValueError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
