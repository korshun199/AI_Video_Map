#!/usr/bin/env python3
"""Безопасно записывает официальный образ Orange Pi 5 на новую SD-карту."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


# Пути к образу и временному месту монтирования находятся внутри проекта.
PROJECT_DIR = Path(__file__).resolve().parent
IMAGE_DIR = PROJECT_DIR / "tmp" / "opi-card-image"
IMAGE_PATH = IMAGE_DIR / "Orangepi5_1.2.4_debian_bookworm_desktop_xfce_linux6.1.99.img"
CHECKSUM_PATH = IMAGE_DIR / "Orangepi5_1.2.4_debian_bookworm_desktop_xfce_linux6.1.99.img.sha"
MOUNT_DIR = PROJECT_DIR / "tmp" / "opi-card-root"

# Размеры сверены с фактически подключённой новой картой и образом.
TARGET_SIZE_BYTES = 15_634_268_160
IMAGE_SIZE_BYTES = 7_570_718_720


def log(message: str) -> None:
    """Печатает короткое русское сообщение, которое run одновременно пишет в лог."""
    print(message, flush=True)


def command_output(arguments: list[str]) -> str:
    """Запускает безопасную читающую команду и возвращает её текстовый вывод."""
    result = subprocess.run(arguments, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def verify_image() -> str:
    """Проверяет размер и SHA-256 образа по контрольной сумме из того же архива."""
    if not IMAGE_PATH.is_file() or not CHECKSUM_PATH.is_file():
        raise RuntimeError(f"Не найден образ или его .sha-файл в {IMAGE_DIR}")
    actual_size = IMAGE_PATH.stat().st_size
    if actual_size != IMAGE_SIZE_BYTES:
        raise RuntimeError(f"Неожиданный размер образа: {actual_size} байт")
    checksum_text = CHECKSUM_PATH.read_text(encoding="ascii", errors="strict")
    match = re.search(r"\b([0-9a-fA-F]{64})\s+\*?([^\s]+)", checksum_text)
    if not match or match.group(2) != IMAGE_PATH.name:
        raise RuntimeError("Формат или имя файла в .sha не совпадает с образом")
    expected_hash = match.group(1).lower()
    digest = hashlib.sha256()
    with IMAGE_PATH.open("rb") as image_file:
        for block in iter(lambda: image_file.read(8 * 1024 * 1024), b""):
            digest.update(block)
    actual_hash = digest.hexdigest()
    if actual_hash != expected_hash:
        raise RuntimeError("SHA-256 образа не совпала с официальным .sha-файлом")
    return actual_hash


def flatten_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Преобразует дерево lsblk в список устройств с их родителями."""
    flattened: list[dict[str, Any]] = []
    for device in devices:
        flattened.append(device)
        flattened.extend(flatten_devices(device.get("children") or []))
    return flattened


def read_block_devices() -> list[dict[str, Any]]:
    """Считывает актуальное дерево блочных устройств без изменения дисков."""
    data = json.loads(
        command_output(
            [
                "lsblk",
                "--json",
                "--bytes",
                "--output",
                "PATH,TYPE,SIZE,TRAN,RM,RO,FSTYPE,LABEL,MOUNTPOINTS,MODEL,SERIAL",
            ]
        )
    )
    return data.get("blockdevices", [])


def root_disk_paths() -> set[str]:
    """Определяет диск системы ноутбука, чтобы исключить его из цели записи."""
    root_source = command_output(["findmnt", "-n", "-o", "SOURCE", "/"])
    if not root_source.startswith("/dev/"):
        raise RuntimeError(f"Не удалось безопасно определить системный диск: {root_source}")
    ancestors = command_output(
        [
            "lsblk",
            "--inverse",
            "--raw",
            "--noheadings",
            "--paths",
            "--output",
            "PATH",
            root_source,
        ]
    )
    paths = {line.strip() for line in ancestors.splitlines() if line.strip()}
    if not paths:
        raise RuntimeError("Не получилось определить цепочку системного диска")
    return paths


def device_mountpoints(device: dict[str, Any]) -> list[str]:
    """Собирает точки монтирования диска и всех его разделов."""
    points: list[str] = []
    value = device.get("mountpoints")
    if isinstance(value, list):
        points.extend(str(item) for item in value if item)
    elif value:
        points.append(str(value))
    for child in device.get("children") or []:
        points.extend(device_mountpoints(child))
    return points


def locate_target() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Находит единственную новую USB-карту ожидаемой ёмкости и проверяет её состояние."""
    roots = read_block_devices()
    disks = [item for item in roots if item.get("type") == "disk"]
    matches = [
        item
        for item in disks
        if int(item.get("size") or 0) == TARGET_SIZE_BYTES
        and item.get("tran") == "usb"
        and str(item.get("rm")) in {"1", "True", "true"}
    ]
    if len(matches) != 1:
        found = ", ".join(str(item.get("path")) for item in matches) or "нет"
        raise RuntimeError(
            f"Ожидалась ровно одна USB-карта размером {TARGET_SIZE_BYTES} байт; найдено: {found}"
        )
    target = matches[0]
    target_path = str(target.get("path") or "")
    if not target_path.startswith("/dev/"):
        raise RuntimeError("У карты отсутствует корректный путь /dev/...")
    if str(target.get("ro")) in {"1", "True", "true"}:
        raise RuntimeError("Карта доступна только для чтения")
    if target_path in root_disk_paths():
        raise RuntimeError("Отказ: выбран диск, на котором работает ноутбук")
    mountpoints = device_mountpoints(target)
    if mountpoints:
        raise RuntimeError("Сначала безопасно отключи разделы карты; смонтировано: " + ", ".join(mountpoints))
    return target, disks


def print_target(target: dict[str, Any]) -> None:
    """Показывает проверенные сведения о карте перед подтверждением записи."""
    log("[Карта] Цель записи проверена заново:")
    log(f"  Устройство: {target.get('path')} | модель: {target.get('model') or 'не указана'}")
    if target.get("serial"):
        log(f"  Идентификатор USB: {target['serial']}")
    log(f"  Размер: {int(target.get('size') or 0)} байт | транспорт: USB | разделы не смонтированы")
    log(f"[Образ] {IMAGE_PATH.name} | {IMAGE_SIZE_BYTES} байт")
    log("[ВНИМАНИЕ] Будут заменены таблица разделов и всё содержимое этой SD-карты.")


def require_commands() -> None:
    """Проверяет наличие всех нужных штатных программ до начала записи."""
    required = ("sudo", "dd", "cmp", "lsblk", "findmnt", "partprobe", "parted", "e2fsck", "resize2fs", "mount", "umount", "rsync", "blkid", "install", "sync", "udevadm")
    missing = [name for name in required if shutil.which(name) is None]
    if missing:
        raise RuntimeError("На ноутбуке не найдены программы: " + ", ".join(missing))


def sudo_run(arguments: list[str], *, allowed_codes: set[int] | None = None) -> int:
    """Выполняет одну системную команду через sudo; пароль вводится только в терминале."""
    result = subprocess.run(["sudo", *arguments], check=False)
    accepted = allowed_codes or {0}
    if result.returncode not in accepted:
        raise RuntimeError(f"Команда sudo завершилась с кодом {result.returncode}: {' '.join(arguments)}")
    return result.returncode


def partition_path(disk_path: str, number: int) -> str:
    """Формирует имя раздела для дисков с буквенным и цифровым окончанием."""
    suffix = f"p{number}" if Path(disk_path).name[-1:].isdigit() else str(number)
    return disk_path + suffix


def copy_project_to_card(mountpoint: Path) -> None:
    """Копирует исходники проекта на rootfs, исключая временные и секретные данные."""
    destination = mountpoint / "home" / "work" / "AI_Video_Map1"
    sudo_run(["install", "-d", "-o", "1000", "-g", "1000", str(destination)])
    exclusions = [
        ".git/",
        "**/.git/",
        "tmp/",
        "**/tmp/",
        "logs/",
        "**/logs/",
        ".codex-attachments/",
        ".agents/",
        "WORK_STARLINK/",
        "saves/",
        "**/__pycache__/",
        "**/.venv/",
        "**/venv/",
        ".env",
        ".env.*",
        "**/.env",
        "**/.env.*",
        "**/*.key",
        "**/*.pem",
        "**/*.enc",
        "**/id_rsa*",
        "**/id_ed25519*",
        "**/*secret*",
        "**/*credential*",
        "**/*.mp4",
        "**/*.mkv",
        "**/*.avi",
    ]
    arguments = ["rsync", "-a", "--chown=1000:1000"]
    for pattern in exclusions:
        arguments.extend(["--exclude", pattern])
    arguments.extend([f"{PROJECT_DIR}/", f"{destination}/"])
    sudo_run(arguments)
    log(f"[Проект] Исходники скопированы в {destination}; .git, временные файлы и секретные файлы исключены.")


def restore_card(target: dict[str, Any]) -> None:
    """Записывает и проверяет образ, расширяет rootfs и добавляет исходники проекта."""
    target_path = str(target["path"])
    root_partition = partition_path(target_path, 1)
    log("[Запись] Записываю официальный Debian-образ. Не вынимай карту и не закрывай терминал.")
    sudo_run(["dd", f"if={IMAGE_PATH}", f"of={target_path}", "bs=4M", "conv=fsync", "status=progress"])
    sudo_run(["blockdev", "--flushbufs", target_path])
    log("[Проверка] Сравниваю записанные байты карты с образом...")
    sudo_run(["cmp", f"--bytes={IMAGE_SIZE_BYTES}", str(IMAGE_PATH), target_path])
    log("[Проверка] Записанная часть карты побайтно совпала с образом.")

    log("[Раздел] Обновляю таблицу разделов и расширяю Linux-раздел на всю карту.")
    sudo_run(["partprobe", target_path])
    subprocess.run(["udevadm", "settle"], check=True)
    fs_type = command_output(["sudo", "blkid", "-p", "-s", "TYPE", "-o", "value", root_partition])
    if fs_type != "ext4":
        raise RuntimeError(f"Ожидался ext4 в {root_partition}, обнаружено: {fs_type or 'не определено'}")
    sudo_run(["parted", "--script", target_path, "resizepart", "1", "100%"])
    sudo_run(["partprobe", target_path])
    subprocess.run(["udevadm", "settle"], check=True)
    sudo_run(["e2fsck", "-f", "-p", root_partition], allowed_codes={0, 1})
    sudo_run(["resize2fs", root_partition])

    if os.path.ismount(MOUNT_DIR):
        raise RuntimeError(f"Временное место уже смонтировано: {MOUNT_DIR}")
    MOUNT_DIR.mkdir(parents=True, exist_ok=True)
    mounted = False
    try:
        sudo_run(["mount", "-o", "rw,nosuid,nodev", root_partition, str(MOUNT_DIR)])
        mounted = True
        if not (MOUNT_DIR / "etc").is_dir():
            raise RuntimeError("После монтирования не найден каталог /etc; rootfs не похож на Debian")
        copy_project_to_card(MOUNT_DIR)
        sudo_run(["sync"])
    finally:
        if mounted:
            sudo_run(["umount", str(MOUNT_DIR)])
        try:
            MOUNT_DIR.rmdir()
        except OSError:
            pass
    log("[ГОТОВО] Образ записан и сверён, rootfs расширен, проект добавлен на карту.")
    log("[Следующий шаг] Безопасно извлеки SD и установи её в Orange Pi 5 для первого запуска.")


def main() -> int:
    """Проверяет исходники и карту; без точного подтверждения запись не начинается."""
    try:
        read_only = "--check" in sys.argv[1:]
        require_commands()
        image_hash = verify_image()
        log(f"[Образ] SHA-256 подтверждена: {image_hash}")
        target, _ = locate_target()
        print_target(target)
        if read_only:
            log("[ПРОВЕРКА] Режим --check: карту не изменяла.")
            return 0
        answer = input(f"Для полной перезаписи введи точно: WRITE {target['path']}\n> ").strip()
        if answer != f"WRITE {target['path']}":
            log("[Отмена] Подтверждение не совпало; карта не изменялась.")
            return 2
        log("[Sudo] Запрашиваю пароль ноутбука через терминал; пароль не записывается в лог.")
        sudo_run(["-v"])
        refreshed_target, _ = locate_target()
        identity_fields = ("path", "size", "model", "serial")
        if any(target.get(field) != refreshed_target.get(field) for field in identity_fields):
            raise RuntimeError("Карта изменилась во время подтверждения; запись отменена")
        log("[Карта] Перед записью повторно проверены путь, ёмкость, модель и USB-идентификатор.")
        restore_card(refreshed_target)
        return 0
    except KeyboardInterrupt:
        log("[ОСТАНОВЛЕНО] Получен Ctrl+C. Проверь карту до следующего включения.")
        return 130
    except (OSError, RuntimeError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        log(f"[ОШИБКА] {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
