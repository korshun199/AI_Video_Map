#!/usr/bin/env python3
"""Упаковать подготовленные PNG и IMU CSV в ROS1 bag для Kalibr."""
import argparse
import csv
import heapq
from pathlib import Path
import sys

import cv2
import numpy as np
from rosbags.rosbag1 import Writer
from rosbags.typesys import Stores, get_typestore


def build_bag(folder, output):
    """Создать новый bag с хронологически упорядоченными сообщениями."""
    if output.exists():
        raise ValueError('выходной bag уже существует')
    frames = sorted((folder / 'cam0').glob('*.png'), key=lambda p: int(p.stem))
    with (folder / 'imu0.csv').open(newline='') as stream:
        imu = list(csv.DictReader(stream))
    if not frames or not imu:
        raise ValueError('нет кадров или IMU')
    store = get_typestore(Stores.ROS1_NOETIC)
    types = store.types
    Time = types['builtin_interfaces/msg/Time']
    Header = types['std_msgs/msg/Header']
    Image = types['sensor_msgs/msg/Image']
    Imu = types['sensor_msgs/msg/Imu']
    Vector = types['geometry_msgs/msg/Vector3']
    Quaternion = types['geometry_msgs/msg/Quaternion']
    zero = np.zeros(9, dtype=np.float64)
    unknown_orientation = zero.copy()
    unknown_orientation[0] = -1

    def header(ns, name):
        """Создать заголовок ROS с исходной меткой времени."""
        return Header(0, Time(ns // 1000000000, ns % 1000000000), name)

    events = heapq.merge(((int(p.stem), 'image', p) for p in frames),
                         ((int(r['timestamp']), 'imu', r) for r in imu),
                         key=lambda event: event[0])
    counts = {'image': 0, 'imu': 0}
    last = -1
    with Writer(output) as writer:
        image_link = writer.add_connection('/cam0/image_raw', Image.__msgtype__, typestore=store)
        imu_link = writer.add_connection('/imu0', Imu.__msgtype__, typestore=store)
        for ns, kind, value in events:
            if ns < last:
                raise ValueError('нарушен порядок временных меток')
            last = ns
            if kind == 'image':
                image = cv2.imread(str(value), cv2.IMREAD_GRAYSCALE)
                if image is None:
                    raise ValueError('не читается изображение: ' + str(value))
                height, width = image.shape
                message = Image(header(ns, 'cam0'), height, width, 'mono8', 0, width,
                                np.ascontiguousarray(image).reshape(-1))
                link = image_link
            else:
                message = Imu(header(ns, 'imu0'), Quaternion(0., 0., 0., 1.), unknown_orientation,
                              Vector(*(float(value[k]) for k in ('omega_x', 'omega_y', 'omega_z'))), zero,
                              Vector(*(float(value[k]) for k in ('alpha_x', 'alpha_y', 'alpha_z'))), zero)
                link = imu_link
            writer.write(link, ns, store.serialize_ros1(message, message.__msgtype__))
            counts[kind] += 1
    print(f'[ROS bag] Кадров: {counts["image"]}; IMU: {counts["imu"]}; файл: {output}')


def main():
    """Проверить аргументы и создать отдельный ROS1 bag."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('dataset', type=Path)
    p.add_argument('bag', type=Path)
    a = p.parse_args()
    try:
        build_bag(a.dataset, a.bag)
    except (OSError, ValueError, KeyError) as error:
        print(f'[Ошибка] {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
