#!/usr/bin/env python3
"""Сохранить текущую Flash, записать диагностическое приложение и сверить результат."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


# Константы проекта, цели DFU и границы памяти конкретной TBF81.
PROJECT_DIR = Path(__file__).resolve().parents[1]  # Корень проекта.
TMP_DIR = PROJECT_DIR / "tmp"  # Локальная папка временных артефактов.
USB_PATH = "3-1"  # Проверенный USB-путь контроллера.
USB_ID = "0483:df11"  # Идентификатор системного ROM DFU STM32.
USB_SERIAL = "367136493235"  # Серийный номер проверенной TBF81.
BOARD_NAME = "AIVM-TBF81-F405-Direct"  # Цель ArduPilot.
BOARD_ID = 7150  # Board ID, вшитый в APJ.
FLASH_BASE = 0x08000000  # Начало внутренней Flash STM32F405.
FLASH_SIZE = 1024 * 1024  # Полный размер внутренней Flash.
APP_LIMIT = 768 * 1024  # До этой границы расположено приложение.
DIAG_SHA256 = "9ac46df8dd6d06b128cfdb1b566a3fc6560ef72b7d8cd9e82ff38929f677cc91"  # Разрешённый диагностический образ.
KNOWN_GOOD_READBACK = TMP_DIR / "tbf81-uartdiag-flash-9a41nu9b/readback.bin"  # Последний полный проверенный образ платы.
KNOWN_GOOD_APP_SIZE = 754044  # Размер установленной диагностической версии.
KNOWN_GOOD_APP_SHA256 = "9ac46df8dd6d06b128cfdb1b566a3fc6560ef72b7d8cd9e82ff38929f677cc91"  # Её хеш.


def sha256_bytes(data):
    """Вычисляет SHA-256 переданного содержимого памяти."""
    return hashlib.sha256(data).hexdigest()


def run_command(arguments):
    """Запускает системную команду и прекращает операцию при ненулевом коде."""
    result = subprocess.run(arguments, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=False)
    if result.stdout:
        print(result.stdout.rstrip())
    if result.returncode:
        raise RuntimeError(f"Команда завершилась с кодом {result.returncode}: {arguments[0]}")
    return result.stdout


def load_diag_image():
    """Находит только ожидаемый собранный образ, проверяет Board ID, размер и SHA-256."""
    manifests = sorted(
        TMP_DIR.glob("tbf81-uartdiag.*/manifest.txt"),
        key=lambda item: item.stat().st_mtime_ns,
        reverse=True,
    )
    for manifest_path in manifests:
        values = {}
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value
        if values.get("sha256") != DIAG_SHA256:
            continue
        if values.get("board") != BOARD_NAME or values.get("board_id") != str(BOARD_ID):
            raise RuntimeError("Манифест диагностического образа относится к другой цели.")
        if values.get("flashed") != "no" or "UART2 RX byte and accepted CRSF RC-frame counters" not in values.get("diagnostic_only", ""):
            raise RuntimeError("Манифест не подтверждает непрошитый диагностический образ UART2.")
        image_path = Path(values.get("raw_image", "")).resolve()
        if not image_path.is_relative_to(PROJECT_DIR):
            raise RuntimeError("Путь BIN выходит за каталог проекта.")
        if not image_path.is_file():
            raise RuntimeError(f"Raw BIN не найден: {image_path}")
        image = image_path.read_bytes()
        if not 0 < len(image) <= APP_LIMIT:
            raise RuntimeError(f"Размер BIN {len(image)} выходит за предел приложения {APP_LIMIT}.")
        if sha256_bytes(image) != DIAG_SHA256 or int(values.get("size", "-1")) != len(image):
            raise RuntimeError("BIN не совпадает с манифестом и ожидаемым SHA-256.")
        if values.get("apj_image"):
            apj_path = Path(values["apj_image"]).resolve()
            if not apj_path.is_relative_to(PROJECT_DIR) or not apj_path.is_file():
                raise RuntimeError("APJ из манифеста отсутствует в проекте.")
        print(f"[Образ] {image_path}; размер={len(image)}; SHA-256={DIAG_SHA256}")
        return image_path, image
    raise RuntimeError("Не найден точный диагностический образ с ожидаемым SHA-256.")


def verify_dfu():
    """Проверяет системный DFU, серийный номер, Alt 0 и геометрию Flash."""
    listing = run_command(["dfu-util", "--list"])
    matching = [
        line for line in listing.splitlines()
        if f"[{USB_ID}]" in line and f'path="{USB_PATH}"' in line
        and "alt=0" in line and 'name="@Internal Flash' in line
        and f'serial="{USB_SERIAL}"' in line
    ]
    if len(matching) != 1:
        raise RuntimeError("В системном DFU не найден ровно один ожидаемый TBF81.")
    geometry = re.search(r'name="@Internal Flash\s*/(0x[0-9A-Fa-f]+)/([^\"]+)"', matching[0])
    if not geometry or int(geometry.group(1), 16) != FLASH_BASE:
        raise RuntimeError("Адрес Internal Flash не совпал с 0x08000000.")
    sections = re.findall(r"(\d+)\*(\d+)([KkMm])g", geometry.group(2))
    actual_size = sum(
        int(count) * int(size) * (1024 if unit.lower() == "k" else 1024 * 1024)
        for count, size, unit in sections
    )
    if actual_size != FLASH_SIZE:
        raise RuntimeError(f"Размер Flash по DFU {actual_size}; ожидался {FLASH_SIZE}.")
    print(f"[Цель] ROM DFU {USB_ID}; путь={USB_PATH}; серийный номер={USB_SERIAL}")
    print(f"[Геометрия] база=0x{FLASH_BASE:08X}; размер={actual_size}; приложение до {APP_LIMIT}")


def read_flash(path):
    """Считывает полную внутреннюю Flash и проверяет точный размер результата."""
    if path.exists():
        raise RuntimeError(f"Не перезаписываю существующий файл: {path}")
    run_command([
        "dfu-util", "--device", USB_ID, "--path", USB_PATH,
        "--serial", USB_SERIAL, "--alt", "0",
        "--dfuse-address", f"0x{FLASH_BASE:08X}:{FLASH_SIZE}",
        "--upload", str(path),
    ])
    if not path.is_file() or path.stat().st_size != FLASH_SIZE:
        actual_size = path.stat().st_size if path.is_file() else 0
        raise RuntimeError(f"Получено {actual_size} из {FLASH_SIZE} байт Flash.")
    path.chmod(0o600)
    print(f"[Снимок] {path}; размер={FLASH_SIZE}; SHA-256={sha256_bytes(path.read_bytes())}")


def verify_current_app(current):
    """Убеждается, что в контроллере находится ранее проверенная версия ArduCopter."""
    if not KNOWN_GOOD_READBACK.is_file() or KNOWN_GOOD_READBACK.stat().st_size != FLASH_SIZE:
        raise RuntimeError("Нет полного прежнего readback для проверки текущего приложения.")
    previous = KNOWN_GOOD_READBACK.read_bytes()
    known_app = previous[:KNOWN_GOOD_APP_SIZE]
    if sha256_bytes(known_app) != KNOWN_GOOD_APP_SHA256:
        raise RuntimeError("Сохранённый эталон приложения не совпадает с квитанцией.")
    if current[:APP_LIMIT] != previous[:APP_LIMIT]:
        raise RuntimeError("Приложение или свободная область отличается от прежнего проверенного образа.")
    print(f"[Текущая прошивка] подтверждена прежним readback; SHA-256 приложения={KNOWN_GOOD_APP_SHA256}")


def make_full_image(diag_app, current, destination):
    """Составляет полный образ: диагностическое приложение и прежнюю область параметров."""
    full_image = bytearray(b"\xFF" * FLASH_SIZE)
    full_image[:len(diag_app)] = diag_app
    full_image[APP_LIMIT:] = current[APP_LIMIT:]
    destination.write_bytes(full_image)
    destination.chmod(0o600)
    print(f"[Образ Flash] {destination}; параметрная область сохранена с адреса 0x{FLASH_BASE + APP_LIMIT:08X}")
    return bytes(full_image)


def flash_full_image(path):
    """Стирает Flash, записывает составленный образ и не отправляет команду выхода из DFU."""
    run_command([
        "dfu-util", "--device", USB_ID, "--path", USB_PATH,
        "--serial", USB_SERIAL, "--alt", "0",
        "--dfuse-address", f"0x{FLASH_BASE:08X}:mass-erase:force",
        "--download", str(path),
    ])
    print("[Запись] Полный образ передан в STM32; команда выхода из DFU не отправлялась.")


def write_receipt(path, lines):
    """Записывает результат операции в локальную квитанцию с закрытыми правами."""
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    print(f"[Квитанция] {path}")


def main():
    """Проверяет цель, сохраняет Flash, пишет диагностический образ и сверяет весь readback."""
    image_path, diag_app = load_diag_image()
    verify_dfu()
    run_dir = Path(tempfile.mkdtemp(prefix="tbf81-uartdiag-flash-", dir=TMP_DIR))
    run_dir.chmod(0o700)
    current_path = run_dir / "current.bin"  # Единственная свежая резервная копия.
    verification_path = run_dir / "verification.bin"  # Временный второй read для проверки стабильности.
    program_path = run_dir / "program.bin"  # Полный образ для массовой записи.
    readback_path = run_dir / "readback.bin"  # Полный независимый результат записи.
    receipt_path = run_dir / "result.txt"  # Краткая квитанция операции.

    read_flash(current_path)
    read_flash(verification_path)
    current = current_path.read_bytes()
    verification = verification_path.read_bytes()
    if verification != current:
        raise RuntimeError("Два последовательных чтения Flash не совпали; стирание не выполнялось.")
    verification_path.unlink()
    print("[Сверка] Два последовательных чтения Flash побайтно совпали; временный сверочный файл снят.")
    verify_current_app(current)
    full_image = make_full_image(diag_app, current, program_path)
    verify_dfu()

    print("[Стирание] Сохраняю текущую область параметров в полном образе и стираю внутреннюю Flash.")
    flash_full_image(program_path)
    verify_dfu()
    read_flash(readback_path)
    readback = readback_path.read_bytes()
    if readback != full_image:
        raise RuntimeError("Полный readback отличается от записанного образа; контроллер оставлен в DFU.")
    if readback[APP_LIMIT:] != current[APP_LIMIT:]:
        raise RuntimeError("Параметры после записи не совпали с актуальным снимком Flash.")
    if readback[:len(diag_app)] != diag_app:
        raise RuntimeError("Приложение после записи не совпало с диагностическим BIN.")

    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"Целевая плата: {BOARD_NAME}; ROM DFU {USB_ID}; USB-путь {USB_PATH}; serial {USB_SERIAL}",
        f"Время: {timestamp}",
        f"Диагностический BIN: {image_path}",
        f"Диагностический BIN SHA-256: {DIAG_SHA256}",
        f"Текущая полная Flash до записи: {current_path}",
        f"SHA-256 снимка до записи: {sha256_bytes(current)}",
        f"Полный записанный образ: {program_path}",
        f"SHA-256 полного записанного образа: {sha256_bytes(full_image)}",
        f"Полный readback после записи: {readback_path}",
        f"SHA-256 полного readback: {sha256_bytes(readback)}",
        f"Область параметров 0x{FLASH_BASE + APP_LIMIT:08X}..0x{FLASH_BASE + FLASH_SIZE - 1:08X}: совпала побайтно",
        "Результат: прошивка и полный readback совпали; контроллер оставлен в ROM DFU.",
    ]
    write_receipt(receipt_path, lines)
    print("[ГОТОВО] Диагностический образ записан и побайтно сверен; контроллер оставлен в DFU.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        sys.exit(1)
