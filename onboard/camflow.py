#!/usr/bin/env python3
"""Проверить поток движения USB-камеры на Orange Pi без управления полётником."""

import argparse
import math
from pathlib import Path
import shlex
import statistics
import subprocess
import sys
import time


SSH_OPTIONS = ['-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6',
               '-o', 'StrictHostKeyChecking=yes']


def build_parser():
    """Создать параметры ограниченного локального или бортового запуска."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--board', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--device', default='/dev/video0', help='узел USB-камеры на Orange Pi')
    parser.add_argument('--seconds', type=int, default=8, help='длительность чтения, 5–15 секунд')
    parser.add_argument('--width', type=int, default=640, help='ширина кадра')
    parser.add_argument('--height', type=int, default=480, help='высота кадра')
    parser.add_argument('--fps', type=int, default=30, help='запрошенная частота камеры')
    return parser


def temperature_c():
    """Вернуть текущую температуру SoC в градусах или None при недоступности."""
    try:
        raw_temperature = Path('/sys/class/thermal/thermal_zone0/temp').read_text().strip()
        return int(raw_temperature) / 1000.0
    except (OSError, ValueError):
        return None


def print_color(color, message):
    """Показать короткую цветную строку в терминале и журнале запуска."""
    colors = {'green': '\033[1;32m', 'yellow': '\033[1;33m',
              'red': '\033[1;31m', 'cyan': '\033[1;36m'}
    reset = '\033[0m'
    print(f'{colors.get(color, "")}{message}{reset}', flush=True)


def detect_points(gray, cv2):
    """Найти устойчивые угловые признаки для межкадрового отслеживания."""
    return cv2.goodFeaturesToTrack(gray, maxCorners=400, qualityLevel=0.01,
                                   minDistance=8, blockSize=7)


def run_board(args):
    """Снять ограниченный поток, измерить оптический сдвиг и завершиться."""
    try:
        import cv2
    except ImportError as error:
        print_color('red', f'[Ошибка] На Orange Pi не найден OpenCV: {error}')
        return 2

    if not 5 <= args.seconds <= 15:
        print_color('red', '[Ошибка] Длительность должна быть от 5 до 15 секунд.')
        return 2
    if args.width < 160 or args.height < 120 or not 1 <= args.fps <= 60:
        print_color('red', '[Ошибка] Недопустимый размер кадра или FPS.')
        return 2

    initial_temperature = temperature_c()
    print_color('cyan', f'[Камера] Открываю только {args.device}; полётник не опрашивается.')
    if initial_temperature is not None:
        print(f'[Orange Pi] Температура до запуска: {initial_temperature:.1f} °C', flush=True)
        if initial_temperature >= 65.0:
            print_color('red', '[Стоп] Температура достигла порога 65 °C; камера не запускается.')
            return 2

    camera = cv2.VideoCapture(args.device, cv2.CAP_V4L2)
    if not camera.isOpened():
        print_color('red', f'[Ошибка] Не удалось открыть камеру {args.device}.')
        return 1

    # Запрашиваем известный лёгкий режим камеры и читаем фактические параметры.
    camera.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    camera.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    camera.set(cv2.CAP_PROP_FPS, args.fps)
    actual_width = int(camera.get(cv2.CAP_PROP_FRAME_WIDTH))
    actual_height = int(camera.get(cv2.CAP_PROP_FRAME_HEIGHT))
    reported_fps = float(camera.get(cv2.CAP_PROP_FPS))

    # Даём владельцу время взять камеру, затем показываем оставшееся время движения.
    print(f'[Камера] Фактический режим: {actual_width}×{actual_height}, '
          f'сообщённая частота {reported_fps:.1f} кадров/с.', flush=True)
    print('[Действие] Через 3 секунды медленно перемещай камеру перед текстурной сценой.', flush=True)
    for remaining in (3, 2, 1):
        print(f'[Старт] {remaining}…', flush=True)
        time.sleep(1)
    print('[Поток] Кадры анализируются в памяти и сразу отбрасываются; видеофайл не создаётся.',
          flush=True)

    # Измерения хранятся только в оперативной памяти на протяжении короткого прогона.
    interval_stats = {}
    process_ms = []
    tracked_counts = []
    frame_count = 0
    previous_gray = None
    previous_points = None
    start_time = time.monotonic()
    deadline = start_time + args.seconds

    try:
        while time.monotonic() < deadline:
            ok, frame = camera.read()
            capture_time = time.monotonic()
            if not ok or frame is None:
                print_color('red', '[Ошибка] Камера перестала выдавать кадры.')
                return 1

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            elapsed = capture_time - start_time
            interval = int(elapsed)

            if previous_gray is None or previous_points is None or len(previous_points) < 30:
                previous_points = detect_points(gray, cv2)
                tracked_count = 0 if previous_points is None else len(previous_points)
                flow_x = flow_y = rotation = None
                inlier_ratio = None
            else:
                # Отслеживаем выбранные точки пирамидальным методом Лукаса–Канаде.
                processing_start = time.perf_counter()
                next_points, status, _ = cv2.calcOpticalFlowPyrLK(
                    previous_gray, gray, previous_points, None,
                    winSize=(21, 21), maxLevel=3,
                    criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 0.03))
                process_ms.append((time.perf_counter() - processing_start) * 1000.0)
                if next_points is None or status is None:
                    previous_points = None
                    previous_gray = gray
                    frame_count += 1
                    continue

                # Убираем отдельные движущиеся объекты RANSAC-моделью общего сдвига.
                good_mask = status.reshape(-1) == 1
                old_points = previous_points.reshape(-1, 2)[good_mask]
                new_points = next_points.reshape(-1, 2)[good_mask]
                tracked_count = len(new_points)
                tracked_counts.append(tracked_count)
                flow_x = flow_y = rotation = inlier_ratio = None
                if tracked_count >= 8:
                    affine, inliers = cv2.estimateAffinePartial2D(
                        old_points, new_points, method=cv2.RANSAC,
                        ransacReprojThreshold=2.5, maxIters=100)
                    if affine is not None and inliers is not None:
                        inlier_mask = inliers.reshape(-1) == 1
                        if int(inlier_mask.sum()) >= 8:
                            delta_x = new_points[inlier_mask, 0] - old_points[inlier_mask, 0]
                            delta_y = new_points[inlier_mask, 1] - old_points[inlier_mask, 1]
                            flow_x = float(statistics.median(delta_x))
                            flow_y = float(statistics.median(delta_y))
                            rotation = math.degrees(math.atan2(affine[1, 0], affine[0, 0]))
                            inlier_ratio = float(inlier_mask.sum()) / tracked_count

                previous_points = new_points.reshape(-1, 1, 2)
                if tracked_count < 120:
                    previous_points = detect_points(gray, cv2)

            # Группируем результат по секундам, чтобы встречные движения не усреднились.
            bucket = interval_stats.setdefault(interval, {
                'frames': 0, 'dx': [], 'dy': [], 'rotation': [], 'inliers': [], 'points': []})
            bucket['frames'] += 1
            bucket['points'].append(int(tracked_count))
            if flow_x is not None:
                bucket['dx'].append(flow_x)
                bucket['dy'].append(flow_y)
                bucket['rotation'].append(rotation)
                bucket['inliers'].append(inlier_ratio)

            previous_gray = gray
            frame_count += 1
    finally:
        camera.release()

    # Печатаем частоту и двумерный поток по коротким окнам, без позы в метрах.
    elapsed_total = max(time.monotonic() - start_time, 1e-6)
    print_color('cyan', '[Результат] Сдвиг указан в пикселях кадра; мировая поза и масштаб не вычислялись.')
    print(f'[Поток] {frame_count} кадров за {elapsed_total:.2f} с '
          f'({frame_count / elapsed_total:.2f} кадра/с).')
    for interval, values in sorted(interval_stats.items()):
        dx = statistics.median(values['dx']) if values['dx'] else None
        dy = statistics.median(values['dy']) if values['dy'] else None
        rotation_value = statistics.median(values['rotation']) if values['rotation'] else None
        inliers = statistics.median(values['inliers']) if values['inliers'] else None
        point_count = statistics.median(values['points']) if values['points'] else 0
        if dx is None:
            flow_text = 'поток не оценён'
        else:
            flow_text = (f'сдвиг изображения dx={dx:+.2f}, dy={dy:+.2f} пикс/кадр; '
                         f'поворот в изображении={rotation_value:+.2f}°; '
                         f'доля RANSAC={100 * inliers:.0f}%')
        print(f'[Окно {interval + 1}] {values["frames"]} кадров; '
              f'отслежено точек медиана={point_count:.0f}; {flow_text}.', flush=True)

    if process_ms:
        sorted_ms = sorted(process_ms)
        p95 = sorted_ms[min(len(sorted_ms) - 1, int(0.95 * (len(sorted_ms) - 1)))]
        print(f'[Нагрузка] Lucas–Kanade: среднее {statistics.mean(process_ms):.2f} мс, '
              f'P95 {p95:.2f} мс на пару кадров.')
    final_temperature = temperature_c()
    if final_temperature is not None:
        print(f'[Orange Pi] Температура после запуска: {final_temperature:.1f} °C.')
    print_color('yellow', '[Ограничение] Пробник не является одометрией: он не оценивает метры, '
                'не отправляет ODOMETRY и не управляет полётником.')
    return 0


def run_remote(args):
    """Передать текст скрипта по SSH и выполнить его без копирования на Orange Pi."""
    try:
        from pilot import orange_target
        target = orange_target()
        source = Path(__file__).read_text()
        remote_args = ['--board', '--device', args.device, '--seconds', str(args.seconds),
                       '--width', str(args.width), '--height', str(args.height), '--fps', str(args.fps)]
        remote_command = shlex.join(['/usr/bin/python3', '-', *remote_args])
        result = subprocess.run(['ssh', *SSH_OPTIONS, target, remote_command],
                                input=source, text=True, timeout=args.seconds + 25,
                                check=False)
        return result.returncode
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        print_color('red', f'[Ошибка SSH] {error}')
        return 1


def main(argv=None):
    """Проверить параметры и выбрать локальный SSH-запуск или обработку камеры."""
    args = build_parser().parse_args(argv)
    if not 5 <= args.seconds <= 15:
        print_color('red', '[Ошибка] Длительность должна быть от 5 до 15 секунд.')
        return 2
    if args.board:
        return run_board(args)
    return run_remote(args)


if __name__ == '__main__':
    sys.exit(main())
