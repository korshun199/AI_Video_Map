#!/usr/bin/env python3
"""Восстанавливает на свежей Orange Pi локальный SSH-доступ и PPP через ESP32."""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

from onboard import opi_wifi


# Все файлы проекта, резервные копии и временные данные остаются в рабочем каталоге.
PROJECT_DIR = Path(__file__).resolve().parent
PROJECT_TMP = PROJECT_DIR / "tmp"
PUBLIC_KEYS = PROJECT_TMP / "opi-authorized-keys.pub"


def log(message: str) -> None:
    """Печатает этап настройки без вывода секретов."""
    print(message, flush=True)


def run_checked(arguments: list[str], timeout: int = 600) -> None:
    """Выполняет системную команду и прекращает настройку при первой ошибке."""
    subprocess.run(arguments, check=True, timeout=timeout)


def ensure_root() -> None:
    """Проверяет запуск через sudo из проекта и наличие пользователя рабочего стола."""
    if os.geteuid() != 0:
        raise RuntimeError("запусти действие через ./run opi-local-bootstrap")
    username = os.environ.get("SUDO_USER", "")
    if not username or username == "root":
        raise RuntimeError("не определён пользователь рабочего стола через SUDO_USER")
    try:
        pwd.getpwnam(username)
    except KeyError as error:
        raise RuntimeError("пользователь рабочего стола не найден: " + username) from error


def read_public_keys() -> list[str]:
    """Читает только публичный SSH-ключ ноутбука и проверяет его формат."""
    if not PUBLIC_KEYS.is_file():
        raise RuntimeError("не найден временный файл публичного SSH-ключа: " + str(PUBLIC_KEYS))
    valid_types = ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-nistp256 ")
    keys = [line.strip() for line in PUBLIC_KEYS.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not keys or any(not line.startswith(valid_types) for line in keys):
        raise RuntimeError("публичный SSH-ключ имеет неожиданный формат")
    return list(dict.fromkeys(keys))


def install_public_key() -> None:
    """Добавляет ноутбук в authorized_keys выбранного пользователя с безопасными правами."""
    username = os.environ["SUDO_USER"]
    account = pwd.getpwnam(username)
    home = Path(account.pw_dir)
    ssh_dir = home / ".ssh"
    authorized = ssh_dir / "authorized_keys"
    backup = PROJECT_TMP / ("authorized_keys." + username + ".pre_opi_bootstrap")
    if ssh_dir.is_symlink() or authorized.is_symlink():
        raise RuntimeError("обнаружена ссылка вместо SSH-каталога или authorized_keys; не меняю")
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(ssh_dir, account.pw_uid, account.pw_gid)
    os.chmod(ssh_dir, 0o700)

    previous = authorized.read_text(encoding="utf-8") if authorized.exists() else ""
    if authorized.exists() and not backup.exists():
        backup.write_text(previous, encoding="utf-8")
        os.chmod(backup, 0o600)
        log("[SSH] Исходный authorized_keys сохранён: " + str(backup))
    elif backup.exists():
        log("[SSH] Существующая резервная копия authorized_keys сохранена без изменений.")

    existing = set(previous.splitlines())
    missing = [key for key in read_public_keys() if key not in existing]
    if missing:
        with authorized.open("a", encoding="utf-8") as key_file:
            if previous and not previous.endswith("\n"):
                key_file.write("\n")
            key_file.write("\n".join(missing) + "\n")
    os.chown(authorized, account.pw_uid, account.pw_gid)
    os.chmod(authorized, 0o600)
    log(f"[SSH] Ключ ноутбука установлен для пользователя {username}; содержимое ключа в журнал не выводилось.")


def prepare_boot_overlay() -> bool:
    """Сохраняет загрузочную настройку и включает уже проверенный UART0 overlay."""
    boot_config = opi_wifi.BOOT_CONFIG
    backup = opi_wifi.BOOT_BACKUP
    if not boot_config.is_file() or not opi_wifi.UART_OVERLAY.is_file():
        raise RuntimeError("не найдены orangepiEnv.txt или overlay rk3588-uart0-m2.dtbo")

    PROJECT_TMP.mkdir(parents=True, exist_ok=True)
    original = boot_config.read_text(encoding="utf-8")
    if not backup.exists():
        backup.write_bytes(boot_config.read_bytes())
        os.chmod(backup, 0o600)
        log("[Резерв] Текущий boot-конфиг сохранён: " + str(backup))
    elif opi_wifi.overlay_config_text(backup.read_text(encoding="utf-8")) != original:
        raise RuntimeError("резервная копия orangepiEnv.txt не соответствует; boot-конфиг не меняю")

    updated = opi_wifi.overlay_config_text(original)
    if updated == original:
        log("[UART] Overlay uart0-m2 уже включён.")
        return False
    temporary = boot_config.with_name(boot_config.name + ".opi-new")
    if temporary.exists():
        raise RuntimeError("найден незавершённый временный boot-файл: " + str(temporary))
    temporary.write_text(updated, encoding="utf-8")
    os.chmod(temporary, boot_config.stat().st_mode & 0o777)
    os.replace(temporary, boot_config)
    log("[UART] Включён uart0-m2; остальные overlays сохранены.")
    return True


def install_ppp_service() -> None:
    """Устанавливает точные PPP-файлы проекта и оставляет Wi-Fi пароль в NVS ESP32."""
    opi_wifi.install_ppp()
    opi_wifi.update_owned_ppp_peer()
    opi_wifi.write_owned_config(opi_wifi.PPP_PEER, opi_wifi.PPP_PEER_TEXT, 0o600)
    opi_wifi.write_owned_config(opi_wifi.PPP_SERVICE, opi_wifi.PPP_SERVICE_TEXT, 0o644)
    opi_wifi.check_owned_config(opi_wifi.PPP_ROUTE_HOOK, opi_wifi.PPP_ROUTE_HOOK_TEXT)
    if not opi_wifi.PPP_ROUTE_HOOK.exists():
        opi_wifi.PPP_ROUTE_HOOK.parent.mkdir(parents=True, exist_ok=True)
        opi_wifi.PPP_ROUTE_HOOK.write_text(opi_wifi.PPP_ROUTE_HOOK_TEXT, encoding="utf-8")
        os.chmod(opi_wifi.PPP_ROUTE_HOOK, 0o755)
    run_checked(["systemctl", "daemon-reload"], timeout=30)
    run_checked(["systemctl", "enable", "opi-esp32-ppp.service"], timeout=30)
    log("[PPP] Служба включена для старта после перезапуска; Wi-Fi данные не читаются и не меняются.")


def schedule_reboot() -> None:
    """Планирует перезапуск после возврата run, чтобы успешный итог попал в журнал."""
    if shutil.which("systemd-run"):
        run_checked(
            [
                "systemd-run",
                "--quiet",
                "--collect",
                "--on-active=12s",
                "--unit=opi-local-bootstrap-reboot",
                "/usr/bin/systemctl",
                "reboot",
            ],
            timeout=20,
        )
        log("[Перезапуск] Запланирован через 12 секунд, чтобы ./run успел записать итог.")
    else:
        raise RuntimeError("systemd-run не найден; изменения сохранены, перезапуск не планировался")


def main() -> int:
    """Проверяет Orange Pi, настраивает SSH/PPP с резервными копиями и применяет UART overlay."""
    ensure_root()
    opi_wifi.check_board_and_temperature()
    install_public_key()
    if not shutil.which("sshd"):
        log("[SSH] Устанавливаю openssh-server по Ethernet.")
        run_checked(["apt-get", "update"])
        run_checked(["apt-get", "install", "-y", "--no-install-recommends", "openssh-server"])
    run_checked(["systemctl", "enable", "--now", "ssh.service"], timeout=30)

    uart_changed = prepare_boot_overlay()
    install_ppp_service()
    run_checked(["sync"], timeout=30)
    log("[Аккаунт] Для удалённого входа подготовлен пользователь: " + os.environ["SUDO_USER"])
    if uart_changed:
        schedule_reboot()
    else:
        log("[Перезапуск] UART overlay уже был активен; автозапуск PPP применится при следующей загрузке.")
    log("[ГОТОВО] SSH и автозапуск PPP через ESP32 подготовлены.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("[ОСТАНОВЛЕНО] Действие прервано.")
        raise SystemExit(130)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        log("[ОШИБКА] " + str(error))
        raise SystemExit(1)
