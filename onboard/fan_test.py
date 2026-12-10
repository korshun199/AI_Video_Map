#!/usr/bin/env python3
"""Кратковременно проверить PWM-вентилятор Orange Pi 5 и вернуть исходное значение."""

import os
from pathlib import Path
import signal
import sys
import time


def find_fan() -> Path:
    """Найти единственный PWM-вентилятор платы по имени драйвера."""
    candidates = []
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        name = hwmon / "name"
        if name.exists() and name.read_text().strip() == "pwmfan":
            candidates.append(hwmon / "pwm1")
    if len(candidates) != 1 or not candidates[0].exists():
        raise RuntimeError(f"Ожидался один pwmfan, найдено {len(candidates)}")
    return candidates[0]


def soc_temperature() -> float:
    """Считать температуру SoC перед изменением PWM и во время опыта."""
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        name = zone / "type"
        if name.exists() and name.read_text().strip() == "soc-thermal":
            return int((zone / "temp").read_text().strip()) / 1000
    raise RuntimeError("Не найден датчик soc-thermal")


def main() -> int:
    """Подать полный PWM на восемь секунд и восстановить прежнее значение."""
    if os.geteuid() != 0:
        print("Для проверки PWM нужен sudo на Orange Pi", file=sys.stderr)
        return 2

    # При закрытии SSH и Ctrl+C блок finally вернёт исходный PWM.
    def interrupt(_number, _frame):
        """Прервать опыт с восстановлением режима вентилятора."""
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        temperature = soc_temperature()
        if temperature >= 50:
            print(f"SoC {temperature:.1f}°C: ручной тест при нагретой плате отменён", file=sys.stderr)
            return 3
        pwm = find_fan()
        previous = int(pwm.read_text().strip())
        print(f"SoC {temperature:.1f}°C; PWM до теста {previous}; путь {pwm}", flush=True)
        try:
            pwm.write_text("255\n")
            for second in range(8):
                time.sleep(1)
                temperature = soc_temperature()
                current = int(pwm.read_text().strip())
                print(f"{second + 1} с: SoC {temperature:.1f}°C, PWM {current}; "
                      "вентилятор должен вращаться", flush=True)
                if temperature >= 50:
                    print("Температура достигла автоматического порога; завершаю тест", flush=True)
                    break
        finally:
            pwm.write_text(f"{previous}\n")
            restored = int(pwm.read_text().strip())
            print(f"PWM восстановлен: {restored} (было {previous})", flush=True)
            if restored != previous:
                raise RuntimeError("Не удалось подтвердить восстановление PWM")
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Ошибка проверки вентилятора: {error}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
