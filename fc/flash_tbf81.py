#!/usr/bin/env python3
"""Проверенно стереть и записать TBF81 в системном DFU, затем сверить Flash."""

import datetime
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys


PROJECT_DIR = Path(__file__).resolve().parents[1]
TMP_DIR = PROJECT_DIR / "tmp"
USB_PATH = "3-1"
USB_ID = "0483:df11"
USB_SERIAL = "367136493235"
FLASH_BASE = 0x08000000
FLASH_SIZE = 1024 * 1024
APP_LIMIT = 768 * 1024
MANIFEST = TMP_DIR / "tbf81_manifest.txt"
BACKUP_A = TMP_DIR / "bf_tbf81_flash_20261213-153805_a.bin"
BACKUP_B = TMP_DIR / "bf_tbf81_flash_20261213-153805_b.bin"
BACKUP_RECEIPT = TMP_DIR / "bf_tbf81_flash_20261213-153805.txt"


def sha256_file(path):
    """Потоково посчитать SHA-256 файла."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_command(arguments):
    """Запустить внешнюю команду, показать полный вывод и проверить код выхода."""
    result = subprocess.run(arguments, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=False)
    if result.stdout:
        print(result.stdout.rstrip())
    if result.returncode:
        raise RuntimeError(f"Команда завершилась с кодом {result.returncode}: {arguments[0]}")
    return result.stdout


def read_manifest():
    """Проверить манифест, хеш и размер подготовленного ArduCopter."""
    if not MANIFEST.is_file():
        raise RuntimeError("Нет манифеста сборки; сначала запустите ./run fc-build-tbf81.")
    values = {}
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    expected = {
        "board": "AIVM-TBF81-F405-Direct",
        "board_symbol": "AP_HW_AIVM_TBF81_F405",
        "board_id": "7150",
        "ardupilot_commit": "d9c5097c3d8333435712ffed86bca8ce00c4bb46",
        "flash_base": "0x08000000",
        "app_limit": str(APP_LIMIT),
        "bootloader": "none; update_interface=STM32 ROM DFU",
    }
    for key, value in expected.items():
        if values.get(key) != value:
            raise RuntimeError(f"В манифесте {key}={values.get(key)!r}, ожидалось {value!r}.")
    image = Path(values.get("raw_image", ""))
    if not image.is_file():
        raise RuntimeError(f"Raw-образ не найден: {image}")
    size = image.stat().st_size
    if size != int(values.get("size", "-1")) or not 0 < size <= APP_LIMIT:
        raise RuntimeError("Размер raw-образа не совпадает с манифестом или пределом Flash.")
    digest = sha256_file(image)
    if digest != values.get("sha256"):
        raise RuntimeError("SHA-256 raw-образа не совпал с манифестом.")
    print(f"[Образ] {image}; размер={size}; SHA-256={digest}")
    return image, size, digest


def verify_backup():
    """Проверить две совпадающие копии прежней внутренней Flash."""
    for path in (BACKUP_A, BACKUP_B, BACKUP_RECEIPT):
        if not path.is_file():
            raise RuntimeError(f"Перед записью нужна сохранённая копия: {path}")
    if BACKUP_A.stat().st_size != FLASH_SIZE or BACKUP_B.stat().st_size != FLASH_SIZE:
        raise RuntimeError("Размер прежней Flash отличается от ожидаемого 1 МиБ.")
    digest_a = sha256_file(BACKUP_A)
    digest_b = sha256_file(BACKUP_B)
    receipt = BACKUP_RECEIPT.read_text(encoding="utf-8")
    if digest_a != digest_b or f"Копия A SHA-256: {digest_a}" not in receipt or f"Копия B SHA-256: {digest_b}" not in receipt:
        raise RuntimeError("Две копии Flash или локальная квитанция не совпали.")
    if "Сравнение копий: совпали" not in receipt:
        raise RuntimeError("В квитанции нет подтверждения совпадения копий.")
    print(f"[Резервная копия] две копии совпали; SHA-256={digest_a}; только локально в tmp/")


def verify_dfu():
    """Проверить на системном DFU именно ожидаемый STM32 и его карту памяти."""
    device_path = Path("/sys/bus/usb/devices") / USB_PATH
    for key, expected in (("idVendor", "0483"), ("idProduct", "df11")):
        path = device_path / key
        if not path.is_file() or path.read_text(encoding="ascii").strip().lower() != expected:
            raise RuntimeError(f"На USB-порту {USB_PATH} нет ожидаемого STM32 ROM DFU.")
    listing = run_command(["dfu-util", "--list"])
    matches = [line for line in listing.splitlines()
               if f"[{USB_ID}]" in line and f'path="{USB_PATH}"' in line and "alt=0" in line
               and 'name="@Internal Flash' in line and f'serial="{USB_SERIAL}"' in line]
    if len(matches) != 1:
        raise RuntimeError("Не найден единственный ожидаемый TBF81 STM32 в alt0 Internal Flash.")
    geometry = re.search(r'name="@Internal Flash\s*/(0x[0-9A-Fa-f]+)/([^\"]+)"', matches[0])
    if not geometry or int(geometry.group(1), 16) != FLASH_BASE:
        raise RuntimeError("Адрес начала внутренней Flash не совпал с 0x08000000.")
    sections = re.findall(r"(\d+)\*(\d+)([KkMm])g", geometry.group(2))
    actual_size = sum(int(count) * int(size) * (1024 if unit.lower() == "k" else 1024 * 1024)
                      for count, size, unit in sections)
    if actual_size != FLASH_SIZE:
        raise RuntimeError(f"Размер Flash по DFU {actual_size}; ожидался {FLASH_SIZE}.")
    print(f"[Цель] ROM DFU {USB_ID}, USB-путь={USB_PATH}, серийный номер={USB_SERIAL}")
    print(f"[Flash] адрес=0x{FLASH_BASE:08X}; размер={actual_size} байт; alt0")


def readback(path):
    """Прочитать все 1 МиБ после записи для побайтной сверки приложения и стёртой области."""
    run_command([
        "dfu-util", "--device", USB_ID, "--path", USB_PATH,
        "--serial", USB_SERIAL, "--alt", "0",
        "--dfuse-address", f"0x{FLASH_BASE:08X}:{FLASH_SIZE}",
        "--upload", str(path),
    ])
    if not path.is_file() or path.stat().st_size != FLASH_SIZE:
        received = path.stat().st_size if path.is_file() else 0
        raise RuntimeError(f"Неполное чтение после записи: {received} из {FLASH_SIZE} байт.")


def main():
    """Проверить образ и резерв, стереть внутреннюю Flash, записать и прочитать результат."""
    image, image_size, image_hash = read_manifest()
    verify_backup()
    verify_dfu()
    print("[Стирание] Стираю всю внутреннюю Flash STM32; проверенная копия прежней прошивки сохранена.")
    run_command([
        "dfu-util", "--device", USB_ID, "--path", USB_PATH,
        "--serial", USB_SERIAL, "--alt", "0",
        "--dfuse-address", f"0x{FLASH_BASE:08X}:mass-erase:force",
        "--download", str(image),
    ])
    print("[Запись] Raw ArduCopter записан с адреса 0x08000000; сброс/выход из DFU не запрашивался.")

    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    after_path = TMP_DIR / f"tbf81_after_{timestamp}.bin"
    receipt_path = TMP_DIR / f"tbf81_flash_{timestamp}.txt"
    if after_path.exists() or receipt_path.exists():
        raise RuntimeError("Имя файла readback занято; остановка без перезаписи существующих файлов.")
    verify_dfu()
    readback(after_path)
    after_path.chmod(0o600)
    owner_uid, owner_gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if owner_uid and owner_gid:
        os.chown(after_path, int(owner_uid), int(owner_gid))
    data = after_path.read_bytes()
    if data[:image_size] != image.read_bytes():
        raise RuntimeError(f"Прочитанная область приложения не совпала с образом: {after_path}")
    if data[image_size:] != b"\xFF" * (FLASH_SIZE - image_size):
        raise RuntimeError("Внутренняя Flash после конца приложения не полностью стёрта.")
    after_hash = sha256_file(after_path)
    lines = [
        "Целевая плата: TBF81_GENERIC_F4UNI / STM32F405 / ROM DFU 0483:df11",
        f"USB-путь: {USB_PATH}; серийный номер: {USB_SERIAL}",
        "Операция: mass erase внутренней Flash и запись raw ArduCopter без сброса",
        f"Адрес образа: 0x{FLASH_BASE:08X}; размер приложения: {image_size}",
        f"SHA-256 образа: {image_hash}",
        f"SHA-256 прочитанной полной Flash: {after_hash}",
        f"Побайтная проверка приложения: совпала; остаток {FLASH_SIZE-image_size} байт = 0xFF",
        f"Readback: {after_path}",
        "Старая внутренняя Flash сохранена двумя совпадающими копиями до записи.",
        "Состояние: контроллер оставлен в ROM DFU; новая прошивка не запускалась.",
    ]
    receipt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    receipt_path.chmod(0o600)
    if owner_uid and owner_gid:
        os.chown(receipt_path, int(owner_uid), int(owner_gid))
    print(f"[Проверка] полный readback совпал; SHA-256={after_hash}")
    print(f"[Квитанция] {receipt_path}")
    print("[ГОТОВО] Прошивка записана и сверена, плата оставлена в DFU без перезапуска.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        sys.exit(1)
