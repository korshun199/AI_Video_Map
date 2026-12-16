#!/usr/bin/env python3
"""Проверить и отдельно записать OSD-сборку TBF81 без массового стирания."""

import argparse
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zlib


ROOT = Path(__file__).resolve().parents[1]  # Корень проекта.
TMP = ROOT / "tmp"  # Локальное место сборок и закрытых снимков.
USB_PATH = "3-1"  # Текущий проверенный физический USB-путь контроллера.
USB_ID = "0483:df11"  # Идентификатор системного ROM DFU STM32F405.
FLASH_BASE = 0x08000000  # Начало внутренней Flash контроллера.
FLASH_SIZE = 1024 * 1024  # Подтверждённая DFU-геометрия: 1 МиБ.
APP_OFFSET = 0xC000  # Приложение начинается после 48 КиБ загрузочной области.
APP_BASE = FLASH_BASE + APP_OFFSET  # Абсолютный адрес начала ArduCopter.
APP_LIMIT = FLASH_SIZE - APP_OFFSET  # Максимальный размер приложения.
CURRENT_BOARD = "AIVM-TBF81-QMC"  # Установленная рабочая сборка.
CURRENT_SHA256 = "c05947a419612fee163b2c9d4fcaa56c181bf3077e4ce6a907f86935a407d8b2"  # Её проверенный BIN.
OSD_BOARD = "AIVM-TBF81-QMC-OSD"  # Отдельная экспериментальная цель.
OSD_SHA256 = "04d5f5d517f1493cf1d4d1449c82e6292a05a2ae3f1668a481671ca35cb2bdd8"  # Проверенный OSD BIN.
OSD_COMMIT = "dbe792162d06cab66c3475fd5556bf7a120f119e"  # Закреплённая база ArduPilot 4.7.1.
OSD_BOARD_ID = 1082  # Совпадает с действующим загрузчиком TBF81.
OSD_VERSION = "ArduCopter-4.7.1"  # Версия новой сборки.


def sha256(data):
    """Вычисляет SHA-256 для проверки артефактов и полного readback."""
    return hashlib.sha256(data).hexdigest()


def read_key_values(path):
    """Читает простой ключ-значение манифест сборки."""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


def load_build_root(requested):
    """Выбирает единственную OSD-сборку внутри tmp или проверенный путь из аргумента."""
    if requested:
        candidate = Path(requested).resolve()
        if not candidate.is_relative_to(TMP.resolve()):
            raise RuntimeError("Каталог сборки должен находиться внутри каталога проекта tmp/.")
        roots = [candidate]
    else:
        roots = [item.parent for item in TMP.glob("tbf81-osd.*/manifest.txt")]
    valid = []
    for build_root in roots:
        manifest_path = build_root / "manifest.txt"
        if not manifest_path.is_file():
            continue
        values = read_key_values(manifest_path)
        if values.get("board") == OSD_BOARD and values.get("sha256") == OSD_SHA256:
            valid.append((build_root, values))
    if len(valid) != 1:
        raise RuntimeError(
            f"Нужна ровно одна сборка {OSD_BOARD} с ожидаемым хешем; найдено {len(valid)}. "
            "При нескольких сборках укажите --build-root."
        )
    return valid[0]


def load_images(requested_build_root):
    """Проверяет текущий BIN, отдельный OSD BIN, APJ и собранный hwdef."""
    current_path = TMP / "build-tbf81-qmc" / CURRENT_BOARD / "bin" / "arducopter.bin"
    if not current_path.is_file():
        raise RuntimeError(f"Не найден установленный эталонный QMC BIN: {current_path}")
    current = current_path.read_bytes()
    if sha256(current) != CURRENT_SHA256 or len(current) != 753132:
        raise RuntimeError("Эталонный QMC BIN изменился; не могу подтвердить текущую прошивку.")

    build_root, manifest = load_build_root(requested_build_root)
    expected_manifest = {
        "version": OSD_VERSION,
        "commit": OSD_COMMIT,
        "board": OSD_BOARD,
        "bootloader_board_id": str(OSD_BOARD_ID),
        "application_base": "0x0800C000",
        "app_limit": str(APP_LIMIT),
        "osd": "MAX7456 on SPI2",
        "osd_enabled": "1",
    }
    for key, expected in expected_manifest.items():
        if manifest.get(key) != expected:
            raise RuntimeError(f"Манифест {key}={manifest.get(key)!r}, ожидалось {expected!r}.")

    image_path = build_root / "build" / OSD_BOARD / "bin" / "arducopter.bin"
    apj_path = build_root / "build" / OSD_BOARD / "bin" / "arducopter.apj"
    hwdef_path = build_root / "build" / OSD_BOARD / "hwdef.h"
    for path in (image_path, apj_path, hwdef_path):
        if not path.is_file():
            raise RuntimeError(f"Не найден ожидаемый артефакт сборки: {path}")

    image = image_path.read_bytes()
    if len(image) != 774436 or len(image) > APP_LIMIT or sha256(image) != OSD_SHA256:
        raise RuntimeError("OSD BIN не совпадает с проверенным размером и SHA-256.")
    package = json.loads(apj_path.read_text(encoding="utf-8"))
    packaged_image = zlib.decompress(base64.b64decode(package["image"]))
    if package.get("board_id") != OSD_BOARD_ID or package.get("image_size") != len(image):
        raise RuntimeError("Board ID или размер APJ не совпадает с OSD BIN.")
    if packaged_image != image:
        raise RuntimeError("Распакованный образ APJ не совпадает с OSD BIN.")

    hwdef = hwdef_path.read_text(encoding="utf-8")
    required_hwdef = (
        "#define OSD_ENABLED 1",
        "#define HAL_OSD_TYPE_DEFAULT 1",
        "#define HAL_WITH_SPI_OSD 1",
        "PB12 OSD1_CS CS",
        "PB13 SPI2_SCK SPI2 AF5",
        "PC2 SPI2_MISO SPI2 AF5",
        "PC3 SPI2_MOSI SPI2 AF5",
    )
    for setting in required_hwdef:
        if setting not in hwdef:
            raise RuntimeError(f"В скомпилированном hwdef нет ожидаемой настройки: {setting}")

    print(f"[Текущая цель] {CURRENT_BOARD}; BIN {len(current)} байт; SHA-256 {CURRENT_SHA256}")
    print(f"[Новая цель] {OSD_BOARD}; BIN {len(image)} байт; SHA-256 {OSD_SHA256}")
    print(f"[Сборка] {build_root}; APJ board ID {OSD_BOARD_ID}; образ APJ совпадает с BIN")
    print("[OSD] MAX7456, OSD_TYPE по умолчанию 1, SPI2: PB12/PB13/PC2/PC3")
    return build_root, current, image


def run_command(arguments, timeout=180):
    """Запускает системную команду и печатает её ответ вместе с ошибками."""
    try:
        result = subprocess.run(arguments, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        output = error.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        if output:
            print(output.rstrip())
        raise RuntimeError(f"Истёк тайм-аут команды {arguments[0]}.") from error
    if result.stdout:
        print(result.stdout.rstrip())
    if result.returncode:
        raise RuntimeError(f"Команда {arguments[0]} завершилась с кодом {result.returncode}.")
    return result.stdout


def verify_dfu():
    """Определяет TBF81 в системном DFU и возвращает его текущий USB serial и карту Flash."""
    sysfs = Path("/sys/bus/usb/devices") / USB_PATH
    for name, expected in (("idVendor", "0483"), ("idProduct", "df11")):
        path = sysfs / name
        if not path.is_file() or path.read_text(encoding="ascii").strip().lower() != expected:
            raise RuntimeError(
                f"На USB-пути {USB_PATH} сейчас не системный STM32 DFU; запись не начиналась. "
                "Нужно вручную перевести полётник в DFU."
            )
    listing = run_command(["dfu-util", "--list"])
    matches = [line for line in listing.splitlines()
               if f"[{USB_ID}]" in line and f'path="{USB_PATH}"' in line
               and "alt=0" in line and 'name="@Internal Flash' in line]
    if len(matches) != 1:
        raise RuntimeError("На USB-пути не найден ровно один alt0 Internal Flash TBF81.")
    serial_match = re.search(r'serial="([^"]+)"', matches[0])
    geometry = re.search(r'name="@Internal Flash\s*/(0x[0-9A-Fa-f]+)/([^\"]+)"', matches[0])
    if not serial_match or not geometry or int(geometry.group(1), 16) != FLASH_BASE:
        raise RuntimeError("DFU не сообщил серийный номер и базу Flash 0x08000000.")

    geometry_groups = re.findall(r"(\d+)\*(\d+)([KkMm])g", geometry.group(2))
    sectors = []
    for count_text, size_text, unit in geometry_groups:
        multiplier = 1024 if unit.lower() == "k" else 1024 * 1024
        sectors.extend([int(size_text) * multiplier] * int(count_text))
    if sum(sectors) != FLASH_SIZE:
        raise RuntimeError(f"DFU-карта памяти даёт {sum(sectors)} байт вместо 1 МиБ.")
    sector_starts = []
    offset = 0
    for size in sectors:
        sector_starts.append((offset, offset + size))
        offset += size
    if not any(start == APP_OFFSET for start, _ in sector_starts):
        raise RuntimeError("0x0800C000 не является началом сектора; запись отменена.")
    print(f"[Цель] ROM DFU {USB_ID}; USB-путь={USB_PATH}; serial={serial_match.group(1)}")
    print(f"[Flash] 0x{FLASH_BASE:08X}, {FLASH_SIZE} байт; карта секторов подтверждена DFU.")
    return serial_match.group(1), sector_starts


def dfu_args(serial_number):
    """Формирует адресованные команды только для проверенного USB-пути и serial."""
    return ["dfu-util", "--device", USB_ID, "--path", USB_PATH,
            "--serial", serial_number, "--alt", "0"]


def read_flash(path, serial_number):
    """Считывает полную Flash в новый файл и проверяет её точный размер."""
    if path.exists():
        raise RuntimeError(f"Не перезаписываю существующую копию: {path}")
    run_command(dfu_args(serial_number) + [
        "--dfuse-address", f"0x{FLASH_BASE:08X}:{FLASH_SIZE}",
        "--upload", str(path),
    ])
    if not path.is_file() or path.stat().st_size != FLASH_SIZE:
        actual = path.stat().st_size if path.is_file() else 0
        raise RuntimeError(f"Считано {actual} из {FLASH_SIZE} байт Flash.")
    path.chmod(0o600)
    data = path.read_bytes()
    print(f"[Копия] {path.name}; {len(data)} байт; SHA-256 {sha256(data)}")
    return data


def set_private_owner(path):
    """Оставляет снимки закрытыми и возвращает их владельцу запуска sudo."""
    if path.is_file():
        path.chmod(0o600)
    owner_uid = os.environ.get("SUDO_UID")
    owner_gid = os.environ.get("SUDO_GID")
    if owner_uid and owner_gid:
        os.chown(path, int(owner_uid), int(owner_gid))


def mark_manifest_verified(build_root, receipt_path):
    """Помечает локальный манифест после полной проверки Flash и оставляет его владельцу."""
    manifest_path = build_root / "manifest.txt"
    text = manifest_path.read_text(encoding="utf-8")
    updates = {
        "flashed": "readback-verified",
        "booted": "no",
        "flash_receipt": str(receipt_path),
    }
    lines = []
    found = set()
    for line in text.splitlines():
        key = line.split("=", 1)[0] if "=" in line else ""
        if key in updates:
            lines.append(f"{key}={updates[key]}")
            found.add(key)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in updates.items() if key not in found)
    mode = stat.S_IMODE(manifest_path.stat().st_mode)
    owner_uid, owner_gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=build_root,
                                     prefix=".manifest-", delete=False) as temporary:
        temporary_path = Path(temporary.name)
        temporary.write("\n".join(lines) + "\n")
    temporary_path.chmod(mode)
    if owner_uid and owner_gid:
        os.chown(temporary_path, int(owner_uid), int(owner_gid))
    os.replace(temporary_path, manifest_path)


def raise_privileges(argv):
    """Передаёт только согласованную запись sudo, не запуская run от root."""
    if os.geteuid() == 0:
        return
    sudo = shutil.which("sudo")
    if not sudo:
        raise RuntimeError("Для доступа к ROM DFU нужен sudo; команда sudo не найдена.")
    command = [sudo, sys.executable, "-B", str(Path(__file__).resolve()), *argv]
    print("[Права] Передаю операцию DFU sudo; журнал ./run останется доступен пользователю.", flush=True)
    os.execvp(sudo, command)


def execute_flash(build_root, current_image, image):
    """Дважды сохраняет текущую Flash, обновляет OSD-приложение и сверяет весь readback."""
    if shutil.which("dfu-util") is None:
        raise RuntimeError("Не найден dfu-util.")
    serial_number, sectors = verify_dfu()
    run_dir = Path(tempfile.mkdtemp(prefix="tbf81-qmc-osd-flash-", dir=TMP))
    run_dir.chmod(0o700)
    before_a_path = run_dir / "before-a.bin"
    before_b_path = run_dir / "before-b.bin"
    program_path = run_dir / "application-with-preserved-sector-tail.bin"
    after_path = run_dir / "after.bin"
    receipt_path = run_dir / "result.txt"
    try:
        print(f"[Архив] Создан закрытый каталог {run_dir}")
        before_a = read_flash(before_a_path, serial_number)
        before_b = read_flash(before_b_path, serial_number)
        if before_a != before_b:
            raise RuntimeError("Два полных чтения Flash различаются; запись не выполнялась.")
        print("[Резерв] Два полных чтения 1 МиБ совпали побайтно.")

        installed_app = before_a[APP_OFFSET:APP_OFFSET + len(current_image)]
        if installed_app != current_image:
            raise RuntimeError(
                "Приложение в контроллере не совпадает с установленным AIVM-TBF81-QMC. "
                "Это не та цель или прошивка изменилась; запись отменена."
            )
        app_end = APP_OFFSET + len(image)
        touched_sector_end = next(end for start, end in sectors
                                  if start <= app_end - 1 < end)
        preserved_tail = before_a[app_end:touched_sector_end]
        payload = image + preserved_tail
        if APP_OFFSET + len(payload) != touched_sector_end:
            raise RuntimeError("Не удалось собрать запись до границы последнего сектора.")
        if sha256(payload[:len(image)]) != OSD_SHA256:
            raise RuntimeError("Собранный участок записи не начинается с проверенного OSD BIN.")
        if program_path.exists():
            raise RuntimeError("Файл записи уже существует; ничего не перезаписываю.")
        program_path.write_bytes(payload)
        set_private_owner(program_path)
        non_erased_tail = sum(byte != 0xFF for byte in preserved_tail)
        print(f"[Сохранение] Загрузчик и параметры до 0x{APP_BASE:08X} не входят в область записи.")
        print(f"[Сохранение] Хвост последнего сектора сохранён ({non_erased_tail} байт не-FF).")
        print(f"[Область] 0x{APP_BASE:08X}..0x{FLASH_BASE + touched_sector_end - 1:08X}; без mass-erase.")

        serial_check, sectors_check = verify_dfu()
        if serial_check != serial_number or sectors_check != sectors:
            raise RuntimeError("Цель DFU изменилась перед записью; запись отменена.")
        print("[Запись] Только приложение OSD; загрузчик/параметры и неиспользуемый хвост сохраняются.", flush=True)
        run_command(dfu_args(serial_number) + [
            "--dfuse-address", f"0x{APP_BASE:08X}",
            "--download", str(program_path),
        ], timeout=240)

        serial_after, sectors_after = verify_dfu()
        if serial_after != serial_number or sectors_after != sectors:
            raise RuntimeError("После записи идентификатор DFU изменился; плату оставляю в DFU.")
        after = read_flash(after_path, serial_number)
        expected = bytearray(before_a)
        expected[APP_OFFSET:touched_sector_end] = payload
        if after != bytes(expected):
            raise RuntimeError(
                f"Полный readback отличается от ожидаемого; снимки оставлены в {run_dir}. "
                "Плату не перезапускать."
            )

        receipt = [
            "Цель: TBF81 / STM32F405 / ROM DFU 0483:df11",
            f"USB-путь: {USB_PATH}; текущий DFU serial: {serial_number}",
            f"Время: {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}",
            f"Старая цель: {CURRENT_BOARD}; SHA-256 BIN: {CURRENT_SHA256}",
            f"Новая цель: {OSD_BOARD}; SHA-256 BIN: {OSD_SHA256}; размер: {len(image)}",
            f"Адрес приложения: 0x{APP_BASE:08X}; записанный диапазон до границы сектора: {len(payload)} байт",
            f"Полные снимки до записи: {before_a_path.name}, {before_b_path.name}; побайтно совпали",
            f"Полный readback после записи: {after_path.name}; SHA-256: {sha256(after)}",
            "Полная Flash совпала с ожидаемой; области вне приложения побайтно сохранены.",
            "Запуск и работа OSD на аналоговом видеосигнале пока не проверялись.",
            "Контроллер оставлен в системном DFU; автоматического сброса не было.",
        ]
        receipt_path.write_text("\n".join(receipt) + "\n", encoding="utf-8")
        set_private_owner(receipt_path)
        mark_manifest_verified(build_root, receipt_path)
        set_private_owner(run_dir)
        print(f"[Квитанция] {receipt_path}")
        print("[ГОТОВО] OSD BIN записан, полная Flash побайтно сверена; полётник остаётся в DFU.")
        print("[Проверка видео] После отдельного ручного запуска проверим OSD_TYPE и наложение на мониторе.")
    finally:
        set_private_owner(run_dir)
        for path in run_dir.iterdir():
            set_private_owner(path)


def main():
    """По умолчанию проверяет только файлы; --execute запускает отдельную запись в DFU."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-root", help="каталог конкретной сборки внутри tmp/tbf81-osd.*")
    parser.add_argument("--execute", action="store_true", help="сохранить Flash и записать OSD BIN")
    args = parser.parse_args()
    build_root, current_image, image = load_images(args.build_root)
    if not args.execute:
        print("[Проверка] Проверены только файлы; USB, Flash и настройки полётника не тронуты.")
        print("[Запись] Для согласованной записи нужен TBF81 в системном DFU и --execute.")
        return
    raise_privileges(sys.argv[1:])
    execute_flash(build_root, current_image, image)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        sys.exit(1)
