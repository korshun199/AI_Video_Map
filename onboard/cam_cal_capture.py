#!/usr/bin/env python3
"""Снять разные ракурсы мишени с USB-камеры Orange Pi по нажатию пробела."""
import base64
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from cam_preview import read_exact
from pilot import orange_target

ROOT = Path(__file__).resolve().parent.parent
POSES = [
    'Размести мишень в середине окна.',
    'Сдвинь мишень к ЛЕВОМУ краю окна.',
    'Сдвинь мишень к ПРАВОМУ краю окна.',
    'Сдвинь мишень к ВЕРХНЕМУ краю окна.',
    'Сдвинь мишень к НИЖНЕМУ краю окна.',
    'Сдвинь мишень к ВЕРХНЕМУ ЛЕВОМУ углу окна.',
    'Сдвинь мишень к ВЕРХНЕМУ ПРАВОМУ углу окна.',
    'Сдвинь мишень к НИЖНЕМУ ЛЕВОМУ углу окна.',
    'Сдвинь мишень к НИЖНЕМУ ПРАВОМУ углу окна.',
    'Приблизь ВЕРХНИЙ край мишени к камере.',
    'Приблизь НИЖНИЙ край мишени к камере.',
    'Приблизь ЛЕВЫЙ край мишени к камере.',
    'Приблизь ПРАВЫЙ край мишени к камере.',
    'Отодвинь мишень подальше от камеры.',
    'Приблизь мишень, сохрани её целиком в окне.',
]

REMOTE = '''import cv2,sys,time,threading,struct
cam=cv2.VideoCapture('/dev/video0',cv2.CAP_V4L2)
if not cam.isOpened(): raise SystemExit('Камера недоступна')
cam.set(cv2.CAP_PROP_FRAME_WIDTH,640)
cam.set(cv2.CAP_PROP_FRAME_HEIGHT,480)
lock=threading.Lock()
latest=[None,0]
def reader():
 while True:
  ok,frame=cam.read()
  if not ok: break
  with lock: latest[:]=[frame,time.monotonic_ns()]
threading.Thread(target=reader,daemon=True).start()
try:
 while True:
  request=sys.stdin.buffer.read(1)
  if not request: break
  limit=time.monotonic()+5
  while latest[0] is None and time.monotonic()<limit: time.sleep(.02)
  with lock: frame,stamp=latest
  if frame is None or time.monotonic_ns()-stamp>2000000000: raise RuntimeError('Нет свежего кадра')
  if request==b'p': frame=cv2.cvtColor(cv2.resize(frame,(192,144)),cv2.COLOR_BGR2GRAY)
  elif request!=b'c': raise RuntimeError('Неизвестный запрос')
  quality=90 if request==b'c' else 25
  ok,encoded=cv2.imencode('.jpg',frame,[cv2.IMWRITE_JPEG_QUALITY,quality])
  if not ok: raise RuntimeError('Ошибка кодирования')
  data=encoded.tobytes()
  sys.stdout.buffer.write(struct.pack('!I',len(data))+data); sys.stdout.buffer.flush()
except BrokenPipeError: pass
finally: cam.release()
'''


def request_frame(ssh, mode):
    """Получить свежий просмотр или полноразмерный JPEG с качеством 90."""
    ssh.stdin.write(mode)
    size = int.from_bytes(read_exact(ssh.stdout, 4), 'big')
    if not 0 < size < 4_000_000:
        raise ValueError('некорректный размер изображения')
    image = cv2.imdecode(np.frombuffer(read_exact(ssh.stdout, size, timeout=90), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('не удалось прочитать изображение')
    return image


def detect(image):
    """Проверить все 30 внутренних углов на исходном кадре."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    ok, corners = cv2.findChessboardCorners(gray, (6, 5),
                                             cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE)
    return ok and corners is not None and len(corners) == 30


def make_panel(preview, hint, count, status=''):
    """Нарисовать русскую подсказку на панели над изображением."""
    resized = cv2.resize(preview, (768, 576), interpolation=cv2.INTER_NEAREST)
    panel = Image.new('RGB', (768, 720), (24, 24, 24))
    panel.paste(Image.fromarray(cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)), (0, 144))
    draw = ImageDraw.Draw(panel)
    font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 20)
    draw.text((10, 6), f'Кадр {count+1}/15: {hint}', fill=(255, 230, 80), font=font)
    draw.text((10, 36), 'Мишень и белое поле должны быть целиком в окне.', fill='white', font=font)
    draw.text((10, 66), 'ПРОБЕЛ — снять кадр; Q или Esc — выход.', fill='white', font=font)
    draw.text((10, 108), status, fill=(255, 120, 120) if status.startswith('Ошибка') else (130, 255, 130), font=font)
    return cv2.cvtColor(np.asarray(panel), cv2.COLOR_RGB2BGR)


def main():
    """Показать подсказки, сохранять кадры по пробелу и освободить камеру."""
    encoded = base64.b64encode(REMOTE.encode()).decode()
    remote = shlex.join(['python3', '-u', '-c', f'import base64;exec(base64.b64decode({encoded!r}))'])
    parent = ROOT / 'tmp' / 'camera-cal'
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='capture-', dir=parent))
    ssh = None
    entries = []
    window = 'Kalibrovka kamery - SPACE capture, Q finish'
    try:
        ssh = subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                                '-o', 'StrictHostKeyChecking=yes', orange_target(), remote],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        cv2.namedWindow(window, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(window, 768, 720)
        print(f'[Съёмка] Файлы: {folder}', flush=True)
        print('[Съёмка] Мишень целиком; пробел — кадр, Q или Esc — завершить.', flush=True)
        print('[Подсказка 1/15] Размести мишень в середине окна и нажми пробел.', flush=True)
        status = 'Сначала установи мишень, затем нажми пробел.'
        while True:
            preview = request_frame(ssh, b'p')
            index = min(len(entries), len(POSES) - 1)
            hint = POSES[index] if len(entries) < len(POSES) else 'Съёмка завершена, нажми Q.'
            cv2.imshow(window, make_panel(preview, hint, min(len(entries), len(POSES)-1), status))
            key = cv2.waitKey(1) & 0xFF
            if key in (27, ord('q'), ord('Q')) or cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                break
            if key != 32 or len(entries) >= len(POSES):
                continue
            print('[Кадр] Получаю полный кадр; держи мишень неподвижно.', flush=True)
            cv2.imshow(window, make_panel(preview, POSES[index], min(len(entries), 14), 'Снимаю кадр — держи мишень неподвижно.'))
            cv2.waitKey(1)
            image = request_frame(ssh, b'c')
            if image.shape[:2] != (480, 640):
                print(f'[Внимание] Размер {image.shape[1]}×{image.shape[0]} вместо 640×480; кадр не сохранён.', flush=True)
                status = 'Ошибка: неверный размер кадра; повтори снимок.'
                continue
            if not detect(image):
                print('[Внимание] Не вижу все 30 углов. Проверь свет, резкость и границы; повтори пробел.', flush=True)
                status = 'Ошибка: не вижу все углы. Отодвинь мишень и повтори.'
                continue
            filename = f'frame_{len(entries)+1:02d}.png'
            if not cv2.imwrite(str(folder / filename), image):
                raise OSError('не удалось сохранить кадр')
            entries.append({'file': filename, 'pose_hint': POSES[index], 'corners': 30})
            (folder / 'manifest.json').write_text(json.dumps({'images': entries, 'size': [640, 480],
               'note': 'Кадры переданы JPEG quality 90 и сохранены PNG; обнаружение углов не гарантирует качество калибровки.'},
               ensure_ascii=False, indent=2) + '\n')
            print(f'[Кадр] {len(entries)}/{len(POSES)} сохранён: {filename}', flush=True)
            status = f'Кадр {len(entries)} сохранён. Установи следующее положение.'
            if len(entries) < len(POSES):
                print(f'[Подсказка {len(entries)+1}/{len(POSES)}] {POSES[len(entries)]} Нажми пробел.', flush=True)
            else:
                print('[Съёмка] 15 кадров сохранены. Нажми Q для выхода.', flush=True)
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError, cv2.error) as error:
        print(f'[Ошибка] {error}', file=sys.stderr, flush=True)
        return 1
    finally:
        cv2.destroyAllWindows()
        if ssh is not None:
            if ssh.stdin:
                ssh.stdin.close()
            try:
                ssh.wait(timeout=5)
            except subprocess.TimeoutExpired:
                ssh.terminate()
                try:
                    ssh.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    ssh.kill()
                    ssh.wait()
    print(f'[Съёмка] Сохранено {len(entries)} кадров в {folder}; калибровка ещё не рассчитана.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
