#!/usr/bin/env python3
"""Считать и сверить Flash Betaflight-контроллера TBF81 через ROM DFU."""

import datetime
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys


PROJECT_DIR = Path(__file__).resolve().parents[1]
TMP_DIR = PROJECT_DIR / "tmp"
USB_PORT = "3-1"
DFU_VID_PID = "0483:df11"


def run_command(arguments):
    """Выполнить команду и вернуть её текст, не скрывая код ошибки."""
    result = subprocess.run(arguments, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=False)
    output = result.stdout.strip()
    if output:
        print(output)
    if result.returncode:
        raise RuntimeError(f"Команда завершилась с кодом {result.returncode}: {arguments[0]}")
    return output


def verify_target():
    """Убедиться, что DFU совпадает с прежним USB-портом и описать Flash."""
    device_path = Path("/sys/bus/usb/devices") / USB_PORT
    vendor_path = device_path / "idVendor"
    product_path = device_path / "idProduct"
    if not vendor_path.exists() or not product_path.exists():
        raise RuntimeError(f"На USB-порту {USB_PORT} нет ожидаемого контроллера в ROM DFU.")
    vendor = vendor_path.read_text(encoding="ascii").strip().lower()
    product = product_path.read_text(encoding="ascii").strip().lower()
    if f"{vendor}:{product}" != DFU_VID_PID:
        raise RuntimeError(f"На USB-порту {USB_PORT} устройство {vendor}:{product}, ожидалось {DFU_VID_PID}.")
    listing = run_command(["dfu-util", "--list"])
    matching = [
        line for line in listing.splitlines()
        if f"[{DFU_VID_PID}]" in line
        and f'path="{USB_PORT}"' in line
        and "alt=0" in line
        and 'name="@Internal Flash' in line
    ]
    if len(matching) != 1:
        raise RuntimeError("Не найдено однозначное описание Internal Flash этой платы.")
    geometry = re.search(r'name="@Internal Flash\s*/(0x[0-9A-Fa-f]+)/([^\"]+)"', matching[0])
    if not geometry:
        raise RuntimeError("DFU не показал область Internal Flash; чтение остановлено.")
    sections = re.findall(r"(\d+)\*(\d+)([KkMm])g", geometry.group(2))
    if not sections:
        raise RuntimeError("Не удалось разобрать размер Flash из описания STM32 DFU.")
    flash_size = 0
    for count, block_size, unit in sections:
        multiplier = 1024 if unit.lower() == "k" else 1024 * 1024
        flash_size += int(count) * int(block_size) * multiplier
    if flash_size < 64 * 1024:
        raise RuntimeError(f"DFU сообщил неправдоподобный размер Flash: {flash_size} байт.")
    serial_match = re.search(r'serial="([^\"]+)"', matching[0])
    if not serial_match:
        raise RuntimeError("В описании DFU нет серийного идентификатора целевого STM32.")
    print(f"[Цель DFU] серийный номер={serial_match.group(1)}; USB-порт={USB_PORT}")
    print(f"[Карта памяти] адрес={geometry.group(1)}; внутренняя Flash={flash_size} байт")
    return geometry.group(1), flash_size, serial_match.group(1)


def sha256_file(path):
    """Вычислить SHA-256 образа потоковым чтением."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def set_private_owner(path):
    """Ограничить доступ к образу и вернуть владельца sudo-вызова."""
    path.chmod(0o600)
    owner_uid = os.environ.get("SUDO_UID")
    owner_gid = os.environ.get("SUDO_GID")
    if owner_uid and owner_gid:
        os.chown(path, int(owner_uid), int(owner_gid))


def read_copy(path, copy_label, flash_address, flash_size, serial_number):
    """Считать одну копию внутренней Flash без команд записи или сброса."""
    if path.exists():
        raise RuntimeError(f"Файл уже существует; не перезаписываю: {path}")
    partial_path = path.with_name(path.name + ".part")
    if partial_path.exists():
        raise RuntimeError(f"Остался незавершённый файл; не перезаписываю: {partial_path}")
    print(f"[DFU] Считываю копию {copy_label}: адрес {flash_address}, размер {flash_size} байт")
    try:
        run_command([
            "dfu-util", "--device", DFU_VID_PID, "--path", USB_PORT,
            "--serial", serial_number, "--alt", "0",
            "--dfuse-address", f"{flash_address}:{flash_size}",
            "--upload", str(partial_path),
        ])
    finally:
        if partial_path.exists():
            set_private_owner(partial_path)
    if not partial_path.exists() or partial_path.stat().st_size != flash_size:
        actual = partial_path.stat().st_size if partial_path.exists() else 0
        raise RuntimeError(f"Неполная копия {copy_label}: получено {actual} из {flash_size} байт.")
    digest = sha256_file(partial_path)
    partial_path.replace(path)
    set_private_owner(path)
    print(f"[Копия {copy_label}] размер={path.stat().st_size}; SHA-256={digest}; файл={path}")
    return digest


def save_metadata(path, digest_a, digest_b):
    """Сохранить локальную квитанцию копирования с закрытыми правами."""
    config_path = TMP_DIR / "bf_tbf81_before.txt"
    config_hash = sha256_file(config_path) if config_path.is_file() else "не найден"
    lines = [
        "Целевая плата: Betaflight TBF81_GENERIC_F4UNI (manufacturer @DR3434)",
        "Путь USB: 3-1; ROM DFU 0483:df11; Alt 0 Internal Flash",
        f"Копия A SHA-256: {digest_a}",
        f"Копия B SHA-256: {digest_b}",
        f"Сравнение копий: {'совпали' if digest_a == digest_b else 'НЕ СОВПАЛИ'}",
        f"Снимок Betaflight CLI: {config_path}; SHA-256={config_hash}",
        "Примечание: это внутренняя Flash STM32; внешняя Flash/ESP32 и Option Bytes не включены.",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    set_private_owner(path)
    print(f"[Квитанция] {path}")


def main():
    """Дважды прочитать только внутреннюю Flash и проверить совпадение копий."""
    TMP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    base = TMP_DIR / f"bf_tbf81_flash_{timestamp}"
    files = (base.with_name(base.name + "_a.bin"), base.with_name(base.name + "_b.bin"))
    receipt = base.with_suffix(".txt")
    if any(path.exists() for path in (*files, receipt)):
        raise RuntimeError("Имя резервной копии занято; существующие файлы не трогаю.")
    flash_address, flash_size, serial_number = verify_target()
    digest_a = read_copy(files[0], "A", flash_address, flash_size, serial_number)
    check_address, check_size, check_serial = verify_target()
    if (check_address, check_size, check_serial) != (flash_address, flash_size, serial_number):
        raise RuntimeError("Идентификатор или карта памяти изменились между чтениями.")
    digest_b = read_copy(files[1], "B", flash_address, flash_size, serial_number)
    if digest_a != digest_b:
        raise RuntimeError(f"Копии не совпали; сохранены обе для проверки: {files[0]} и {files[1]}")
    save_metadata(receipt, digest_a, digest_b)
    print("[ГОТОВО] Две независимые копии STM32 Flash совпали. Записи/стирания не выполнялись.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        sys.exit(1)
