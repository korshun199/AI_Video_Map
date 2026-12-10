#!/usr/bin/env python3
"""Экспериментальный приём переключателя CRSF для ядра записи rec.py."""

import argparse
import math
import signal
import sys
import time
from pathlib import Path

from crsf import FrameParser
from rec import Recorder


class Switch:
    """Разрешает новую запись только после устойчивого выключенного положения."""

    def __init__(self, low: int, high: int, on_high: bool, stable_frames: int):
        """Запоминает явно заданные пороги и направление переключателя."""
        self.low = low
        self.high = high
        self.on_high = on_high
        self.stable_frames = stable_frames
        self.reset()

    def reset(self) -> None:
        """Сбрасывает разрешение на запуск после ошибки или пропадания кадров."""
        self.armed = False
        self.active = False
        self.last_position = None
        self.count = 0

    def update(self, value: int):
        """Возвращает start или stop только при устойчивом изменении переключателя."""
        if value <= self.low:
            position = "on" if not self.on_high else "off"
        elif value >= self.high:
            position = "on" if self.on_high else "off"
        else:
            position = "middle"
        if position != self.last_position:
            self.last_position, self.count = position, 1
        else:
            self.count += 1
        if self.count < self.stable_frames:
            return None
        if position == "off":
            self.armed = True
            if self.active:
                self.active = False
                return "stop"
        elif position == "on" and self.armed:
            self.armed = False
            self.active = True
            return "start"
        return None


def main() -> int:
    """Читает явно выбранный последовательный порт и управляет только записью."""
    parser = argparse.ArgumentParser(description="Экспериментальная запись от переключателя CRSF")
    storage = parser.add_mutually_exclusive_group(required=True)
    storage.add_argument("--mount", type=Path, help="Точка монтирования карты")
    storage.add_argument("--test-dir", type=Path, help="Искусственное видео только в tmp проекта")
    parser.add_argument("--dir", type=Path, help="Существующий каталог записи на карте")
    parser.add_argument("--port", required=True, help="Последовательный порт приёмника")
    parser.add_argument("--baud", type=int, required=True, help="Скорость порта из документации приёмника")
    parser.add_argument("--channel", type=int, required=True, help="Отдельный RC-канал записи: 5–16")
    parser.add_argument("--low", type=int, required=True, help="Нижний порог в единицах CRSF")
    parser.add_argument("--high", type=int, required=True, help="Верхний порог в единицах CRSF")
    parser.add_argument("--on", choices=("high", "low"), required=True, help="Положение, включающее запись")
    parser.add_argument("--timeout", type=float, default=1.0, help="Остановка при отсутствии пакетов каналов, с")
    parser.add_argument("--min-free-gib", type=float, default=2.0, help="Запас свободного места на карте, ГиБ")
    args = parser.parse_args()
    if not 5 <= args.channel <= 16:
        parser.error("Канал записи должен быть в диапазоне 5–16 и не использоваться управлением")
    if not 0 <= args.low < args.high <= 2047:
        parser.error("Пороги должны удовлетворять 0 <= low < high <= 2047")
    if args.baud <= 0 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("Скорость порта и таймаут должны быть положительными")
    if not math.isfinite(args.min_free_gib) or args.min_free_gib < 0:
        parser.error("Запас места должен быть конечным и неотрицательным")
    if args.test_dir is not None and args.dir is not None:
        parser.error("--dir используется только с --mount")
    try:
        import serial
        recorder = Recorder(args.test_dir or args.dir or args.mount, args.test_dir is not None, args.min_free_gib, args.mount)
        recorder.check_storage()
        connection = serial.Serial(args.port, baudrate=args.baud, timeout=0.1, exclusive=True)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        print(f"[ОШИБКА] Не удалось подготовить запись или порт: {exc}", file=sys.stderr, flush=True)
        return 1
    switch = Switch(args.low, args.high, args.on == "high", stable_frames=3)
    frames = FrameParser()
    last_frame = None

    def terminate(_signal, _frame):
        """Завершает цикл, чтобы процесс записи закрыл видео."""
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    print("[ГОТОВО] Ожидаю устойчивое выключенное положение переключателя", flush=True)
    try:
        while True:
            recorder.poll()
            if switch.active and recorder.process is None:
                switch.reset()
                print("[ОШИБКА] Запись прервалась; выключите переключатель перед повтором", flush=True)
            chunk = connection.read(256)
            now = time.monotonic()
            for values in frames.feed(chunk):
                last_frame = now
                action = switch.update(values[args.channel - 1])
                if action == "start":
                    try:
                        recorder.start()
                    except (OSError, RuntimeError, ValueError) as exc:
                        switch.reset()
                        print(f"[ОШИБКА] Не удалось начать запись: {exc}", flush=True)
                elif action == "stop":
                    recorder.stop()
            if last_frame is not None and now - last_frame > args.timeout:
                print("[СВЯЗЬ] Нет пакетов каналов; останавливаю запись", flush=True)
                recorder.stop()
                switch.reset()
                frames.clear()
                last_frame = None
    except (OSError, serial.SerialException) as exc:
        print(f"[ОШИБКА] Потерян последовательный порт: {exc}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("[ВЫХОД] Останавливаю запись", flush=True)
    finally:
        recorder.stop()
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
