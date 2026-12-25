#!/usr/bin/env python3
"""Генератор конфигов WireGuard (VPS + OPi5 + ПК) строго в tmp/wg_secrets/.

Безопасность:
- приватные ключи и готовые .conf сохраняются только в /home/work/AI_Video_Map1/tmp/wg_secrets/
  (каталог 0700, файлы 0600, каталог /tmp/ исключён из Git);
- при наличии существующих ключей не перезаписывает их без флага --force;
- использует штатную утилиту `wg` (wireguard-tools) без самодельной криптографии.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable

# Корневой каталог шаблонов WireGuard.
TPL_DIR = Path(__file__).resolve().parent
# Безопасный каталог хранения локальных ключей и конфигов (вне Git).
DEFAULT_OUT_DIR = TPL_DIR.parent.parent / "tmp" / "wg_secrets"

# Простейшая проверка формата host:port или ipv4:port.
_ENDPOINT_RE = re.compile(r"^[A-Za-z0-9._-]+:[0-9]{1,5}$")


class WgConfigError(ValueError):
    """Ошибка параметров, шаблонов или отсутствия wireguard-tools."""


def validate_endpoint(endpoint: str) -> str:
    """Проверяет формат VPS endpoint (например vps.example.com:51820)."""
    value = endpoint.strip()
    if not _ENDPOINT_RE.match(value):
        raise WgConfigError(f"Неверный формат endpoint: {endpoint!r} (ожидается host:port)")
    _host, port_str = value.rsplit(":", 1)
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise WgConfigError(f"Порт endpoint вне диапазона [1, 65535]: {port}")
    return value


def wg_gen_keypair() -> tuple[str, str]:
    """Генерирует пару ключей (private, public) через штатную утилиту wg."""
    wg_bin = shutil.which("wg")
    if not wg_bin:
        raise WgConfigError(
            "Утилита `wg` не найдена. Установи wireguard-tools (например: sudo apt-get install -y wireguard-tools)."
        )
    try:
        priv_proc = subprocess.run([wg_bin, "genkey"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        priv = priv_proc.stdout.strip()
        pub_proc = subprocess.run(
            [wg_bin, "pubkey"],
            input=priv + "\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        pub = pub_proc.stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise WgConfigError(f"Ошибка генерации ключей WireGuard: {exc}") from exc
    if not priv or not pub:
        raise WgConfigError("Утилита wg вернула пустой ключ")
    return priv, pub


def render_configs(
    vps_endpoint: str,
    mtu: int = 1280,
    keepalive: int = 10,
    out_dir: Path | None = None,
    tpl_dir: Path | None = None,
    keygen_fn: Callable[[], tuple[str, str]] = wg_gen_keypair,
    force: bool = False,
) -> dict[str, Path]:
    """Создаёт 3 готовых конфига wg0 (vps, opi5, pc) с правами 0600."""
    endpoint = validate_endpoint(vps_endpoint)
    listen_port = int(endpoint.rsplit(":", 1)[1])
    if not (1280 <= mtu <= 1420):
        raise WgConfigError(f"MTU={mtu} вне безопасного диапазона LTE [1280, 1420]")
    if not (10 <= keepalive <= 60):
        raise WgConfigError(f"PersistentKeepalive={keepalive} вне диапазона [10, 60]")

    src = tpl_dir or TPL_DIR
    dst = out_dir or DEFAULT_OUT_DIR
    targets = {
        "vps": dst / "vps_wg0.conf",
        "opi5": dst / "opi5_wg0.conf",
        "pc": dst / "pc_wg0.conf",
    }
    if not force:
        existing = [p for p in targets.values() if p.exists()]
        if existing:
            raise WgConfigError(f"Файлы уже существуют (используй --force для перезаписи): {existing[0]}")

    # Генерируем 3 независимые пары ключей (по одной на каждый узел).
    vps_priv, vps_pub = keygen_fn()
    opi_priv, opi_pub = keygen_fn()
    pc_priv, pc_pub = keygen_fn()

    mapping = {
        "LISTEN_PORT": str(listen_port),
        "MTU": str(mtu),
        "KEEPALIVE": str(keepalive),
        "VPS_ENDPOINT": endpoint,
        "VPS_PRIVATE_KEY": vps_priv,
        "VPS_PUBLIC_KEY": vps_pub,
        "OPI5_PRIVATE_KEY": opi_priv,
        "OPI5_PUBLIC_KEY": opi_pub,
        "PC_PRIVATE_KEY": pc_priv,
        "PC_PUBLIC_KEY": pc_pub,
    }

    dst.mkdir(parents=True, exist_ok=True)
    os.chmod(dst, 0o700)

    tpl_files = {
        "vps": src / "vps_wg0.conf.tpl",
        "opi5": src / "opi5_wg0.conf.tpl",
        "pc": src / "pc_wg0.conf.tpl",
    }
    for name, tpl_path in tpl_files.items():
        if not tpl_path.is_file():
            raise WgConfigError(f"Не найден шаблон: {tpl_path}")
        text = tpl_path.read_text(encoding="utf-8")
        rendered = text.format(**mapping)
        out_path = targets[name]
        # Пишем файл сразу с правами 0600, чтобы секреты не были видны другим пользователям.
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
    return targets


def run_selftest() -> int:
    """Проверяет рендер шаблонов на тестовых заглушках (без реальных ключей и wg)."""
    import tempfile

    counter = {"n": 0}

    def _fake_keygen() -> tuple[str, str]:
        counter["n"] += 1
        return f"FAKE_PRIV_{counter['n']}", f"FAKE_PUB_{counter['n']}"

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "wg"
        res = render_configs("203.0.113.10:51820", mtu=1280, out_dir=out, keygen_fn=_fake_keygen)
        assert set(res.keys()) == {"vps", "opi5", "pc"}
        vps_txt = res["vps"].read_text(encoding="utf-8")
        opi_txt = res["opi5"].read_text(encoding="utf-8")
        assert "10.77.0.2/32" in vps_txt and "10.77.0.3/32" in vps_txt
        assert "AllowedIPs = 10.77.0.0/24" in opi_txt
        assert "PersistentKeepalive = 10" in opi_txt
        assert "Endpoint = 203.0.113.10:51820" in opi_txt
    print("SELFTEST_OK")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки генератора."""
    parser = argparse.ArgumentParser(description="Генератор конфигов WireGuard в tmp/wg_secrets/")
    parser.add_argument("--endpoint", help="Внешний IP/домен и UDP-порт VPS, например 203.0.113.10:51820")
    parser.add_argument("--mtu", type=int, default=1280, help="MTU туннеля (для LTE рекомендуется 1280)")
    parser.add_argument("--keepalive", type=int, default=10, help="PersistentKeepalive в секундах (по умолчанию 10)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Каталог вывода (должен быть вне Git)")
    parser.add_argument("--force", action="store_true", help="Перезаписать существующие конфиги")
    parser.add_argument("--selftest", action="store_true", help="Самопроверка шаблонов на заглушках")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа генератора."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()
    if not args.endpoint:
        print("[ОШИБКА] Укажи --endpoint HOST:PORT (например 203.0.113.10:51820)", file=sys.stderr)
        return 1
    try:
        files = render_configs(
            args.endpoint,
            mtu=args.mtu,
            keepalive=args.keepalive,
            out_dir=args.out_dir,
            force=args.force,
        )
    except WgConfigError as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr)
        return 1
    print("[OK] Конфиги WireGuard созданы с правами 0600 (ВНЕ Git!):")
    for name, path in files.items():
        print(f"  - {name}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
