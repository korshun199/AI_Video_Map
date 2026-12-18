#!/usr/bin/env python3
"""Показать актуальные кадры камеры Orange Pi на ноутбуке через SSH."""
import base64
import select
import shlex
import subprocess
import sys
import time

import cv2
import numpy as np
from pilot import orange_target


REMOTE = '''import cv2,sys,time,threading,struct
cam=cv2.VideoCapture('/dev/video0',cv2.CAP_V4L2)
if not cam.isOpened(): raise SystemExit('Камера недоступна')
lock=threading.Lock()
latest=[None,0]
def reader():
 while True:
  ok,frame=cam.read()
  if not ok: break
  with lock: latest[:]=[frame,time.monotonic_ns()]
threading.Thread(target=reader,daemon=True).start()
try:
 while sys.stdin.buffer.read(1):
  limit=time.monotonic()+5
  while latest[0] is None and time.monotonic()<limit: time.sleep(.02)
  with lock: frame,stamp=latest
  if frame is None: raise RuntimeError('Нет кадра')
  image=cv2.resize(frame,(320,240))
  ok,jpg=cv2.imencode('.jpg',image,[cv2.IMWRITE_JPEG_QUALITY,45])
  if not ok: raise RuntimeError('Ошибка кодирования')
  data=jpg.tobytes()
  sys.stdout.buffer.write(struct.pack('!I',len(data))+data); sys.stdout.buffer.flush()
except BrokenPipeError: pass
finally: cam.release()
'''


def read_exact(stream, count, timeout=10):
    """Получить точно заданное число байт без бесконечного ожидания."""
    result = bytearray()
    deadline = time.monotonic() + timeout
    while len(result) < count:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([stream], [], [], left)[0]:
            raise TimeoutError('камера не отвечает по SSH')
        chunk = stream.read(count - len(result))
        if not chunk:
            raise EOFError('поток камеры завершился')
        result.extend(chunk)
    return bytes(result)


def main():
    """Запрашивать один свежий кадр за раз и закрыть камеру при выходе."""
    encoded = base64.b64encode(REMOTE.encode()).decode()
    command = shlex.join(['python3', '-u', '-c', f'import base64;exec(base64.b64decode({encoded!r}))'])
    ssh = None
    try:
        ssh = subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                                '-o', 'StrictHostKeyChecking=yes', orange_target(), command],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        name = 'Orange Pi - kamera BK (Q = exit)'
        cv2.namedWindow(name, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(name, 640, 480)
        print('[Камера] Свежие кадры по запросу; Q или Esc — выход.', flush=True)
        while True:
            started = time.monotonic()
            ssh.stdin.write(b'\x01')
            size = int.from_bytes(read_exact(ssh.stdout, 4), 'big')
            if not 0 < size < 2_000_000:
                raise ValueError('некорректный размер кадра')
            jpg = read_exact(ssh.stdout, size)
            image = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError('не удалось прочитать изображение')
            elapsed = time.monotonic() - started
            cv2.putText(image, f'Link: {elapsed:.1f}s', (5, 16), cv2.FONT_HERSHEY_SIMPLEX,
                        .4, (0, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow(name, image)
            key = cv2.waitKey(1) & 0xFF
            if key in (27, ord('q'), ord('Q')) or cv2.getWindowProperty(name, cv2.WND_PROP_VISIBLE) < 1:
                break
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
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
    return 0


if __name__ == '__main__':
    sys.exit(main())
