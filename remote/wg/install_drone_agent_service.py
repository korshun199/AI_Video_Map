#!/usr/bin/env python3
"""Устанавливает, проверяет или удаляет systemd-службу `aivm-drone-agent.service` на OPi5.

Запускается на Orange Pi 5 через `./run opi-agent-service [install|status|rollback]`:
- проверяет, что плата действительно Orange Pi 5 и температура < 65 °C;
- перед включением автозапуска прогоняет `--selftest` бортового агента в `tmp/venv`;
- не затрагивает существующие сетевые службы (`opi-esp32-ppp`, `wg-quick@wg-drone`, `ssh`).
"""

from __future__ import annotations

import glob
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys

SERVICE_NAME = "aivm-drone-agent.service"
DEFAULT_UNIT_PATH = Path(f"/etc/systemd/system/{SERVICE_NAME}")
DEFAULT_PROJECT_DIR = Path("/home/work/AI_Video_Map1")


def _run(args: list[str], timeout: int = 20, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Запускает системную команду с контролем таймаута."""
    return subprocess.run(args, check=check, timeout=timeout, text=True, capture_output=True)


def _check_board() -> None:
    """Проверяет модель платы (Orange Pi 5) и безопасную температуру CPU."""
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


def _detect_service_user(project_dir: Path) -> str:
    """Определяет владельца каталога проекта на OPi5 (по умолчанию orangepi)."""
    candidate = project_dir / "remote" / "drone_agent.py"
    target = candidate if candidate.exists() else project_dir
    try:
        uid = target.stat().st_uid
        return pwd.getpwuid(uid).pw_name
    except (OSError, KeyError):
        return os.environ.get("SUDO_USER") or "orangepi"


def build_unit_text(
    project_dir: Path = DEFAULT_PROJECT_DIR,
    service_user: str = "orangepi",
    fc_port: str = "/dev/ttyS4",
    baud: int = 57600,
    listen_port: int = 14600,
    video_port: int = 14610,
    video_device: str = "/dev/video0",
) -> str:
    """Формирует содержимое systemd unit-файла для автозапуска `drone_agent.py`."""
    py_bin = project_dir / "tmp" / "venv" / "bin" / "python3"
    agent_py = project_dir / "remote" / "drone_agent.py"
    return (
        "[Unit]\n"
        "Description=AI_Video_Map1 Бортовой агент управления (UDP 14600 <-> TBF81)\n"
        "After=network-online.target wg-quick@wg-drone.service opi-esp32-ppp.service\n"
        "Wants=network-online.target wg-quick@wg-drone.service\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={service_user}\n"
        "SupplementaryGroups=dialout video\n"
        f"WorkingDirectory={project_dir}\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        f"ExecStart={py_bin} -B -u {agent_py} "
        f"--fc {fc_port} --baud {int(baud)} "
        f"--listen-host 0.0.0.0 --listen-port {int(listen_port)} "
        "--watchdog 0.8 --on-watchdog release --tlm-hz 10 --override-hz 20 "
        f"--video-device {video_device} --video-port {int(video_port)}\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "KillSignal=SIGINT\n"
        "TimeoutStopSec=5\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def write_unit_file(
    unit_path: Path = DEFAULT_UNIT_PATH,
    project_dir: Path = DEFAULT_PROJECT_DIR,
    backup_path: Path | None = None,
    service_user: str | None = None,
) -> Path:
    """Сохраняет бэкап прежнего unit (если был) и записывает новый unit-файл."""
    if unit_path.exists() and backup_path is not None:
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(unit_path, backup_path)
        os.chmod(backup_path, 0o600)
    user = service_user or _detect_service_user(project_dir)
    unit_text = build_unit_text(project_dir=project_dir, service_user=user)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(unit_text, encoding="utf-8")
    os.chmod(unit_path, 0o644)
    return unit_path


def install(project_dir: Path = DEFAULT_PROJECT_DIR, unit_path: Path = DEFAULT_UNIT_PATH) -> int:
    """Проверяет окружение, устанавливает unit и запускает службу."""
    _check_board()
    py_bin = project_dir / "tmp" / "venv" / "bin" / "python3"
    agent_py = project_dir / "remote" / "drone_agent.py"
    if not py_bin.is_file():
        raise RuntimeError(f"Не найден Python venv на OPi5: {py_bin}")
    if not agent_py.is_file():
        raise RuntimeError(f"Не найден файл агента на OPi5: {agent_py}")

    selftest = _run([str(py_bin), "-B", str(agent_py), "--selftest"], timeout=15)
    if "SELFTEST_OK" not in selftest.stdout:
        raise RuntimeError(f"Самопроверка drone_agent.py не прошла: {selftest.stdout!r}")
    print("[Проверка] drone_agent.py --selftest -> SELFTEST_OK", flush=True)

    backup_path = project_dir / "tmp" / f"{SERVICE_NAME}.bak"
    write_unit_file(unit_path=unit_path, project_dir=project_dir, backup_path=backup_path)
    print(f"[Systemd] Установлен unit: {unit_path}", flush=True)

    _run(["systemctl", "daemon-reload"], timeout=20)
    _run(["systemctl", "enable", SERVICE_NAME], timeout=20)
    _run(["systemctl", "restart", SERVICE_NAME], timeout=25)
    active = _run(["systemctl", "is-active", SERVICE_NAME], timeout=10, check=False)
    print(f"[Systemd] Статус {SERVICE_NAME}: {active.stdout.strip()}", flush=True)
    if active.stdout.strip() != "active":
        logs = _run(["journalctl", "-u", SERVICE_NAME, "-n", "20", "--no-pager"], timeout=10, check=False)
        print(logs.stdout, flush=True)
        raise RuntimeError(f"Служба {SERVICE_NAME} не перешла в состояние active")

    logs = _run(["journalctl", "-u", SERVICE_NAME, "-n", "8", "--no-pager"], timeout=10, check=False)
    if logs.stdout.strip():
        print(logs.stdout.strip(), flush=True)
    print(f"[ГОТОВО] Автозапуск {SERVICE_NAME} активен.", flush=True)
    return 0


def status(unit_path: Path = DEFAULT_UNIT_PATH) -> int:
    """Выводит read-only состояние службы на OPi5."""
    _check_board()
    if not unit_path.exists():
        print(f"[Systemd] Файл службы не установлен: {unit_path}", flush=True)
        return 0
    en = _run(["systemctl", "is-enabled", SERVICE_NAME], timeout=10, check=False)
    ac = _run(["systemctl", "is-active", SERVICE_NAME], timeout=10, check=False)
    print(f"[Systemd] enabled={en.stdout.strip()} active={ac.stdout.strip()}", flush=True)
    st = _run(["systemctl", "status", "--no-pager", "-n", "12", SERVICE_NAME], timeout=10, check=False)
    print(st.stdout.strip(), flush=True)
    return 0


def rollback(unit_path: Path = DEFAULT_UNIT_PATH) -> int:
    """Останавливает, отключает и удаляет службу `aivm-drone-agent.service`."""
    _check_board()
    _run(["systemctl", "stop", SERVICE_NAME], timeout=20, check=False)
    _run(["systemctl", "disable", SERVICE_NAME], timeout=20, check=False)
    if unit_path.exists():
        unit_path.unlink()
    _run(["systemctl", "daemon-reload"], timeout=20, check=False)
    print(f"[ОТКАТ] Служба {SERVICE_NAME} остановлена и удалена.", flush=True)
    return 0


def main(argv: list[str]) -> int:
    """Точка входа управления systemd-службой агента на OPi5."""
    action = argv[0] if argv else "status"
    if action == "status":
        return status()
    if os.geteuid() != 0:
        raise RuntimeError("Для install/rollback запустите через sudo (из ./run opi-agent-service)")
    if action == "install":
        return install()
    if action == "rollback":
        return rollback()
    raise RuntimeError("Использование: install_drone_agent_service.py <install|status|rollback>")


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
