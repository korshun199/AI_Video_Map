#!/usr/bin/env python3
"""Безопасное обновление PersistentKeepalive в конфигах и живом WireGuard (без обрыва SSH).

Поддерживает три сценария:
1. Локальное обновление `.conf` с сохранением резервной копии (`--local-file`);
2. Живое применение на ноутбуке для `pc_wg0` (`--apply-pc`, через `sudo` в `./run wg-keepalive`);
3. Живое управление `/etc/wireguard/wg-drone.conf` и `wg-drone` на Orange Pi 5
   (`--board install|status|rollback`, через `sudo` в `./run opi-wg-keepalive`).

Ключи и содержимое конфигов в вывод не печатаются.
"""

from __future__ import annotations

import argparse
import glob
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

DEFAULT_KEEPALIVE = 10
MIN_KEEPALIVE = 10
MAX_KEEPALIVE = 60

DEFAULT_OPI_WG_CONF = Path("/etc/wireguard/wg-drone.conf")
DEFAULT_OPI_IFACE = "wg-drone"
DEFAULT_OPI_BACKUP = Path("/home/work/AI_Video_Map1/tmp/wg-drone.conf.pre_keepalive.bak")

_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_KEEPALIVE_RE = re.compile(r"^(\s*PersistentKeepalive\s*=\s*)([^\s#]+)(.*)$")


def validate_keepalive(keepalive: int) -> int:
    """Проверяет допустимость интервала PersistentKeepalive в секундах."""
    value = int(keepalive)
    if not (MIN_KEEPALIVE <= value <= MAX_KEEPALIVE):
        raise ValueError(
            f"PersistentKeepalive={value} вне допустимого диапазона [{MIN_KEEPALIVE}, {MAX_KEEPALIVE}]"
        )
    return value


def _insert_keepalive_into_peer(peer_lines: list[str], keepalive: int) -> list[str]:
    """Вставляет строку PersistentKeepalive перед хвостовыми пустыми строками секции [Peer]."""
    insert_at = len(peer_lines)
    while insert_at > 0 and not peer_lines[insert_at - 1].strip():
        insert_at -= 1
    out = list(peer_lines)
    out.insert(insert_at, f"PersistentKeepalive = {keepalive}")
    return out


def update_wg_conf_keepalive(text: str, keepalive: int) -> tuple[str, list[str]]:
    """Обновляет или добавляет PersistentKeepalive во всех секциях [Peer] WireGuard-конфига."""
    target = validate_keepalive(keepalive)
    lines = text.splitlines()
    had_trailing_nl = text.endswith("\n")

    out_lines: list[str] = []
    previous_values: list[str] = []
    section_name: str | None = None
    peer_buf: list[str] = []
    peer_seen_keepalive = False
    peer_count = 0

    def _flush_peer() -> None:
        nonlocal peer_buf, peer_seen_keepalive
        if section_name == "peer":
            if not peer_seen_keepalive:
                previous_values.append("<absent>")
                out_lines.extend(_insert_keepalive_into_peer(peer_buf, target))
            else:
                out_lines.extend(peer_buf)
        peer_buf = []
        peer_seen_keepalive = False

    for line in lines:
        sec_match = _SECTION_RE.match(line)
        if sec_match:
            _flush_peer()
            section_name = sec_match.group(1).strip().lower()
            if section_name == "peer":
                peer_count += 1
            out_lines.append(line)
            continue

        if section_name == "peer":
            ka_match = _KEEPALIVE_RE.match(line)
            if ka_match:
                prefix, old_val, suffix = ka_match.groups()
                previous_values.append(old_val)
                peer_buf.append(f"{prefix}{target}{suffix}")
                peer_seen_keepalive = True
            else:
                peer_buf.append(line)
        else:
            out_lines.append(line)

    _flush_peer()
    if peer_count == 0:
        raise ValueError("В конфиге WireGuard не найдена ни одна секция [Peer]")

    result = "\n".join(out_lines)
    if had_trailing_nl:
        result += "\n"
    return result, previous_values


def _write_private_file(path: Path, content: str, mode: int = 0o600) -> None:
    """Атомарно перезаписывает файл с приватными правами доступа."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
        os.chmod(path, mode)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def ensure_backup(src_path: Path, backup_path: Path) -> Path:
    """Сохраняет первую нетронутую резервную копию конфига (0600), если её ещё нет."""
    if not src_path.is_file():
        raise FileNotFoundError(f"Файл конфигурации не найден: {src_path}")
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    if backup_path.parent.name in {"backups", "wg_secrets"}:
        os.chmod(backup_path.parent, 0o700)
    if not backup_path.exists():
        shutil.copy2(src_path, backup_path)
        os.chmod(backup_path, 0o600)
    return backup_path


def _run(args: list[str], timeout: int = 15, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Запускает системную команду с контролем таймаута."""
    return subprocess.run(args, check=check, timeout=timeout, text=True, capture_output=True)


def _check_opi5_board() -> None:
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


def _iface_exists(iface: str) -> bool:
    """Проверяет, поднят ли сетевой интерфейс WireGuard."""
    return Path(f"/sys/class/net/{iface}").exists()


def _sync_live_wireguard(iface: str, conf_path: Path) -> list[str]:
    """Применяет изменения из conf_path к работающему WireGuard без падения интерфейса."""
    wg_bin = shutil.which("wg") or "/usr/bin/wg"
    wg_quick_bin = shutil.which("wg-quick") or "/usr/bin/wg-quick"
    stripped = _run([wg_quick_bin, "strip", str(conf_path)], timeout=15)
    fd, tmp_strip = tempfile.mkstemp(prefix=".wg_strip_")
    try:
        os.chmod(tmp_strip, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(stripped.stdout)
        _run([wg_bin, "syncconf", iface, tmp_strip], timeout=15)
    finally:
        if os.path.exists(tmp_strip):
            os.unlink(tmp_strip)

    ka_proc = _run([wg_bin, "show", iface, "persistent-keepalive"], timeout=10)
    values: list[str] = []
    for row in ka_proc.stdout.splitlines():
        parts = row.split()
        if len(parts) >= 2:
            values.append(parts[1])
    return values


def apply_conf_update(
    conf_path: Path,
    keepalive: int,
    backup_path: Path,
    iface: str | None = None,
    ping_target: str | None = None,
) -> int:
    """Обновляет конфиг WireGuard (с бэкапом) и при необходимости применяет к живому интерфейсу."""
    target = validate_keepalive(keepalive)
    saved_backup = ensure_backup(conf_path, backup_path)
    original_text = conf_path.read_text(encoding="utf-8")
    updated_text, prev_vals = update_wg_conf_keepalive(original_text, target)
    _write_private_file(conf_path, updated_text, mode=0o600)
    print(
        f"[WG] {conf_path}: PersistentKeepalive {', '.join(prev_vals)} -> {target} с "
        f"(бэкап: {saved_backup})",
        flush=True,
    )

    if iface:
        if _iface_exists(iface):
            live_vals = _sync_live_wireguard(iface, conf_path)
            print(f"[WG] Живой интерфейс {iface}: persistent-keepalive={live_vals}", flush=True)
            if not live_vals or any(v != str(target) for v in live_vals):
                raise RuntimeError(
                    f"В ядре {iface} ожидался keepalive={target}, но прочитано {live_vals}"
                )
        else:
            print(
                f"[WG] Интерфейс {iface} сейчас не поднят; новое значение применится при запуске.",
                flush=True,
            )

    if ping_target and iface and _iface_exists(iface):
        ping_res = _run(["ping", "-c", "2", "-W", "3", ping_target], timeout=12, check=False)
        if ping_res.returncode != 0:
            raise RuntimeError(f"Пинг {ping_target} через {iface} не прошёл после syncconf")
        print(f"[WG] Проверка {ping_target} через {iface}: OK", flush=True)
    return 0


def board_status(conf_path: Path = DEFAULT_OPI_WG_CONF, iface: str = DEFAULT_OPI_IFACE) -> int:
    """Показывает текущее значение PersistentKeepalive на Orange Pi 5 (без печати ключей)."""
    _check_opi5_board()
    if conf_path.is_file():
        lines = [ln.strip() for ln in conf_path.read_text(encoding="utf-8").splitlines() if "PersistentKeepalive" in ln]
        print(f"[WG] Файл {conf_path}: {lines or ['не задано']}", flush=True)
    if _iface_exists(iface):
        wg_bin = shutil.which("wg") or "/usr/bin/wg"
        ka_proc = _run([wg_bin, "show", iface, "persistent-keepalive"], timeout=10)
        vals = [row.split()[1] for row in ka_proc.stdout.splitlines() if len(row.split()) >= 2]
        print(f"[WG] Живой интерфейс {iface}: persistent-keepalive={vals}", flush=True)
    else:
        print(f"[WG] Интерфейс {iface} сейчас не поднят.", flush=True)
    return 0


def board_rollback(
    conf_path: Path = DEFAULT_OPI_WG_CONF,
    backup_path: Path = DEFAULT_OPI_BACKUP,
    iface: str = DEFAULT_OPI_IFACE,
) -> int:
    """Восстанавливает /etc/wireguard/wg-drone.conf из бэкапа и применяет без разрыва."""
    _check_opi5_board()
    if not backup_path.is_file():
        raise FileNotFoundError(f"Резервная копия не найдена: {backup_path}")
    _write_private_file(conf_path, backup_path.read_text(encoding="utf-8"), mode=0o600)
    print(f"[ОТКАТ] Конфиг {conf_path} восстановлен из {backup_path}", flush=True)
    if _iface_exists(iface):
        live_vals = _sync_live_wireguard(iface, conf_path)
        print(f"[ОТКАТ] Живой интерфейс {iface}: persistent-keepalive={live_vals}", flush=True)
    return 0


def run_selftest() -> int:
    """Самопроверка логики обновления конфига (без root и системных вызовов)."""
    sample = (
        "[Interface]\n"
        "Address = 10.77.0.2/24\n"
        "PrivateKey = FAKE_PRIV\n"
        "\n"
        "[Peer]\n"
        "PublicKey = FAKE_PUB\n"
        "AllowedIPs = 10.77.0.0/24\n"
        "PersistentKeepalive = 20\n"
    )
    updated, prev = update_wg_conf_keepalive(sample, 10)
    assert prev == ["20"], f"unexpected prev={prev}"
    assert "PersistentKeepalive = 10" in updated
    assert "PrivateKey = FAKE_PRIV" in updated

    sample_no_ka = (
        "[Interface]\nAddress = 10.77.0.2/24\n\n[Peer]\nPublicKey = FAKE_PUB\nAllowedIPs = 10.77.0.0/24\n"
    )
    updated2, prev2 = update_wg_conf_keepalive(sample_no_ka, 12)
    assert prev2 == ["<absent>"]
    assert updated2.rstrip().endswith("PersistentKeepalive = 12")

    try:
        update_wg_conf_keepalive(sample, 3)
        raise AssertionError("Должна быть ошибка валидации < 10")
    except ValueError:
        pass
    print("WG_KEEPALIVE_SELFTEST_OK")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы CLI."""
    parser = argparse.ArgumentParser(description="Обновление PersistentKeepalive для WireGuard без обрыва SSH")
    parser.add_argument("--selftest", action="store_true", help="Самопроверка парсера конфигов")
    parser.add_argument("--keepalive", type=int, default=DEFAULT_KEEPALIVE, help="Значение в секундах (10..60)")
    parser.add_argument("--local-file", type=Path, help="Обновить локальный .conf файл без изменения интерфейса")
    parser.add_argument("--backup-file", type=Path, help="Путь для сохранения резервной копии")
    parser.add_argument("--apply-pc", action="store_true", help="Обновить pc_wg0.conf и применить к живому pc_wg0")
    parser.add_argument("--conf", type=Path, help="Путь к конфигу WireGuard (для --apply-pc)")
    parser.add_argument("--iface", default="pc_wg0", help="Имя живого интерфейса WireGuard (для --apply-pc)")
    parser.add_argument("--board", choices=["install", "status", "rollback"], help="Управление wg-drone на Orange Pi 5")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()

    if args.local_file:
        backup = args.backup_file or args.local_file.with_suffix(".conf.pre_keepalive.bak")
        return apply_conf_update(args.local_file, args.keepalive, backup_path=backup)

    if args.apply_pc:
        if os.geteuid() != 0:
            raise RuntimeError("Для обновления живого интерфейса pc_wg0 запустите через sudo (./run wg-keepalive)")
        conf = args.conf or (Path(__file__).resolve().parent.parent.parent / "tmp" / "wg_secrets" / "pc_wg0.conf")
        backup = args.backup_file or conf.with_suffix(".conf.pre_keepalive.bak")
        return apply_conf_update(conf, args.keepalive, backup_path=backup, iface=args.iface, ping_target="10.77.0.1")

    if args.board:
        if os.geteuid() != 0:
            raise RuntimeError("Для доступа к /etc/wireguard и wg запустите через sudo (./run opi-wg-keepalive)")
        if args.board == "status":
            return board_status()
        if args.board == "rollback":
            return board_rollback()
        _check_opi5_board()
        return apply_conf_update(
            DEFAULT_OPI_WG_CONF,
            args.keepalive,
            backup_path=DEFAULT_OPI_BACKUP,
            iface=DEFAULT_OPI_IFACE,
            ping_target="10.77.0.1",
        )

    raise RuntimeError("Укажи режим: --selftest, --local-file, --apply-pc или --board")


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
