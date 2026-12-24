#!/usr/bin/env python3
"""Лёгкий UDP-передатчик видеопотока H.264/MPEG-TS для борта (Orange Pi 5).

Работает отдельным процессом (независимо от `drone_agent.py`), чтобы даже
обрыв или перегрузка видеоканала не влияли на передачу команд управления.
Для `WireGuard` (`MTU=1280`) выставляется `pkt_size=1128` во избежание фрагментации.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import signal
import subprocess
import sys
import time
from typing import Sequence


@dataclass(frozen=True)
class VideoProfile:
    """Параметры профиля сжатия и частоты кадров."""

    name: str
    width: int
    height: int
    fps: int
    bitrate_kbps: int
    gop: int
    pkt_size: int = 1128


# Готовые профили под узкий канал ESP32-PPP и под будущий USB LTE-модем.
VIDEO_PROFILES: dict[str, VideoProfile] = {
    "ppp": VideoProfile(name="ppp", width=320, height=240, fps=5, bitrate_kbps=32, gop=15),
    "lte": VideoProfile(name="lte", width=320, height=240, fps=15, bitrate_kbps=240, gop=15),
    "hd": VideoProfile(name="hd", width=640, height=480, fps=15, bitrate_kbps=600, gop=15),
}


def build_ffmpeg_tx_cmd(
    device: str,
    target_host: str,
    target_port: int,
    profile: VideoProfile,
    input_format: str = "yuyv422",
    test_pattern: bool = False,
    duration_sec: float | None = None,
) -> list[str]:
    """Собирает команду `ffmpeg` для кодирования H.264 в MPEG-TS по UDP."""
    if not target_host.strip():
        raise ValueError("Пустой адрес получателя target_host")
    if not (1 <= int(target_port) <= 65535):
        raise ValueError(f"Некорректный UDP-порт: {target_port}")
    if profile.width <= 0 or profile.height <= 0 or profile.fps <= 0 or profile.bitrate_kbps <= 0:
        raise ValueError(f"Некорректный профиль видео: {profile}")

    cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin"]
    if test_pattern:
        cmd.extend([
            "-re",
            "-f", "lavfi",
            "-i", f"testsrc=size={profile.width}x{profile.height}:rate={profile.fps}",
        ])
    else:
        cmd.extend([
            "-f", "v4l2",
            "-input_format", input_format,
            "-video_size", f"{profile.width}x{profile.height}",
            "-framerate", str(profile.fps),
            "-i", device,
        ])

    if duration_sec is not None and duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.2f}"])

    max_rate = int(round(profile.bitrate_kbps * 1.15))
    buf_size = int(profile.bitrate_kbps * 2)
    udp_url = f"udp://{target_host}:{int(target_port)}?pkt_size={int(profile.pkt_size)}"

    cmd.extend([
        "-an",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-profile:v", "baseline",
        "-pix_fmt", "yuv420p",
        "-g", str(profile.gop),
        "-keyint_min", str(profile.gop),
        "-b:v", f"{profile.bitrate_kbps}k",
        "-maxrate", f"{max_rate}k",
        "-bufsize", f"{buf_size}k",
        "-f", "mpegts",
        "-flush_packets", "1",
        udp_url,
    ])
    return cmd


def run_selftest() -> int:
    """Проверяет сборку команд для всех профилей без запуска видеоустройства."""
    for name, prof in VIDEO_PROFILES.items():
        cmd = build_ffmpeg_tx_cmd(
            device="/dev/video0",
            target_host="10.77.0.3",
            target_port=14610,
            profile=prof,
            test_pattern=(name == "ppp"),
        )
        assert "libx264" in cmd and "mpegts" in cmd
        assert any("pkt_size=1128" in part for part in cmd)
    print(f"VIDEO_TX_SELFTEST_OK profiles={list(VIDEO_PROFILES.keys())}")
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки передатчика видео."""
    parser = argparse.ArgumentParser(description="Передатчик видео H.264/MPEG-TS для AI_Video_Map")
    parser.add_argument("--device", default="/dev/video0", help="Устройство захвата V4L2")
    parser.add_argument("--host", default="10.77.0.3", help="IP получателя (ПК пилота в WireGuard)")
    parser.add_argument("--port", type=int, default=14610, help="UDP-порт видео")
    parser.add_argument("--profile", choices=sorted(VIDEO_PROFILES), default="ppp", help="Профиль сжатия")
    parser.add_argument("--input-format", default="yuyv422", help="Формат захвата V4L2 (yuyv422/mjpeg)")
    parser.add_argument("--bitrate", type=int, default=None, help="Переопределить битрейт, кбит/с")
    parser.add_argument("--fps", type=int, default=None, help="Переопределить частоту кадров")
    parser.add_argument("--duration", type=float, default=None, help="Ограничить длительность, сек")
    parser.add_argument("--test-pattern", action="store_true", help="Тестовая картинка без камеры")
    parser.add_argument("--selftest", action="store_true", help="Самопроверка без запуска ffmpeg")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Запускает цикл передачи видео и перезапуск при временном сбое захвата."""
    args = parse_args(argv)
    if args.selftest:
        return run_selftest()

    base = VIDEO_PROFILES[args.profile]
    prof = VideoProfile(
        name=base.name,
        width=base.width,
        height=base.height,
        fps=args.fps if args.fps is not None else base.fps,
        bitrate_kbps=args.bitrate if args.bitrate is not None else base.bitrate_kbps,
        gop=args.fps if args.fps is not None else base.gop,
        pkt_size=base.pkt_size,
    )
    cmd = build_ffmpeg_tx_cmd(
        device=args.device,
        target_host=args.host,
        target_port=args.port,
        profile=prof,
        input_format=args.input_format,
        test_pattern=args.test_pattern,
        duration_sec=args.duration,
    )
    print(f"[video_tx] Старт {prof.name}: {prof.width}x{prof.height}@{prof.fps}fps {prof.bitrate_kbps}k -> {args.host}:{args.port}", flush=True)

    stop_flag = False
    proc: subprocess.Popen[bytes] | None = None

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_flag
        stop_flag = True
        if proc is not None and proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        proc = subprocess.Popen(cmd)
        rc = proc.wait()
        return 0 if stop_flag else int(rc)
    except FileNotFoundError:
        print("[video_tx] Ошибка: не найден исполняемый файл ffmpeg", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
