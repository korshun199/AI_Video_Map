#!/usr/bin/env python3
"""Подготовить зеркальный видеовыход MiniBook для оцифровщика."""

import re
import subprocess
import sys


def prepare_display(env):
    """Согласовать область HDMI с основным экраном, сохраняя разрешение выхода."""
    try:
        result = subprocess.run(['xrandr', '--query'], env=env, text=True,
                                capture_output=True, timeout=8, check=True)
        lines = result.stdout.splitlines()
        primary = next((re.match(
            r'^\S+ connected primary (\d+)x(\d+)\+(\d+)\+(\d+)', line
        ) for line in lines if ' connected primary ' in line), None)
        output_index = next((i for i, line in enumerate(lines)
                             if re.match(r'^(?:HDMI|DP)-\S+ connected ', line)), None)
        if primary is None or output_index is None:
            print('[Видео] Основной экран или выход оцифровщика не обнаружен', file=sys.stderr,
                  flush=True)
            return

        name = lines[output_index].split()[0]
        width, height, x, y = map(int, primary.groups())
        modes = []
        for line in lines[output_index + 1:]:
            if line and not line[0].isspace():
                break
            match = re.match(r'^\s+(\d+)x(\d+)\s+(.*)', line)
            if match:
                modes.append((int(match[1]), int(match[2]), match[3]))
        if not modes:
            print('[Видео] Не удалось определить режим выхода оцифровщика', file=sys.stderr,
                  flush=True)
            return
        chosen = next((mode for mode in modes if mode[0:2] == (1920, 1080)),
                      next((mode for mode in modes if '+' in mode[2]), modes[0]))
        out_w, out_h, _ = chosen
        current = re.search(r'\b(\d+)x(\d+)\+(\d+)\+(\d+)', lines[output_index])
        if (current and tuple(map(int, current.groups())) == (width, height, x, y)
                and '*' in chosen[2]):
            return
        subprocess.run(
            ['xrandr', '--output', name, '--mode', f'{out_w}x{out_h}',
             '--pos', f'{x}x{y}', '--scale', f'{width/out_w:.6f}x{height/out_h:.6f}'],
            env=env, capture_output=True, text=True, timeout=10, check=True,
        )
        print(f'[Видео] {name}: экран {width}×{height} целиком в выходе '
              f'{out_w}×{out_h}', file=sys.stderr, flush=True)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        print(f'[Видео] Не удалось настроить выход оцифровщика: {error}', file=sys.stderr,
              flush=True)
