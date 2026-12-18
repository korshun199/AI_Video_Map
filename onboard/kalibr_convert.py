#!/usr/bin/env python3
"""Преобразовать экспериментальную запись V4L2 и RAW_IMU в набор Kalibr."""

import argparse
import csv
from decimal import Decimal
import json
from pathlib import Path
import re
import statistics
import sys

import cv2
import numpy as np

GRAVITY = 9.80665
FRAME_BYTES = 640 * 480 * 2
ROW = re.compile(r'cap dqbuf:.*?seq:\s*(\d+).*?bytesused:\s*(\d+).*?ts:\s*([0-9.]+).*?\(ts-monotonic, ts-src-soe\)')


def convert(source, output):
    """Проверить исходные данные, совместить часы и сохранить PNG/CSV."""
    if output.exists():
        raise ValueError(f'выход уже существует: {output}')
    fmt = (source / 'format.txt').read_text()
    if '640/480' not in fmt or "'YUYV'" not in fmt:
        raise ValueError('поддерживается только записанный формат 640×480 YUYV')
    rows = ROW.findall((source / 'v4l2.log').read_text())
    if not rows or any(int(r[1]) != FRAME_BYTES for r in rows):
        raise ValueError('неполные буферы или отсутствуют метки V4L2 monotonic SOE')
    seq = [int(r[0]) for r in rows]
    if any(b != a + 1 for a, b in zip(seq, seq[1:])):
        raise ValueError('пропуск или нарушение последовательности кадров')
    stamps = [int(Decimal(r[2]) * 1_000_000_000) for r in rows]
    if any(b <= a for a, b in zip(stamps, stamps[1:])):
        raise ValueError('метки кадров не возрастают')
    video = source / 'video.yuyv'
    if video.stat().st_size != len(rows) * FRAME_BYTES:
        raise ValueError('размер видео не соответствует количеству кадров')
    imu = json.loads((source / 'imu.json').read_text())
    sync = json.loads((source / 'timesync.json').read_text())
    if len(imu) < 2 or len(sync) < 5:
        raise ValueError('недостаточно измерений IMU или ответов TIMESYNC')
    best = sorted(sync, key=lambda x: x['rtt_ms'])[:5]
    offset_ns = round(statistics.median(x['fc_minus_local_ms'] for x in best) * 1_000_000)
    imu_stamps = [int(row['time_usec']) * 1000 - offset_ns for row in imu]
    if any(b <= a for a, b in zip(imu_stamps, imu_stamps[1:])):
        raise ValueError('метки IMU не возрастают')
    if max(stamps[0], imu_stamps[0]) >= min(stamps[-1], imu_stamps[-1]):
        raise ValueError('кадры и IMU не перекрываются во времени')

    output.mkdir(parents=True, exist_ok=False)
    cam = output / 'cam0'
    cam.mkdir()
    with video.open('rb') as stream:
        for timestamp in stamps:
            data = stream.read(FRAME_BYTES)
            raw = np.frombuffer(data, np.uint8).reshape((480, 640, 2))
            gray = cv2.cvtColor(raw, cv2.COLOR_YUV2GRAY_YUY2)
            if not cv2.imwrite(str(cam / f'{timestamp}.png'), gray):
                raise OSError('не удалось записать PNG')
    with (output / 'imu0.csv').open('x', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['timestamp', 'omega_x', 'omega_y', 'omega_z', 'alpha_x', 'alpha_y', 'alpha_z'])
        for timestamp, row in zip(imu_stamps, imu):
            writer.writerow([timestamp, *(float(row[k]) / 1000 for k in ('xgyro', 'ygyro', 'zgyro')),
                             *(float(row[k]) * GRAVITY / 1000 for k in ('xacc', 'yacc', 'zacc'))])
    report = {'frames': len(stamps), 'imu_samples': len(imu), 'offset_fc_minus_orange_ns': offset_ns,
              'timesync_best_rtt_ms': best[0]['rtt_ms'], 'clock': 'Orange CLOCK_MONOTONIC',
              'camera_stamp': 'V4L2 SOE reported by driver',
              'imu_stamp': 'MAVLink RAW_IMU time_usec; sensor sampling delay is not calibrated',
              'warning': 'Experimental dataset; offset is estimated and timing/extrinsics require calibration.'}
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    """Принять каталог записи и новый выходной каталог."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        convert(args.source, args.output)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, cv2.error) as error:
        print(f'[Ошибка] {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
