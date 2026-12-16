#!/usr/bin/env python3
"""Сохранить полный набор параметров ArduPilot без изменения полётника."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import time
import uuid

from heartbeat import find_port


ROOT = Path('/home/work/AI_Video_Map1')
OUT = ROOT / 'tmp' / 'sf-profile'


def collect(conn, timeout=120):
    """Считать все индексы с повторами и проверкой DISARM."""
    from pymavlink import mavutil

    hb = conn.wait_heartbeat(timeout=8)
    if hb is None or hb.autopilot != mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA or hb.type != mavutil.mavlink.MAV_TYPE_QUADROTOR:
        raise RuntimeError('не подтверждён ArduCopter')
    if hb.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
        raise RuntimeError('полётник вооружён')
    target = (hb.get_srcSystem(), hb.get_srcComponent())
    conn.mav.param_request_list_send(*target)
    deadline = time.monotonic() + timeout
    last_hb = time.monotonic()
    last_param = time.monotonic()
    retry_at = 0.0
    expected = None
    indexed = {}
    last_progress = -1
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now - last_hb > 5:
            raise RuntimeError('потерян свежий HEARTBEAT')
        if expected is not None and len(indexed) == expected:
            break
        if expected is not None and now - last_param > 1.5 and now >= retry_at:
            missing = next((i for i in range(expected) if i not in indexed), None)
            if missing is not None:
                conn.mav.param_request_read_send(*target, b'', missing)
                retry_at = now + .15
        msg = conn.recv_match(blocking=True, timeout=.2)
        if msg is None or (msg.get_srcSystem(), msg.get_srcComponent()) != target:
            continue
        if msg.get_type() == 'HEARTBEAT':
            if msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                raise RuntimeError('полётник вооружён во время чтения')
            last_hb = time.monotonic()
        elif msg.get_type() == 'PARAM_VALUE':
            count, index = int(msg.param_count), int(msg.param_index)
            # Вне списка полётник может присылать уведомление без индекса.
            if index == 65535:
                continue
            if count <= 0 or count > 32767 or not 0 <= index < count:
                raise RuntimeError('некорректный счётчик параметров')
            if expected is None:
                expected = count
            if expected != count:
                raise RuntimeError('количество параметров изменилось во время чтения')
            if not math.isfinite(msg.param_value) or not msg.param_id:
                raise RuntimeError('параметр содержит недопустимое значение')
            value = {'index': index, 'name': msg.param_id,
                     'type': int(msg.param_type), 'value': float(msg.param_value)}
            if index in indexed and indexed[index] != value:
                raise RuntimeError('параметр изменился во время чтения: ' + msg.param_id)
            indexed[index] = value
            last_param = time.monotonic()
            progress = len(indexed) // 100
            if progress > last_progress:
                print(f'[Параметры] Получено {len(indexed)}/{expected}', flush=True)
                last_progress = progress
    if expected is None or len(indexed) != expected:
        raise RuntimeError(f'неполный набор: {len(indexed)}/{expected}')
    names = [indexed[i]['name'] for i in range(expected)]
    if len(set(names)) != expected:
        raise RuntimeError('имена параметров повторяются')
    return {'version': 1, 'utc': datetime.now(timezone.utc).isoformat(),
            'count': expected, 'params': [indexed[i] for i in range(expected)]}


def save(data):
    """Записать новый локальный снимок и проверить сохранённые байты."""
    OUT.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = OUT / ('params-' + uuid.uuid4().hex + '.json')
    contents = (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(contents)
        out.flush()
        os.fsync(out.fileno())
    if path.read_bytes() != contents:
        raise RuntimeError('снимок не прошёл побайтную проверку')
    print(f'[Снимок] {path}, {len(contents)} байт, SHA-256 {hashlib.sha256(contents).hexdigest()}', flush=True)
    return path


def main():
    """Открыть свободный порт и сохранить полный набор без записи параметров."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=120)
    args = parser.parse_args()
    if not 10 <= args.seconds <= 180:
        parser.error('время должно быть от 10 до 180 секунд')
    from pymavlink import mavutil
    conn = None
    try:
        port = find_port()
        conn = mavutil.mavlink_connection(port, baud=115200, source_system=249)
        path = save(collect(conn, args.seconds))
        return 0 if path else 1
    except (OSError, RuntimeError, ValueError, ImportError) as err:
        print(f'[ОШИБКА] {err}', flush=True)
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
