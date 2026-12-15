#!/usr/bin/env python3
"""Стендовый показ видеовхода и последнего совпадения с визуальной картой."""

import argparse
import base64
from collections import deque
import glob
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time

# Ограничиваем вложенные пулы NumPy/BLAS до загрузки библиотек: видеозахвату
# и отображению тоже нужны процессорные ресурсы.
os.environ['OPENBLAS_NUM_THREADS'] = '2'
os.environ['OMP_NUM_THREADS'] = '4'

import cv2
import numpy as np
import yaml
from PIL import Image, ImageDraw, ImageFont

from navigate import VisualNavigator


ROOT = Path(__file__).resolve().parent
TITLE = "AI Video Map - live"
WIDTH, HEIGHT = 1920, 1080
VIDEO_WIDTH = WIDTH * 3 // 4
MAP_HEIGHT = 610
CAPTURE_GAP_SECONDS = 2.0
STILL_IMAGE_SECONDS = 2.0
# После подтверждения плеера даём HDMI и оцифровщику обновить буферы.
DIAGNOSTIC_FRAME_DELAY = 0.25
RESULT_MAX_AGE_SECONDS = 8.0
RESULT_WARN_AGE_SECONDS = 6.0
NEAR_MATCH_RATIO = 0.8
READY_COLOR = (100, 235, 150)
WARNING_COLOR = (255, 219, 69)
ERROR_COLOR = (255, 100, 114)
WAIT_COLOR = (190, 205, 215)
FC_MAX_AGE_SECONDS = 10.0
FC_POLL_INTERVAL = 5.0


class EventLog:
    """Хранить последние сообщения для экрана и одновременно писать их в терминал."""

    def __init__(self):
        self.lock = threading.Lock()
        self.lines = deque(maxlen=80)

    def write(self, message):
        """Добавить сообщение с местным временем; сообщения вызываются из разных потоков."""
        line = f"{time.strftime('%H:%M:%S')} {message}"
        with self.lock:
            self.lines.append(line)
        print(line, flush=True)

    def snapshot(self):
        """Вернуть независимую копию последних сообщений."""
        with self.lock:
            return list(self.lines)


def orange_target():
    """Взять адрес Orange из существующего алиаса, не меняя SSH-настройки."""
    result = subprocess.run(['bash', '-ic', 'alias ssh_orange_pi5'], capture_output=True,
                            text=True, timeout=5, check=True)
    match = re.fullmatch(r"alias ssh_orange_pi5='ssh ([A-Za-z0-9._-]+@[A-Za-z0-9._-]+)'\s*", result.stdout)
    if not match:
        raise RuntimeError('не найден адрес Orange в ssh_orange_pi5')
    return match.group(1)


def fc_worker(shared, lock, stop, events):
    """Коротко опрашивать Orange через SSH, освобождая канал между опросами."""
    previous = None
    while not stop.is_set():
        started = time.monotonic()
        process = None
        try:
            target = orange_target()
            if stop.is_set():
                break
            payload = base64.b64encode((ROOT / 'onboard/fc_snapshot.py').read_bytes()).decode('ascii')
            python = '/home/work/AI_Video_Map1/tmp/venv/bin/python3'
            code = f'import base64; exec(compile(base64.b64decode({payload!r}), "fc_snapshot.py", "exec"))'
            remote = shlex.join([python, '-B', '-u', '-c', code])
            process = subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                                        '-o', 'StrictHostKeyChecking=yes', target, remote],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 14
            while process.poll() is None and not stop.wait(0.1) and time.monotonic() < deadline:
                pass
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            output, error = process.communicate()
            if stop.is_set():
                break
            try:
                value = json.loads(output.strip())
            except ValueError:
                value = {'ok': False, 'error': 'нет ответа БК'}
            if not isinstance(value, dict) or not isinstance(value.get('ok'), bool):
                value = {'ok': False, 'error': 'неверный ответ БК'}
            if process.returncode != 0 and value.get('ok'):
                value = {'ok': False, 'error': 'ошибка связи с БК'}
            if value.get('ok') and (not isinstance(value.get('armed'), bool)
                                    or not isinstance(value.get('temperature'), (int, float))
                                    or not math.isfinite(value['temperature'])
                                    or not -40 <= value['temperature'] < 70):
                value = {'ok': False, 'error': 'неполный ответ БК'}
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            value = {'ok': False, 'error': str(error)}
        value['started'] = started
        state = (value.get('ok'), value.get('armed'), value.get('error'))
        with lock:
            shared['fc'] = value
        if state != previous:
            if value['ok']:
                events.write('БК и полётник: связь есть, ' + ('ARM' if value['armed'] else 'DISARM'))
            else:
                events.write('БК или полётник: ' + value.get('error', 'нет связи'))
        previous = state
        stop.wait(FC_POLL_INTERVAL)


def fc_indicator(value, now):
    """Показать возраст опроса и скрыть устаревшие данные полётника."""
    if value is None:
        return 'БК: ожидаю связь', WAIT_COLOR, None
    if not value.get('ok'):
        return 'БК: ' + str(value.get('error', 'нет связи')), ERROR_COLOR, None
    age = max(0.0, now - value['started'])
    if age >= FC_MAX_AGE_SECONDS:
        return f'БК: данные устарели ({age:.0f} с)', ERROR_COLOR, None
    armed = 'ARM' if value['armed'] else 'DISARM'
    color = WARNING_COLOR if value['armed'] or value['temperature'] >= 65 else WAIT_COLOR
    attitude = value.get('attitude')
    detail = None
    if (isinstance(attitude, list) and len(attitude) == 3
            and all(isinstance(x, (int, float)) and math.isfinite(x) for x in attitude)):
        detail = f'Крен {attitude[0]:.1f}°  Тангаж {attitude[1]:.1f}°  Рыск. {attitude[2]:.1f}°'
    return f'ПОЛЁТНИК: {armed} | БК {value["temperature"]:.1f}°C | {age:.0f} с', color, detail


def device_path(value):
    """Выбрать указанный вход либо единственный известный HDMI-оцифровщик."""
    paths = [value] if value else glob.glob('/dev/v4l/by-id/usb-UltraSemi_USB3_Video_*-video-index0')
    if len(paths) != 1:
        raise RuntimeError(
            f"Не найден единственный HDMI-оцифровщик UltraSemi (найдено: {len(paths)}); "
            "подключите USB-оцифровщик к ноутбуку или укажите --device /dev/videoN"
        )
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


def capture_worker(path, shared, lock, stop, events):
    """Получать свежие кадры отдельно, чтобы окно замечало остановку захвата."""
    cap = cv2.VideoCapture(path, cv2.CAP_V4L2)
    if not cap.isOpened():
        with lock:
            shared['error'] = 'VIDEO DEVICE ERROR'
        events.write('Ошибка: не удалось открыть видеовход')
        return
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    cap.set(cv2.CAP_PROP_FPS, 30)
    events.write('Видеовход открыт, ожидаю кадры')
    first_frame = True
    previous_frame_at = last_change_at = last_sample_at = 0.0
    reference = None
    picture_still = False
    accept_results_after = 0.0
    try:
        while not stop.is_set():
            ok, frame = cap.read()
            if not ok or frame is None:
                with lock:
                    shared['error'] = 'VIDEO READ ERROR'
                    shared['frame'] = None
                events.write('Ошибка чтения видеовхода')
                return
            captured_at = time.monotonic()
            if previous_frame_at and captured_at - previous_frame_at >= CAPTURE_GAP_SECONDS:
                reference = None
                picture_still = False
                accept_results_after = captured_at
            previous_frame_at = captured_at
            # Сравниваем миниатюры по яркости, игнорируя небольшие колебания захвата.
            if captured_at - last_sample_at >= 0.25:
                last_sample_at = captured_at
                sample = cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA)
                sample = cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY)
                if reference is None or cv2.mean(cv2.absdiff(sample, reference))[0] >= 1.0:
                    reference = sample
                    last_change_at = captured_at
                    if picture_still:
                        accept_results_after = captured_at
                picture_still = captured_at - last_change_at >= STILL_IMAGE_SECONDS
            if first_frame:
                events.write('Кадры с оцифровщика поступают')
                first_frame = False
            with lock:
                shared['frame'] = frame
                shared['frame_time'] = captured_at
                shared['frame_id'] += 1
                shared['picture_still'] = picture_still
                shared['accept_results_after'] = accept_results_after
    finally:
        cap.release()


def read_playback(shared, lock, stop):
    """Получать из панели команды ожидания, воспроизведения и анализа кадра записи."""
    # Читаем команды напрямую, чтобы поток не держал буфер sys.stdin при выходе.
    with open(sys.stdin.fileno(), 'rb', buffering=0, closefd=False) as commands:
        for line in commands:
            mode, _, value = line.strip().partition(b' ')
            if mode == b'paused' and value.isdigit() and int(value) > 0:
                source_frame = int(value)
                ready_at = time.monotonic() + DIAGNOSTIC_FRAME_DELAY
            elif mode in (b'hold', b'playing') and not value:
                source_frame, ready_at = None, 0.0
            else:
                continue
            with lock:
                shared['playback'] = (mode.decode('ascii'), source_frame, ready_at)
                shared['result'] = None
                shared['result_frame_time'] = 0.0
    stop.set()


def locate_worker(nav, shared, lock, stop, events):
    """Анализировать свежие кадры потока или один кадр по команде панели."""
    previous = -1
    last_paused = None
    while not stop.is_set():
        with lock:
            playback = shared['playback']
            mode, source_frame, ready_at = playback
            frame_id = shared['frame_id']
            frame = shared['frame']
            frame_time = shared['frame_time']
            continuous = mode == 'playing' and frame_id != previous
            single = mode == 'paused' and playback is not last_paused and frame_time >= ready_at
            frame = frame.copy() if frame is not None and (continuous or single) else None
        if frame is None:
            stop.wait(0.05)
            continue
        previous = frame_id
        if single:
            last_paused = playback
        frame_label = f'кадр записи {source_frame} (захват {frame_id})' if single else f'кадр {frame_id}'
        try:
            result = nav.localize_frame(frame)
            status = str(result.get('status', 'UNKNOWN'))
            age = time.monotonic() - frame_time
            if status.startswith('LOCKED'):
                message = f"Узел {result.get('node_id')}: совпадений {result.get('inliers', 0)}"
                if not single and age >= RESULT_MAX_AGE_SECONDS:
                    message = f"Совпадение опоздало · {message}"
            elif status == 'BLUR':
                message = 'Кадр недостаточно резкий, поиск ожидает'
            else:
                message = f"Совпадение не найдено: {result.get('inliers', 0)} точек"
            message = f"{message}; {frame_label}, возраст {age:.2f} с; {result.get('latency_ms', 0)} мс"
        except Exception as error:
            result = {'status': 'AI ERROR', 'node_id': None, 'inliers': 0}
            message = f'Ошибка распознавания: {error}; {frame_label}'
        with lock:
            # Результат поиска, начатого до паузы или смены кадра, уже устарел.
            if shared['playback'] is not playback or stop.is_set():
                continue
            shared['result'] = result
            shared['result_frame_time'] = frame_time
            events.write(message)
            if single:
                print(f'DIAG_FRAME_DONE {source_frame}', flush=True)


def result_indicator(video_ok, picture_still, result, age, min_inliers):
    """Выбрать подпись, цвет и отметку, используя только данные для индикации."""
    if not video_ok:
        return 'Нет видеокадров', ERROR_COLOR, None
    if picture_still:
        return 'Кадр не меняется', ERROR_COLOR, None
    if result is None:
        return 'Идёт поиск', WAIT_COLOR, None

    status = str(result.get('status', ''))
    if status.startswith('LOCKED'):
        if age >= RESULT_MAX_AGE_SECONDS:
            return 'Результат устарел', ERROR_COLOR, None
        node_id = result.get('node_id')
        if node_id is None:
            return 'Узел отсутствует', ERROR_COLOR, None
        color = WARNING_COLOR if age >= RESULT_WARN_AGE_SECONDS else READY_COLOR
        return '', color, node_id

    inliers = result.get('inliers', 0)
    if (status == 'LOST' and age < RESULT_MAX_AGE_SECONDS
            and NEAR_MATCH_RATIO * min_inliers <= inliers < min_inliers):
        return f'Мало совпадений: {inliers}, нужно {min_inliers}', WARNING_COLOR, None
    label = {'BLUR': 'Кадр нерезкий', 'AI ERROR': 'Ошибка распознавания'}.get(
        status, 'Совпадение не найдено')
    return label, ERROR_COLOR, None


def draw_map(panel, nodes, selected, status_color):
    """Показать условные координаты узлов; выделить только свежий найденный узел."""
    if not nodes:
        return
    points = np.array([[float(n['pose']['x']), float(n['pose']['y'])] for n in nodes])
    minimum = points.min(axis=0)
    span = max(float(np.ptp(points[:, 0])), float(np.ptp(points[:, 1])), 1.0)
    height, width = panel.shape[:2]
    scale = min((width - 50) / span, (height - 110) / span)
    for node, point in zip(nodes, points):
        x, y = ((point - minimum) * scale).astype(int)
        color = status_color[::-1] if node['id'] == selected else (120, 120, 120)
        cv2.circle(panel, (int(x) + 25, int(y) + 70), 8 if node['id'] == selected else 3, color, -1)


def draw_sidebar(nodes, selected, status, color, age, lines, fonts, paused_frame=None, fc_state=None):
    """Нарисовать карту и последние строки консоли с русскими подписями."""
    panel = np.full((HEIGHT, WIDTH - VIDEO_WIDTH, 3), (23, 20, 17), dtype=np.uint8)
    draw_map(panel[:MAP_HEIGHT], nodes, selected, color)
    cv2.line(panel, (0, MAP_HEIGHT), (panel.shape[1], MAP_HEIGHT), (85, 78, 70), 2)
    image = Image.fromarray(cv2.cvtColor(panel, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(image)
    regular, bold = fonts
    draw.text((20, 14), 'КАРТА', font=bold, fill=(230, 235, 240))
    if selected is not None and paused_frame is not None:
        state = f'Узел {selected}  |  кадр {paused_frame} · пауза'
    elif selected is not None:
        state = f'Узел {selected}  |  возраст {age:.1f} с'
    else:
        state = status
    draw.text((20, MAP_HEIGHT - 41), state, font=regular, fill=color)
    draw.text((20, MAP_HEIGHT + 16), 'СОБЫТИЯ СИСТЕМЫ', font=bold, fill=(230, 235, 240))
    top = MAP_HEIGHT + 54
    if fc_state is not None:
        fc_text, fc_color, fc_detail = fc_state
        # Обрезаем длинную ошибку по ширине панели, полное сообщение есть в журнале.
        while fc_text and draw.textlength(fc_text, font=regular) > panel.shape[1] - 40:
            fc_text = fc_text[:-1]
        draw.text((20, top), fc_text, font=regular, fill=fc_color)
        top += 30
        if fc_detail:
            while fc_detail and draw.textlength(fc_detail, font=regular) > panel.shape[1] - 40:
                fc_detail = fc_detail[:-1]
            draw.text((20, top), fc_detail, font=regular, fill=WAIT_COLOR)
            top += 27
    wrapped = []
    for line in lines:
        # Учитываем реальную ширину символов, чтобы строки не обрезались справа.
        current = ''
        for word in line.split():
            trial = f'{current} {word}'.strip()
            if current and draw.textlength(trial, font=regular) > panel.shape[1] - 40:
                wrapped.append(current)
                current = word
            else:
                current = trial
            while current and draw.textlength(current, font=regular) > panel.shape[1] - 40:
                split = len(current) - 1
                while split > 1 and draw.textlength(current[:split], font=regular) > panel.shape[1] - 40:
                    split -= 1
                wrapped.append(current[:split])
                current = current[split:]
        wrapped.append(current)
    line_height = 25
    max_lines = max(0, (HEIGHT - top - 12) // line_height)
    for index, line in enumerate(wrapped[-max_lines:]):
        draw.text((20, top + index * line_height), line, font=regular, fill=(190, 205, 215))
    return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)


def main():
    """Показать поток и результаты поиска узла; выйти по Q, Esc или таймеру."""
    parser = argparse.ArgumentParser(description='Стендовая локализация по живому видеовходу')
    parser.add_argument('--device', help='Путь к видеовходу V4L2')
    parser.add_argument('--map', default=str(ROOT / 'maps/avatar06_full'))
    parser.add_argument('--config', default=str(ROOT / 'config.yaml'))
    parser.add_argument('--seconds', type=float, default=0, help='Остановить тест через указанное время')
    parser.add_argument('--diagnostic-control', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--fc', action='store_true', help='Показывать полётник через Orange Pi по SSH')
    args = parser.parse_args()
    if not os.environ.get('DISPLAY'):
        raise RuntimeError('Для окна требуется графический сеанс X11')
    path = device_path(args.device)
    events = EventLog()
    events.write('Загрузка карты и моделей')
    with open(args.config, encoding='utf-8') as config:
        cfg = yaml.safe_load(config)
    cv2.setNumThreads(2)
    nav = VisualNavigator(args.map, cfg, cpu_threads=4)
    min_inliers = int(cfg['navigator']['min_inliers_localize'])
    fonts = (ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 20),
             ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', 23))
    events.write(f'Карта загружена: узлов {len(nav.nodes)}')
    lock, stop = threading.Lock(), threading.Event()
    shared = {'frame': None, 'frame_id': 0, 'frame_time': 0.0, 'error': None,
              'picture_still': False, 'accept_results_after': 0.0,
              'playback': ('hold' if args.diagnostic_control else 'playing', None, 0.0),
              'result': None, 'result_frame_time': 0.0, 'fc': None}
    fc_thread = None
    if args.fc:
        fc_thread = threading.Thread(target=fc_worker, args=(shared, lock, stop, events), daemon=True)
        fc_thread.start()
    if args.diagnostic_control:
        threading.Thread(target=read_playback, args=(shared, lock, stop), daemon=True).start()
    capture = threading.Thread(target=capture_worker, args=(path, shared, lock, stop, events), daemon=True)
    locator = threading.Thread(target=locate_worker, args=(nav, shared, lock, stop, events), daemon=True)
    capture.start()
    locator.start()
    cv2.namedWindow(TITLE, cv2.WINDOW_NORMAL | cv2.WINDOW_GUI_NORMAL)
    cv2.resizeWindow(TITLE, 1280, 720)
    origin = display_origin()
    if origin:
        cv2.moveWindow(TITLE, origin[0] + 30, origin[1] + 30)
    cv2.waitKey(1)
    cv2.setWindowProperty(TITLE, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)
    started = time.monotonic()
    events.write('Стенд запущен. Выход: Q, Esc или Ctrl+C')
    sidebar, sidebar_time, previous_state = None, 0.0, None
    seen_video = False
    try:
        while not stop.is_set():
            now = time.monotonic()
            with lock:
                frame = shared['frame']
                frame = frame.copy() if frame is not None else None
                frame_time, error = shared['frame_time'], shared['error']
                result, result_time = shared['result'], shared['result_frame_time']
                picture_still = shared['picture_still']
                accept_results_after = shared['accept_results_after']
                mode, paused_frame, _ = shared['playback']
                fc = shared['fc']
            video_ok = frame is not None and now - frame_time < CAPTURE_GAP_SECONDS and error is None
            image = np.zeros((HEIGHT, VIDEO_WIDTH, 3), dtype=np.uint8)
            if video_ok:
                # Вписываем изображение в три четверти экрана без искажения пропорций.
                h, w = frame.shape[:2]
                scale = min(VIDEO_WIDTH / w, HEIGHT / h)
                scaled = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))))
                y, x = (HEIGHT - scaled.shape[0]) // 2, (VIDEO_WIDTH - scaled.shape[1]) // 2
                image[y:y + scaled.shape[0], x:x + scaled.shape[1]] = scaled
            picture_still = picture_still and mode == 'playing'
            if mode == 'playing' and result_time < accept_results_after:
                result = None
            age = max(0.0, now - result_time) if result else float('inf')
            if result and mode == 'paused':
                age = 0.0
            label, color, selected = result_indicator(video_ok, picture_still, result, age, min_inliers)
            if video_ok and mode == 'hold':
                label = 'Ожидаю кадр записи'
            elif video_ok and mode == 'paused' and selected is None:
                label = f'Пауза · {label}'
            fresh = selected is not None
            state = (video_ok, fresh, color, selected, picture_still, label, mode, paused_frame)
            if not video_ok and previous_state is not None and previous_state[0]:
                events.write('Видеокадры перестали поступать')
            if video_ok and seen_video and previous_state is not None and not previous_state[0]:
                events.write('Поток кадров восстановлен')
            if video_ok:
                seen_video = True
                if picture_still and (previous_state is None or not previous_state[4]):
                    events.write('Кадр не меняется: отметка на карте скрыта')
                elif mode == 'playing' and not picture_still and previous_state is not None and previous_state[4]:
                    events.write('Изображение снова меняется, жду новое совпадение')
            if previous_state is not None and previous_state[1] and not fresh and video_ok:
                if mode == 'playing' and not picture_still:
                    events.write(f'Точка скрыта: {label.lower()}')
            if sidebar is None or now - sidebar_time >= 0.5 or state != previous_state:
                indicator = fc_indicator(fc, now) if args.fc else None
                sidebar = draw_sidebar(nav.nodes, selected, label, color, age, events.snapshot(), fonts, paused_frame, indicator)
                sidebar_time = now
            previous_state = state
            cv2.imshow(TITLE, np.hstack((image, sidebar)))
            key = cv2.waitKey(15) & 0xFF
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
        if fc_thread is not None:
            fc_thread.join(timeout=9)
            if fc_thread.is_alive():
                print('[Стенд] Опрос БК не остановился вовремя.', file=sys.stderr, flush=True)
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
