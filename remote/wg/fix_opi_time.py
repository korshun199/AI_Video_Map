#!/usr/bin/env python3
"""Настраивает синхронизацию времени chrony по IP (без RTC и DNS) и WireGuard на OPi5.

Запускается на Orange Pi 5 от root через `./run opi-fix-time`:
- создаёт только отдельные drop-in файлы в `/etc/chrony/` и `/etc/ppp/ip-up.d/`,
  не перезаписывая системные конфиги владельца (плюс поддерживает `rollback`);
- выставляет текущее UTC-время, переданное с ноутбука, запускает `chrony makestep`,
  сохраняет `fake-hwclock` и перезапускает `wg-quick@wg-drone`.
"""

from __future__ import annotations

import glob
import os
from pathlib import Path
import subprocess
import sys

SOURCES_FILE = Path("/etc/chrony/sources.d/aivm-ip.sources")
MAKESTEP_FILE = Path("/etc/chrony/conf.d/aivm-makestep.conf")
IP_UP_FILE = Path("/etc/ppp/ip-up.d/aivm-chrony-wg")

SOURCES_CONTENT = (
    "# Прямые IP NTP-серверов (работают без DNS на ppp0 и LTE).\n"
    "server 162.159.200.1 iburst\n"
    "server 162.159.200.123 iburst\n"
    "server 216.239.35.0 iburst\n"
)
MAKESTEP_CONTENT = (
    "# Разрешить скачок часов при любом сбое после старта без батарейки RTC.\n"
    "makestep 1 -1\n"
)
IP_UP_CONTENT = """#!/bin/sh
# При поднятии ppp0 обновляет время chrony по IP и переподнимает wg-drone при сбое часов.
[ "${1:-}" = "ppp0" ] || exit 0
if command -v chronyc >/dev/null 2>&1; then
    (
        sleep 2
        chronyc burst 4/4 >/dev/null 2>&1 || true
        sleep 3
        chronyc makestep >/dev/null 2>&1 || true
        command -v fake-hwclock >/dev/null 2>&1 && fake-hwclock save >/dev/null 2>&1 || true
        systemctl try-restart wg-quick@wg-drone >/dev/null 2>&1 || true
    ) >/dev/null 2>&1 &
fi
exit 0
"""


def _run(args: list[str], timeout: int = 20, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Запускает системную команду с контролем таймаута."""
    return subprocess.run(args, check=check, timeout=timeout, text=True, capture_output=True)


def _check_board() -> None:
    """Проверяет, что скрипт выполняется на Orange Pi 5 и плата не перегрета."""
    model = Path("/proc/device-tree/model").read_bytes().rstrip(b"\0")
    if model != b"Orange Pi 5":
        raise RuntimeError(f"Ожидалась Orange Pi 5, получено: {model!r}")
    temps: list[float] = []
    for item in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            temps.append(int(Path(item).read_text(encoding="utf-8").strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    if not temps or max(temps) >= 65.0:
        raise RuntimeError("Не удалось прочитать температуру OPi5 или >= 65 °C")
    print(f"[OPi5] Температура: {max(temps):.1f} °C", flush=True)


def _write_file(path: Path, content: str, mode: int) -> None:
    """Создаёт или обновляет drop-in файл с нужными правами."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def install(utc_iso: str) -> int:
    """Настраивает chrony/ip-up, выставляет время, синхронизирует и перезапускает WireGuard."""
    _check_board()
    _write_file(SOURCES_FILE, SOURCES_CONTENT, 0o644)
    _write_file(MAKESTEP_FILE, MAKESTEP_CONTENT, 0o644)
    _write_file(IP_UP_FILE, IP_UP_CONTENT, 0o755)
    print(f"[Chrony] Установлены drop-in конфиги: {SOURCES_FILE}, {MAKESTEP_FILE}, {IP_UP_FILE}", flush=True)

    # Сначала ставим актуальное UTC-время с ноутбука, чтобы сразу уйти из прошлого.
    if utc_iso.strip():
        _run(["date", "-u", "-s", utc_iso.strip()], timeout=10)
    print("[Время] До синхронизации NTP:", _run(["date", "-u"], timeout=5).stdout.strip(), flush=True)

    _run(["systemctl", "restart", "chrony"], timeout=20)
    _run(["chronyc", "burst", "4/4"], timeout=10, check=False)
    _run(["chronyc", "waitsync", "10", "0.5"], timeout=15, check=False)
    _run(["chronyc", "makestep"], timeout=10, check=False)
    _run(["fake-hwclock", "save"], timeout=10, check=False)
    print("[Время] После NTP:", _run(["date", "-u"], timeout=5).stdout.strip(), flush=True)

    _run(["systemctl", "restart", "wg-quick@wg-drone"], timeout=20)
    ping_res = _run(["ping", "-c", "2", "-W", "3", "10.77.0.1"], timeout=12, check=False)
    print(ping_res.stdout.strip(), flush=True)
    if ping_res.returncode != 0:
        raise RuntimeError("WireGuard 10.77.0.1 пока не ответил после синхронизации времени")
    print("[ГОТОВО] Часы и WireGuard (10.77.0.2 <-> 10.77.0.1) работают!", flush=True)
    return 0


def rollback() -> int:
    """Удаляет только drop-in файлы проекта и перезапускает chrony."""
    _check_board()
    for path in (SOURCES_FILE, MAKESTEP_FILE, IP_UP_FILE):
        if path.exists():
            path.unlink()
    _run(["systemctl", "restart", "chrony"], timeout=20, check=False)
    print("[ОТКАТ] Drop-in файлы синхронизации времени удалены.", flush=True)
    return 0


def main(argv: list[str]) -> int:
    """Точка входа (требует root)."""
    if os.geteuid() != 0:
        raise RuntimeError("Запустите через sudo (из ./run opi-fix-time)")
    if len(argv) >= 1 and argv[0] == "install":
        utc_iso = argv[1] if len(argv) >= 2 else ""
        return install(utc_iso)
    if argv == ["rollback"]:
        return rollback()
    raise RuntimeError("Использование: fix_opi_time.py <install [UTC_ISO]|rollback>")


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
