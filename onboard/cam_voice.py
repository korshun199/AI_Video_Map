#!/usr/bin/env python3
"""Стендовая съёмка мишени с командами оператора и цветным предпросмотром."""
import base64
import json
from pathlib import Path
import select
import shlex
import subprocess
import sys
import tempfile

import cv2

from cam_cal_capture import REMOTE, detect, request_frame
from pilot import orange_target

ROOT = Path(__file__).resolve().parent.parent


def main():
    """Принимать команды capture/status/quit, сохраняя распознанные кадры."""
    parent = ROOT / 'tmp' / 'camera-cal'
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='voice-', dir=parent))
    source = REMOTE.replace("if request==b'p': frame=cv2.cvtColor(cv2.resize(frame,(192,144)),cv2.COLOR_BGR2GRAY)",
                            "if request==b'p': frame=cv2.resize(frame,(320,240))")
    source = source.replace('quality=90 if request==b\'c\' else 25',
                            'quality=90 if request==b\'c\' else 45')
    encoded = base64.b64encode(source.encode()).decode()
    remote = shlex.join(['python3', '-u', '-c', f'import base64;exec(base64.b64decode({encoded!r}))'])
    ssh = None
    entries = []
    window = 'Misha i kamera - cvet (Q = exit)'
    try:
        ssh = subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                                '-o', 'StrictHostKeyChecking=yes', orange_target(), remote],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        cv2.namedWindow(window, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(window, 640, 480)
        print(json.dumps({'event': 'ready', 'directory': str(folder), 'commands': ['capture', 'status', 'quit']}, ensure_ascii=False), flush=True)
        while True:
            preview = request_frame(ssh, b'p')
            cv2.imshow(window, preview)
            key = cv2.waitKey(1) & 0xFF
            if key in (27, ord('q'), ord('Q')) or cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                break
            if not select.select([sys.stdin], [], [], 0)[0]:
                continue
            command = sys.stdin.readline()
            if not command or command.strip() == 'quit':
                break
            if command.strip() == 'status':
                print(json.dumps({'event': 'status', 'count': len(entries)}, ensure_ascii=False), flush=True)
                continue
            if command.strip() != 'capture':
                print(json.dumps({'event': 'error', 'message': 'Неизвестная команда'}, ensure_ascii=False), flush=True)
                continue
            print(json.dumps({'event': 'capturing', 'next': len(entries)+1}, ensure_ascii=False), flush=True)
            image = request_frame(ssh, b'c')
            if image.shape[:2] != (480, 640) or not detect(image):
                print(json.dumps({'event': 'rejected', 'message': 'Не обнаружены 30 углов или неверное разрешение', 'count': len(entries)}, ensure_ascii=False), flush=True)
                continue
            filename = f'frame_{len(entries)+1:02d}.png'
            if not cv2.imwrite(str(folder / filename), image):
                raise OSError('не удалось сохранить кадр')
            entries.append({'file': filename, 'corners': 30})
            (folder / 'manifest.json').write_text(json.dumps({'images': entries, 'size': [640, 480],
                'note': 'Передача JPEG quality 90; распознавание не проверяет резкость и разнообразие.'},
                ensure_ascii=False, indent=2) + '\n')
            print(json.dumps({'event': 'saved', 'file': str(folder / filename), 'count': len(entries)}, ensure_ascii=False), flush=True)
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError, cv2.error) as error:
        print(json.dumps({'event': 'error', 'message': str(error)}, ensure_ascii=False), file=sys.stderr, flush=True)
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
    print(json.dumps({'event': 'finished', 'count': len(entries), 'directory': str(folder)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
