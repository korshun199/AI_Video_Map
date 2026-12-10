#!/usr/bin/env python3
"""Контроль температуры Orange Pi во время стендовых проверок."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


class TemperatureError(Exception):
    """Датчики температуры отсутствуют или выдали неверные данные."""


def read_temperatures(root: Path) -> list[tuple[str, float]]:
    """Считать все доступные thermal_zone в градусах Цельсия."""
    readings = []
    for zone in sorted(root.glob("thermal_zone*")):
        temperature_file = zone / "temp"
        if not temperature_file.is_file():
            continue
        try:
            millidegrees = int(temperature_file.read_text().strip())
            name = (zone / "type").read_text().strip() or zone.name
        except (OSError, ValueError) as error:
            raise TemperatureError(f"Не удалось прочитать {zone}: {error}") from error
        degrees = millidegrees / 1000.0
        if not -40 <= degrees <= 150:
            raise TemperatureError(f"Неверная температура {name}: {degrees:.1f} °C")
        readings.append((name, degrees))
    if not readings:
        raise TemperatureError(f"Датчики не найдены в {root}")
    return readings


def show_temperatures(readings: list[tuple[str, float]], warn: float) -> float:
    """Вывести показания и вернуть максимальную температуру."""
    maximum = max(degrees for _, degrees in readings)
    values = ", ".join(f"{name}={degrees:.1f}°C" for name, degrees in readings)
    level = "ВНИМАНИЕ" if maximum >= warn else "норма"
    print(f"Температура: {values}; максимум {maximum:.1f}°C ({level})", flush=True)
    return maximum


def stop_command(process: subprocess.Popen) -> None:
    """Остановить всю группу запущенной нагрузки при перегреве или ошибке."""
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def monitor(root: Path, warn: float, stop: float, interval: float,
            command: list[str], once: bool) -> int:
    """Следить за датчиками и останавливать команду при превышении порога."""
    process = None
    try:
        first = read_temperatures(root)
        if show_temperatures(first, warn) >= stop:
            print(f"Порог {stop:.1f}°C достигнут; нагрузка не запущена", file=sys.stderr)
            return 3
        if once:
            return 0
        if command:
            process = subprocess.Popen(command, start_new_session=True)
        while True:
            time.sleep(interval)
            readings = read_temperatures(root)
            if show_temperatures(readings, warn) >= stop:
                print(f"Порог {stop:.1f}°C достигнут; останавливаю нагрузку", file=sys.stderr)
                if process is not None:
                    stop_command(process)
                return 3
            if process is not None and process.poll() is not None:
                return process.returncode
    except TemperatureError as error:
        print(f"Ошибка контроля температуры: {error}", file=sys.stderr)
        if process is not None:
            stop_command(process)
        return 4
    except KeyboardInterrupt:
        if process is not None:
            stop_command(process)
        return 130
    except OSError as error:
        print(f"Не удалось запустить или остановить команду: {error}", file=sys.stderr)
        if process is not None:
            stop_command(process)
        return 5


def main() -> int:
    """Разобрать параметры и запустить контроль температуры."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="один замер и выход")
    parser.add_argument("--warn", type=float, default=65.0, help="порог предупреждения, °C")
    parser.add_argument("--stop", type=float, default=70.0, help="порог остановки, °C")
    parser.add_argument("--interval", type=float, default=2.0, help="интервал измерений, с")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="команда после -- для защиты")
    args = parser.parse_args()
    if not -40 < args.warn < args.stop <= 150 or args.interval <= 0:
        parser.error("нужны -40 < warn < stop <= 150 и interval > 0")
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.once and command:
        parser.error("--once нельзя использовать вместе с командой")

    # При закрытии SSH также завершаем защищаемую нагрузку.
    def interrupt(_number, _frame):
        """Преобразовать сигнал завершения в штатную остановку команды."""
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    return monitor(Path("/sys/class/thermal"), args.warn, args.stop,
                   args.interval, command, args.once)


if __name__ == "__main__":
    sys.exit(main())
