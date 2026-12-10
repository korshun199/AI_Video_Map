#!/usr/bin/env python3
"""Стендовый показ видеовхода и последнего совпадения с визуальной картой."""

import argparse
import glob
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import cv2
import numpy as np
import yaml

from navigate import VisualNavigator


ROOT = Path(__file__).resolve().parent
TITLE = "AI Video Map - live"


def device_path(value):
    """Выбрать указанный вход либо единственный известный HDMI-оцифровщик."""
    paths = [value] if value else glob.glob('/dev/v4l/by-id/usb-UltraSemi_USB3_Video_*-video-index0')
    if len(paths) != 1:
        raise RuntimeError(f"Не найден единственный видеовход: {len(paths)}; укажите --device")
    if not os.path.exists(paths[0]):
        raise RuntimeError(f"Видеовход недоступен: {paths[0]}")
    return paths[0]


def display_origin():
    """Найти начало внешнего HDMI-экрана в X11; при отсутствии оставить окно по умолчанию."""
    try:
        info = subprocess.run(['xrandr', '--query'], capture_output=True, text=True, timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in info.splitlines():
        if line.startswith('HDMI') and ' connected ' in line:
            match = re.search(r'\b\d+x\d+\+(\d+)\+(\d+)', line)
            if match:
                return int(match.group(1)), int(match.group(2))
    return None


def capture_worker(path, shared, lock, stop):
    """Получать свежие кадры отдельно, чтобы окно замечало остановку захвата."""
    cap = cv2.VideoCapture(path, cv2.CAP_V4L2)
    if not cap.isOpened():
        with lock:
            shared['error'] = 'VIDEO DEVICE ERROR'
        return
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    cap.set(cv2.CAP_PROP_FPS, 30)
    try:
        while not stop.is_set():
            ok, frame = cap.read()
            if not ok or frame is None:
                with lock:
                    shared['error'] = 'VIDEO READ ERROR'
                    shared['frame'] = None
                return
            with lock:
                shared['frame'] = frame
                shared['frame_time'] = time.monotonic()
                shared['frame_id'] += 1
    finally:
        cap.release()


def locate_worker(nav, shared, lock, stop):
    """Анализировать последний доступный кадр без очереди устаревших кадров."""
    previous = -1
    while not stop.is_set():
        with lock:
            frame_id = shared['frame_id']
            frame = shared['frame']
            frame_time = shared['frame_time']
            frame = frame.copy() if frame is not None and frame_id != previous else None
        if frame is None:
            stop.wait(0.05)
            continue
        previous = frame_id
        try:
            result = nav.localize_frame(frame)
            status = str(result.get('status', 'UNKNOWN'))
            print(f"[Навигация] {status} узел={result.get('node_id')} "
                  f"совпадений={result.get('inliers', 0)} время={result.get('latency_ms', 0)} мс", flush=True)
        except Exception as error:
            result = {'status': 'AI ERROR', 'node_id': None, 'inliers': 0}
            print(f"[Навигация] Ошибка: {error}", file=sys.stderr, flush=True)
        with lock:
            shared['result'] = result
            shared['result_frame_time'] = frame_time


def draw_map(panel, nodes, selected):
    """Показать условные координаты узлов; выделить только свежий найденный узел."""
    if not nodes:
        return
    points = np.array([[float(n['pose']['x']), float(n['pose']['y'])] for n in nodes])
    minimum = points.min(axis=0)
    span = max(float(np.ptp(points[:, 0])), float(np.ptp(points[:, 1])), 1.0)
    height, width = panel.shape[:2]
    scale = min((width - 30) / span, (height - 65) / span)
    for node, point in zip(nodes, points):
        x, y = ((point - minimum) * scale).astype(int)
        color = (0, 255, 0) if node['id'] == selected else (120, 120, 120)
        cv2.circle(panel, (int(x) + 15, int(y) + 45), 6 if node['id'] == selected else 2, color, -1)


def main():
    """Показать поток и результаты поиска узла; выйти по Q, Esc или таймеру."""
    parser = argparse.ArgumentParser(description='Стендовая локализация по живому видеовходу')
    parser.add_argument('--device', help='Путь к видеовходу V4L2')
    parser.add_argument('--map', default=str(ROOT / 'maps/avatar06_full'))
    parser.add_argument('--config', default=str(ROOT / 'config.yaml'))
    parser.add_argument('--seconds', type=float, default=0, help='Остановить тест через указанное время')
    args = parser.parse_args()
    if not os.environ.get('DISPLAY'):
        raise RuntimeError('Для окна требуется графический сеанс X11')
    path = device_path(args.device)
    with open(args.config, encoding='utf-8') as config:
        nav = VisualNavigator(args.map, yaml.safe_load(config))
    lock, stop = threading.Lock(), threading.Event()
    shared = {'frame': None, 'frame_id': 0, 'frame_time': 0.0, 'error': None,
              'result': None, 'result_frame_time': 0.0}
    capture = threading.Thread(target=capture_worker, args=(path, shared, lock, stop), daemon=True)
    locator = threading.Thread(target=locate_worker, args=(nav, shared, lock, stop), daemon=True)
    capture.start()
    locator.start()
    cv2.namedWindow(TITLE, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(TITLE, 1280, 720)
    origin = display_origin()
    if origin:
        cv2.moveWindow(TITLE, origin[0] + 30, origin[1] + 30)
    started = time.monotonic()
    print('[Стенд] Захват запущен. Q или Esc — выход.', flush=True)
    try:
        while not stop.is_set():
            now = time.monotonic()
            with lock:
                frame = shared['frame']
                frame = frame.copy() if frame is not None else None
                frame_time, error = shared['frame_time'], shared['error']
                result, result_time = shared['result'], shared['result_frame_time']
            video_ok = frame is not None and now - frame_time < 2.0 and error is None
            image = np.zeros((720, 960, 3), dtype=np.uint8)
            if video_ok:
                # Камера на стенде выдаёт 16:9; не растягиваем изображение по высоте.
                h, w = frame.shape[:2]
                scale = min(960 / w, 640 / h)
                scaled = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))))
                y, x = 75 + (645 - scaled.shape[0]) // 2, (960 - scaled.shape[1]) // 2
                image[y:y + scaled.shape[0], x:x + scaled.shape[1]] = scaled
            panel = np.full((720, 320, 3), 24, dtype=np.uint8)
            age = now - result_time if result else float('inf')
            status = str(result.get('status', 'WAIT')) if result else 'WAIT'
            fresh = video_ok and status.startswith('LOCKED') and age <= 8.0
            selected = result.get('node_id') if fresh else None
            draw_map(panel, nav.nodes, selected)
            color = (0, 230, 0) if fresh else (0, 150, 255)
            label = ('VIDEO LOST' if not video_ok else 'WAIT' if result is None
                     else status if age <= 8.0 else 'RESULT STALE')
            cv2.rectangle(image, (0, 0), (960, 75), (0, 0, 0), -1)
            cv2.putText(image, label, (12, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
            details = f"NODE {selected} | AGE {age:.1f}s" if fresh else 'NO FRESH MAP NODE'
            cv2.putText(image, details, (12, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 2)
            cv2.putText(panel, 'MAP NODES', (15, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
            cv2.imshow(TITLE, np.hstack((image, panel)))
            key = cv2.waitKey(1) & 0xFF
            if key in (27, ord('q'), ord('Q')) or (args.seconds > 0 and now - started >= args.seconds):
                break
            if error:
                print(f'[Стенд] {error}', file=sys.stderr, flush=True)
                return 1
    finally:
        stop.set()
        cv2.destroyAllWindows()
        # Нативные библиотеки нельзя разрушать, пока их использует поток ИИ.
        capture.join(timeout=3)
        locator.join(timeout=20)
        if capture.is_alive() or locator.is_alive():
            print('[Стенд] Потоки не остановились вовремя; завершаю процесс.', file=sys.stderr, flush=True)
            os._exit(1)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('[Стенд] Остановлено пользователем.', flush=True)
        sys.exit(130)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f'[Стенд] Ошибка: {error}', file=sys.stderr)
        sys.exit(1)
