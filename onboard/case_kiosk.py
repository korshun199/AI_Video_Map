#!/usr/bin/env python3
"""Безопасно отключает или восстанавливает полноэкранный запуск CASE на Orange Pi."""

import glob
import os
import subprocess
import sys
from pathlib import Path

# Проверяемая модель платы, имя службы и её ожидаемое содержимое.
BOARD_MODEL = "Orange Pi 5"
UNIT_NAME = "case-kiosk.service"
UNIT_FILE = Path("/etc/systemd/system/case-kiosk.service")
EXPECTED_DESCRIPTION = "Полноэкранная пользовательская оболочка CASE"
EXPECTED_EXEC = "/usr/bin/xinit /usr/local/lib/case/case-x-session"

# Единственная резервная копия хранится во временном каталоге проекта на плате.
PROJECT_TMP = Path("/home/work/AI_Video_Map1/tmp")
UNIT_BACKUP = PROJECT_TMP / "case-kiosk.service.before_disable"
TEMP_LIMIT_C = 65.0


def command_output(arguments):
    """Выполняет безопасный запрос и возвращает его стандартный вывод."""
    result = subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=20)
    return result.stdout.strip()


def check_board_and_temperature():
    """Подтверждает Orange Pi 5 и останавливается при температуре от 65 °C."""
    model_path = Path("/proc/device-tree/model")
    if not model_path.is_file():
        raise RuntimeError("не найдено описание модели платы")
    model = model_path.read_bytes().rstrip(b"\0").decode("utf-8", errors="replace")
    if model != BOARD_MODEL:
        raise RuntimeError("неверная плата: " + model)

    temperatures = []
    for sensor_path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            temperatures.append(int(Path(sensor_path).read_text().strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    if not temperatures:
        raise RuntimeError("не удалось прочитать температуру платы")
    current_temperature = max(temperatures)
    print("[Температура] %.1f C" % current_temperature, flush=True)
    if current_temperature >= TEMP_LIMIT_C:
        raise RuntimeError("температура достигла %.1f C; действие остановлено" % TEMP_LIMIT_C)


def verify_case_unit():
    """Проверяет, что выбран именно известный системный запуск CASE."""
    if not UNIT_FILE.is_file():
        raise RuntimeError("unit-файл CASE не найден: " + str(UNIT_FILE))
    unit_text = UNIT_FILE.read_text(encoding="utf-8")
    if EXPECTED_DESCRIPTION not in unit_text or EXPECTED_EXEC not in unit_text:
        raise RuntimeError("содержимое case-kiosk.service изменилось; служба не тронута")
    fragment = command_output(["systemctl", "show", "--property=FragmentPath", "--value", UNIT_NAME])
    if fragment != str(UNIT_FILE):
        raise RuntimeError("systemd указывает на неожиданный unit-файл: " + fragment)
    return unit_text


def disable_case():
    """Сохраняет unit CASE, останавливает её и удаляет из автозапуска."""
    check_board_and_temperature()
    unit_text = verify_case_unit()
    active = command_output(["systemctl", "is-active", UNIT_NAME])
    enabled = command_output(["systemctl", "is-enabled", UNIT_NAME])
    if active != "active" or enabled != "enabled":
        raise RuntimeError("ожидались active/enabled, получены %s/%s; служба не тронута" % (active, enabled))
    if not PROJECT_TMP.is_dir():
        raise RuntimeError("каталог проекта tmp отсутствует: " + str(PROJECT_TMP))
    if UNIT_BACKUP.exists():
        raise RuntimeError("копия уже существует; не перезаписываю: " + str(UNIT_BACKUP))

    with UNIT_BACKUP.open("xb") as backup_file:
        backup_file.write(unit_text.encode("utf-8"))
        backup_file.flush()
        os.fsync(backup_file.fileno())
    os.chmod(UNIT_BACKUP, 0o600)
    print("[Резерв] " + str(UNIT_BACKUP), flush=True)

    subprocess.run(["systemctl", "disable", "--now", UNIT_NAME], check=True, timeout=60)
    active_after = subprocess.run(["systemctl", "is-active", UNIT_NAME], capture_output=True, text=True)
    enabled_after = subprocess.run(["systemctl", "is-enabled", UNIT_NAME], capture_output=True, text=True)
    if active_after.stdout.strip() != "inactive" or enabled_after.stdout.strip() != "disabled":
        raise RuntimeError("systemd не подтвердил остановку и отключение CASE")
    check_board_and_temperature()
    print("[ГОТОВО] CASE остановлена и отключена из автозагрузки.", flush=True)


def enable_case():
    """Восстанавливает unit из копии при необходимости и включает CASE."""
    check_board_and_temperature()
    if not UNIT_BACKUP.is_file():
        raise RuntimeError("резервная копия для восстановления не найдена: " + str(UNIT_BACKUP))
    backup_text = UNIT_BACKUP.read_text(encoding="utf-8")
    if EXPECTED_DESCRIPTION not in backup_text or EXPECTED_EXEC not in backup_text:
        raise RuntimeError("резервная копия не похожа на исходный unit CASE")
    if UNIT_FILE.exists():
        if UNIT_FILE.read_text(encoding="utf-8") != backup_text:
            raise RuntimeError("текущий unit отличается от копии; автоматически не перезаписываю")
    else:
        UNIT_FILE.write_text(backup_text, encoding="utf-8")
        os.chmod(UNIT_FILE, 0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)
    subprocess.run(["systemctl", "enable", "--now", UNIT_NAME], check=True, timeout=60)
    active = command_output(["systemctl", "is-active", UNIT_NAME])
    enabled = command_output(["systemctl", "is-enabled", UNIT_NAME])
    if active != "active" or enabled != "enabled":
        raise RuntimeError("systemd не подтвердил восстановление CASE")
    check_board_and_temperature()
    print("[ГОТОВО] CASE снова запускается при старте Orange Pi.", flush=True)


def main():
    """Выбирает отключение или восстановление по аргументу запуска."""
    if os.geteuid() != 0:
        raise RuntimeError("скрипт должен быть запущен через sudo")
    if len(sys.argv) != 2 or sys.argv[1] not in {"off", "on"}:
        raise RuntimeError("укажите режим off или on")
    if sys.argv[1] == "off":
        disable_case()
    else:
        enable_case()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print("[ОШИБКА] " + str(error), file=sys.stderr, flush=True)
        raise SystemExit(1)
