#!/usr/bin/env python3
"""Собрать безопасный аппаратный паспорт Orange Pi 5 без изменений системы."""

from datetime import datetime, timezone
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess


def read_text(path: Path) -> str | None:
    """Считать небольшой системный файл, не прерывая сбор при его отсутствии."""
    try:
        return path.read_text(errors="replace").strip("\x00\n ")
    except OSError:
        return None


def run_json(command: list[str]) -> object | None:
    """Выполнить штатную команду чтения с ограничением времени."""
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=5, check=True)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def thermal_data() -> dict:
    """Собрать температуру, пороги ядра и текущее состояние PWM вентилятора."""
    zones = []
    for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        raw = read_text(zone / "temp")
        if raw is None:
            continue
        try:
            temperature = int(raw) / 1000
        except ValueError:
            continue
        trips = []
        for path in sorted(zone.glob("trip_point_*_temp")):
            raw_trip = read_text(path)
            if raw_trip is None:
                continue
            try:
                trip_temp = int(raw_trip) / 1000
            except ValueError:
                continue
            trip_type = read_text(Path(str(path).replace("_temp", "_type")))
            trips.append({"c": trip_temp, "type": trip_type})
        zones.append({"name": read_text(zone / "type") or zone.name,
                      "c": temperature, "trips": trips})

    fans = []
    for hwmon in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        if read_text(hwmon / "name") == "pwmfan":
            fans.append({"pwm": read_text(hwmon / "pwm1"),
                         "enabled": read_text(hwmon / "pwm1_enable")})
    fan_node = Path("/proc/device-tree/pwm-fan")
    steps = []
    levels = []
    try:
        for filename, output in (("rockchip,temp-trips", steps),
                                 ("cooling-levels", levels)):
            raw = (fan_node / filename).read_bytes()
            output.extend(int.from_bytes(raw[i:i + 4], "big")
                          for i in range(0, len(raw), 4))
    except OSError:
        pass
    return {"zones": zones, "fans": fans,
            "fan_steps_raw": steps, "fan_levels": levels}


def usb_devices() -> list[dict]:
    """Перечислить только VID/PID и название USB без серийных номеров."""
    devices = []
    for device in sorted(Path("/sys/bus/usb/devices").glob("*")):
        vendor = read_text(device / "idVendor")
        product = read_text(device / "idProduct")
        if vendor and product:
            devices.append({"vid_pid": f"{vendor}:{product}",
                            "name": read_text(device / "product")})
    return devices


def network_addresses() -> list[dict]:
    """Собрать имена интерфейсов и IP без MAC-адресов."""
    data = run_json(["ip", "-j", "addr", "show"])
    if not isinstance(data, list):
        return []
    return [{"name": item.get("ifname"), "state": item.get("operstate"),
             "ip": [addr.get("local") for addr in item.get("addr_info", [])
                    if addr.get("family") == "inet"]}
            for item in data]


def package_versions() -> dict:
    """Проверить наличие Python-библиотек без загрузки моделей и модулей."""
    modules = ("numpy", "cv2", "onnxruntime", "rknn", "pymavlink", "serial", "yaml", "torch")
    packages = ("numpy", "opencv-python", "onnxruntime", "rknn-toolkit-lite2",
                "pymavlink", "pyserial", "PyYAML", "torch")
    versions = {}
    for package in packages:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return {"modules": {name: importlib.util.find_spec(name) is not None
                        for name in modules}, "versions": versions}


def main() -> None:
    """Вывести JSON-паспорт для сохранения на ноутбуке."""
    os_release = {}
    for line in (read_text(Path("/etc/os-release")) or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            if key in ("PRETTY_NAME", "ID", "VERSION_ID"):
                os_release[key] = value.strip('"')
    disk = shutil.disk_usage("/")
    block = run_json(["lsblk", "-J", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL"])
    model_file = Path("/proc/device-tree/model")
    model = (model_file.read_bytes().strip(b"\x00").decode(errors="replace")
             if model_file.exists() else None)
    video_names = {}
    for node in Path("/sys/class/video4linux").glob("*"):
        video_names[node.name] = read_text(node / "name")
    report = {
        "collected_utc": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "hostname": platform.node(),
        "os": os_release,
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "memory_kib": {key: int(value.split()[0])
                       for line in (read_text(Path("/proc/meminfo")) or "").splitlines()
                       if (key := line.split(":", 1)[0]) in
                       ("MemTotal", "MemAvailable", "SwapTotal")
                       for value in [line.split(":", 1)[1]]},
        "root_storage_bytes": {"total": disk.total, "free": disk.free},
        "block_devices": block,
        "network": network_addresses(),
        "usb": usb_devices(),
        "video_nodes": [str(path) for pattern in ("video*", "media*")
                        for path in sorted(Path("/dev").glob(pattern))],
        "video_names": video_names,
        "accelerator_nodes": [str(path) for pattern in ("rknpu*", "dri/renderD*")
                              for path in sorted(Path("/dev").glob(pattern))],
        "npu_platform_devices": [path.name for path in
                                 Path("/sys/bus/platform/devices").glob("*rknpu*")],
        "tools": {name: shutil.which(name) for name in
                  ("ffmpeg", "v4l2-ctl", "rknn_server")},
        "packages": package_versions(),
        "thermal": thermal_data(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
