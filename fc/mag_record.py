#!/usr/bin/env python3
"""Запись магнитных показаний с отдельным 15-секундным таймером для каждой стороны."""

from __future__ import annotations

import argparse
import json
import math
import os
import select
import sys
import termios
import time
import tty
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import serial
from pymavlink.dialects.v20 import ardupilotmega as mavlink

from magcal import CALIBRATION_STEPS, find_port


class Recorder:
    """Принимает телеметрию по одному USB-порту и сохраняет измерения в JSONL."""

    def __init__(self, port: str, file: Any) -> None:
        self.link = serial.Serial(port, baudrate=115200, timeout=0.1, exclusive=True)
        self.mav = mavlink.MAVLink(self.link, srcSystem=255, srcComponent=190)
        self.mav.robust_parsing = True
        self.file = file
        self.system: int | None = None
        self.component: int | None = None
        self.last_heartbeat = 0.0
        self.last_gcs_heartbeat = 0.0
        self.last_sample = 0.0
        self.samples = 0
        self.step = 0
        self.phase = "preparation"

    def event(self, event: str, **fields: Any) -> None:
        """Сохраняет событие с отметкой времени и текущим положением."""
        record = {
            "time_utc": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "step": self.step,
            "phase": self.phase,
            **fields,
        }
        self.file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.file.flush()

    def poll(self) -> None:
        """Читает телеметрию, отмечает связь и записывает магнитные компоненты."""
        now = time.monotonic()
        if self.system is not None and now - self.last_gcs_heartbeat >= 1:
            self.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, mavlink.MAV_STATE_ACTIVE)
            self.last_gcs_heartbeat = now
        data = self.link.read(512)
        for msg in self.mav.parse_buffer(data) or []:
            if msg is None:
                continue
            kind = msg.get_type()
            if kind == "HEARTBEAT" and msg.autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
                if self.system is None:
                    self.system, self.component = msg.get_srcSystem(), msg.get_srcComponent()
                if (msg.get_srcSystem(), msg.get_srcComponent()) != (self.system, self.component):
                    continue
                self.last_heartbeat = time.monotonic()
                if msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
                    raise RuntimeError("полётник сообщает ARMED; запись остановлена")
            elif kind == "RAW_IMU" and self.system is not None and msg.get_srcSystem() == self.system:
                self.last_sample = time.monotonic()
                self.samples += 1
                self.event(
                    "raw_imu", time_usec=int(msg.time_usec),
                    xmag=int(msg.xmag), ymag=int(msg.ymag), zmag=int(msg.zmag),
                    xacc=int(msg.xacc), yacc=int(msg.yacc), zacc=int(msg.zacc),
                    xgyro=int(msg.xgyro), ygyro=int(msg.ygyro), zgyro=int(msg.zgyro),
                )

    def check_link(self) -> None:
        """Останавливает процедуру при потере связи или магнитной телеметрии."""
        now = time.monotonic()
        if now - self.last_heartbeat > 5:
            raise RuntimeError("нет HEARTBEAT полётника более 5 секунд")
        if now - self.last_sample > 5:
            raise RuntimeError("нет показаний RAW_IMU более 5 секунд")

    def close(self) -> None:
        """Закрывает соединение с полётником."""
        self.link.close()


def key_pressed() -> str | None:
    """Читает одну клавишу, не задерживая приём телеметрии."""
    ready, _, _ = select.select([sys.stdin], [], [], 0)
    if not ready:
        return None
    key = sys.stdin.read(1)
    if not key:
        raise RuntimeError("терминал ввода закрыт")
    return key.lower()


def run_steps(recorder: Recorder, seconds: float = 15.0) -> None:
    """По пробелу запускает таймер для каждой из шести сторон и помечает запись."""
    for index, (title, direction) in enumerate(CALIBRATION_STEPS, 1):
        recorder.step, recorder.phase = index, "position"
        recorder.event("position_prompt", title=title)
        print(f"\n\033[1;36m[Шаг {index}/6 — ПОЛОЖЕНИЕ] {title}\033[0m", flush=True)
        print(f"{direction} Установи дрон; когда готов — нажми ПРОБЕЛ. q — выход.", flush=True)
        while True:
            recorder.poll()
            recorder.check_link()
            key = key_pressed()
            if key == "q":
                raise KeyboardInterrupt
            if key == " ":
                break

        recorder.phase = "rotation"
        recorder.event("rotation_start", duration_seconds=seconds, title=title)
        start_count = recorder.samples
        deadline = time.monotonic() + seconds
        last_remaining = None
        print("Поворачивай весь дрон вокруг вертикали на полный круг, удерживая ту же сторону к полу.", flush=True)
        while True:
            now = time.monotonic()
            remaining = max(0, math.ceil(deadline - now))
            if remaining != last_remaining:
                print(f"[Шаг {index}/6: {title}] Осталось: {remaining} сек", flush=True)
                last_remaining = remaining
            if remaining == 0:
                break
            recorder.poll()
            recorder.check_link()
            if key_pressed() == "q":
                raise KeyboardInterrupt
        count = recorder.samples - start_count
        recorder.event("rotation_end", title=title, samples=count)
        if count == 0:
            raise RuntimeError(f"на шаге {index} не получено ни одного показания")
        print(f"[Шаг {index}/6] Время вышло. Останови вращение; записано показаний: {count}.", flush=True)


def main() -> int:
    """Запускает запись после проверки терминала, связи и живых показаний."""
    parser = argparse.ArgumentParser(description="Запись магнитометра: шесть положений по 15 секунд.")
    parser.add_argument("--port", default=None, help="USB-порт ArduPilot; по умолчанию определяется автоматически")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        print("[ОШИБКА] Нужен интерактивный терминал: положения подтверждаются пробелом.", flush=True)
        return 2
    recorder = None
    old_settings = None
    try:
        port = find_port(args.port)
        print(f"[Связь] Открываю {port}. Если порт занят, отключи его в Mission Planner.", flush=True)
        directory = Path(__file__).resolve().parents[1] / "tmp"
        directory.mkdir(parents=True, exist_ok=True)
        filename = directory / f"mag-record-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jsonl"
        descriptor = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            recorder = Recorder(port, file)
            recorder.event("session_start", port=port)
            deadline = time.monotonic() + 8
            while recorder.system is None and time.monotonic() < deadline:
                recorder.poll()
            if recorder.system is None:
                raise RuntimeError("не получен HEARTBEAT ArduPilot")
            # Запрашиваем только поток телеметрии; калибровку и параметры не меняем.
            recorder.mav.request_data_stream_send(recorder.system, recorder.component, mavlink.MAV_DATA_STREAM_RAW_SENSORS, 5, 1)
            deadline = time.monotonic() + 8
            while not recorder.samples and time.monotonic() < deadline:
                recorder.poll()
            if not recorder.samples:
                raise RuntimeError("нет показаний RAW_IMU после запроса потока")
            print(f"[Запись] Показания идут. Файл: {filename}", flush=True)
            print("[Важно] Это запись данных, не калибровка. Снятие показаний идёт непрерывно; q — остановить.", flush=True)
            print("Нос — сторона камеры; лево и право — если смотреть от хвоста к носу.", flush=True)
            old_settings = termios.tcgetattr(sys.stdin.fileno())
            tty.setcbreak(sys.stdin.fileno())
            input_settings = termios.tcgetattr(sys.stdin.fileno())
            input_settings[3] &= ~termios.ECHO
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, input_settings)
            run_steps(recorder)
            recorder.phase = "complete"
            recorder.event("session_complete", samples=recorder.samples)
            print(f"\n[ГОТОВО] Шесть положений записаны. Всего показаний: {recorder.samples}. Файл: {filename}", flush=True)
        return 0
    except KeyboardInterrupt:
        print("\n[ОСТАНОВЛЕНО] Запись прервана; уже полученные данные сохранены.", flush=True)
        return 130
    except (OSError, serial.SerialException, RuntimeError, ValueError, termios.error) as error:
        print(f"[ОШИБКА] {error}", flush=True)
        return 1
    finally:
        if old_settings is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_settings)
        if recorder is not None:
            recorder.close()


if __name__ == "__main__":
    sys.exit(main())
