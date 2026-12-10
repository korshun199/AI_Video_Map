#!/usr/bin/env python3
"""Запись видео Raspberry Pi 5 с автоматическим или ручным запуском."""

import argparse
import configparser
import math
import os
import selectors
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path


# Временная папка для проверки без камеры и внешней карты.
PROJECT_TMP = Path(__file__).resolve().parent / "tmp"
# Основные настройки лежат рядом с программой, независимо от рабочей папки.
DEFAULT_CONFIG = Path(__file__).resolve().with_name("rec.ini")


class Recorder:
    """Запускает и останавливает один процесс записи в выбранное хранилище."""

    def __init__(self, directory: Path, synthetic: bool, min_free_gib: float, mountpoint: Path = None):
        """Проверяет существующую папку и сохраняет идентификатор файловой системы."""
        self.directory = directory.resolve(strict=True)
        if not self.directory.is_dir():
            raise ValueError(f"Не каталог: {self.directory}")
        self.synthetic = synthetic
        self.mountpoint = None
        if synthetic:
            if not self.directory.is_relative_to(PROJECT_TMP.resolve()):
                raise ValueError("Тестовое видео разрешено записывать только в tmp проекта")
        else:
            self.mountpoint = mountpoint.resolve(strict=True)
            if not os.path.ismount(self.mountpoint):
                raise ValueError("Укажите точку монтирования карты, а не произвольный каталог")
            if not self.directory.is_relative_to(self.mountpoint):
                raise ValueError("Каталог записи должен находиться на указанной карте")
            if self.directory.stat().st_dev != self.mountpoint.stat().st_dev:
                raise ValueError("Каталог записи находится на другой файловой системе")
        self.device = self.directory.stat().st_dev
        self.min_free_bytes = int(min_free_gib * 1024 ** 3)
        self.process = None
        self.path = None
        self.executable = shutil.which("ffmpeg" if synthetic else "rpicam-vid")
        if not self.executable:
            raise FileNotFoundError("Не найден ffmpeg" if synthetic else "Не найден rpicam-vid")

    def check_storage(self) -> None:
        """Проверяет, что выбранная файловая система доступна и место не закончилось."""
        if not self.directory.is_dir() or self.directory.stat().st_dev != self.device:
            raise RuntimeError("Хранилище отключено или заменено")
        if not self.synthetic and (not os.path.ismount(self.mountpoint) or self.mountpoint.stat().st_dev != self.device):
            raise RuntimeError("Карта больше не смонтирована")
        if shutil.disk_usage(self.directory).free <= self.min_free_bytes:
            raise RuntimeError("Недостаточно свободного места для записи")

    def start(self) -> None:
        """Создаёт новый уникальный файл и запускает камеру или тестовый источник."""
        if self.process is not None:
            raise RuntimeError("Запись уже запущена")
        self.check_storage()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.directory / f"video_{stamp}_{uuid.uuid4().hex[:8]}.mp4"
        # Резервируем имя: существующие файлы никогда не перезаписываются.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        if self.synthetic:
            command = [self.executable, "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-movflags", "+empty_moov+frag_keyframe+default_base_moof", "-y", str(path)]
        else:
            command = [self.executable, "--nopreview", "--timeout", "0", "--codec", "libav", "--libav-video-codec", "libx264", "--width", "1280", "--height", "720", "--framerate", "30", "--output", str(path)]
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL)
        except OSError as exc:
            raise RuntimeError(f"Не удалось запустить запись: {exc}; зарезервирован файл {path}") from exc
        self.path = path
        print(f"[ЗАПИСЬ] Процесс запущен, файл: {path}", flush=True)

    def stop(self) -> bool:
        """Просит процесс завершиться и закрыть файл; сообщает о нештатном завершении."""
        if self.process is None:
            print("[ЗАПИСЬ] Не активна", flush=True)
            return True
        process, path = self.process, self.path
        forced = False  # Пришлось ли принудительно завершить процесс.
        if process.poll() is None:
            try:
                process.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                forced = True
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    process.wait()
        self.process, self.path = None, None
        # FFmpeg при штатном завершении по SIGINT может вернуть 255.
        # Код 255 при SIGINT допускается только для тестового FFmpeg.
        successful = process.returncode == 0 or (self.synthetic and process.returncode == 255)
        if forced or not successful:
            print(f"[ОШИБКА] Запись завершилась с кодом {process.returncode}: {path}", flush=True)
            return False
        else:
            print(f"[ЗАПИСЬ] Остановлена: {path}", flush=True)
            return True

    def poll(self) -> None:
        """Отслеживает состояние процесса, карты и свободного места."""
        if self.process is None:
            return
        if self.process.poll() is not None:
            code, path = self.process.returncode, self.path
            self.process, self.path = None, None
            print(f"[ОШИБКА] Процесс записи завершился с кодом {code}: {path}", flush=True)
            return
        try:
            self.check_storage()
        except (OSError, RuntimeError) as exc:
            print(f"[ОШИБКА] {exc}; останавливаю запись", flush=True)
            self.stop()


def load_delay(path: Path) -> float:
    """Читает неотрицательную задержку записи в секундах из конфига."""
    config = configparser.ConfigParser(interpolation=None)  # Настройки без подстановок.
    try:
        with path.open(encoding="utf-8") as source:
            config.read_file(source)
        delay = config.getfloat("record", "start_delay_seconds")  # Время ожидания в секундах.
    except (OSError, UnicodeError, configparser.Error, ValueError) as exc:
        raise ValueError(f"Не удалось прочитать задержку из {path}: {exc}") from exc
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("start_delay_seconds должен быть конечным неотрицательным числом")
    return delay


def record_auto(recorder: Recorder, delay_seconds: float = 0) -> int:
    """Запускает запись после задержки и останавливает её по сигналу завершения."""
    stop_requested = False  # Запрос останова от системы или пользователя.

    def request_stop(_signum, _frame):
        """Запоминает запрос остановки, не прерывая запуск дочернего процесса."""
        nonlocal stop_requested
        stop_requested = True

    old_term = signal.signal(signal.SIGTERM, request_stop)  # Прежний обработчик SIGTERM.
    old_int = signal.signal(signal.SIGINT, request_stop)  # Прежний обработчик SIGINT.
    result = 0  # Код завершения программы для службы.
    try:
        if delay_seconds > 0:
            print(f"[ОЖИДАНИЕ] Начало записи через {delay_seconds:g} с", flush=True)
        # Монотонные часы не зависят от изменения даты и системного времени.
        deadline = time.monotonic() + delay_seconds
        while not stop_requested:
            remaining = deadline - time.monotonic()  # Осталось ждать, секунд.
            if remaining <= 0:
                break
            time.sleep(min(remaining, 0.5))
        if not stop_requested:
            recorder.start()
        while not stop_requested:
            recorder.poll()
            if recorder.process is None:
                result = 1
                break
            time.sleep(0.5)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr, flush=True)
        result = 1
    finally:
        if stop_requested:
            print("[ВЫХОД] Останавливаю запись", flush=True)
        try:
            if not recorder.stop():
                result = 1
        except OSError as exc:
            print(f"[ОШИБКА] Не удалось остановить запись: {exc}", file=sys.stderr, flush=True)
            result = 1
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
    return result


def main() -> int:
    """Запускает автоматическую запись или обрабатывает команды стандартного ввода."""
    parser = argparse.ArgumentParser(description="Основа записи камеры Raspberry Pi 5")
    parser.add_argument("--mount", type=Path, help="Существующая точка монтирования карты")
    parser.add_argument("--dir", type=Path, help="Существующий каталог записи на карте; по умолчанию корень карты")
    parser.add_argument("--test-dir", type=Path, help="Тест с искусственным видео: каталог внутри tmp проекта")
    parser.add_argument("--min-free-gib", type=float, default=2.0, help="Запас свободного места, ГиБ")
    parser.add_argument("--auto", action="store_true", help="Начать запись с задержкой из конфига и работать без стандартного ввода")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Конфиг автоматической записи; по умолчанию rec.ini рядом с программой")
    args = parser.parse_args()
    if (args.mount is None) == (args.test_dir is None):
        parser.error("Укажите ровно один параметр: --mount или --test-dir")
    if args.test_dir is not None and args.dir is not None:
        parser.error("--dir используется только с --mount")
    if not math.isfinite(args.min_free_gib) or args.min_free_gib < 0:
        parser.error("Запас свободного места должен быть конечным и неотрицательным")
    try:
        delay = load_delay(args.config) if args.auto else 0  # Ручной режим не использует задержку.
        recorder = Recorder(args.test_dir or args.dir or args.mount, args.test_dir is not None, args.min_free_gib, args.mount)
        recorder.check_storage()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr, flush=True)
        return 1
    if args.auto:
        return record_auto(recorder, delay)
    print("[ГОТОВО] Команды: start, stop, status, exit. Приёмник пульта пока не подключён.", flush=True)
    selector = selectors.DefaultSelector()
    pending = b""
    try:
        selector.register(sys.stdin, selectors.EVENT_READ)
        while True:
            recorder.poll()
            if b"\n" not in pending:
                events = selector.select(timeout=1.0)
                if not events:
                    continue
                chunk = os.read(sys.stdin.fileno(), 4096)
                if not chunk:
                    break
                pending += chunk
                if b"\n" not in pending:
                    continue
            line, pending = pending.split(b"\n", 1)
            command = line.decode("utf-8", errors="replace").strip().lower()
            try:
                if command == "start":
                    recorder.start()
                elif command == "stop":
                    recorder.stop()
                elif command == "status":
                    print("[СОСТОЯНИЕ] " + ("запись активна" if recorder.process is not None else "запись выключена"), flush=True)
                elif command in ("exit", "quit"):
                    break
                else:
                    print(f"[ОШИБКА] Неизвестная команда: {command}", flush=True)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"[ОШИБКА] {exc}", flush=True)
    except KeyboardInterrupt:
        print("\n[ВЫХОД] Останавливаю запись", flush=True)
    finally:
        selector.close()
        recorder.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
