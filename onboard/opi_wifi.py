#!/usr/bin/env python3
"""Настраивает Orange Pi 5 как PPP-клиент Wi-Fi-моста на ESP32."""

import getpass
import glob
import os
import select
import signal
import shutil
import struct
import subprocess
import sys
import termios
import time
import zlib
from pathlib import Path

# Основные пути и ограничения температуры для работы платы.
PROJECT_TMP = Path("/home/work/AI_Video_Map1/tmp")
BOOT_CONFIG = Path("/boot/orangepiEnv.txt")
BOOT_BACKUP = PROJECT_TMP / "orangepiEnv.pre_esp_wifi"
UART_DEVICE = Path("/dev/ttyS0")
UART_OVERLAY = Path("/boot/dtb/rockchip/overlay/rk3588-uart0-m2.dtbo")
PPP_PEER = Path("/etc/ppp/peers/opi-esp32-wifi")
PPP_PEER_BACKUP = PROJECT_TMP / "opi-esp32-ppp-peer.pre_115200"
PPP_FIX_BACKUP = PROJECT_TMP / "opi_ppp.pre_fix"
PPP_SERVICE = Path("/etc/systemd/system/opi-esp32-ppp.service")
PPP_ROUTE_HOOK = Path("/etc/ppp/ip-up.d/opi-esp-wifi")
TEMP_STOP_C = 65.0
UART_MARKER = b"ESP32-WIFI-DONGLE PROVISION 1\n"
UART_ACK = b"ESP32-WIFI-DONGLE OK\n"
UART_ERROR = b"ESP32-WIFI-DONGLE ERR\n"

# Конфигурации PPP не содержат секретов; пароль остаётся только в ESP NVS.
PPP_PEER_TEXT = """\
/dev/ttyS0
115200
192.168.11.2:192.168.11.1
noauth
local
nocrtscts
persist
maxfail 0
holdoff 2
defaultroute
defaultroute-metric 500
"""
PPP_PEER_BAD_115 = PPP_PEER_TEXT.replace("defaultroute\ndefaultroute-metric 500\n", "defaultroute 50\nusepeerdns\n")
PPP_PEER_PREVIOUS_TEXT = PPP_PEER_BAD_115.replace("\n115200\n", "\n921600\n")
PPP_PEER_KNOWN = (PPP_PEER_TEXT, PPP_PEER_BAD_115, PPP_PEER_PREVIOUS_TEXT)
PPP_SERVICE_TEXT = """\
[Unit]
Description=Orange Pi PPP link through ESP32 Wi-Fi
After=network.target

[Service]
Type=simple
ExecStart=/usr/sbin/pppd call opi-esp32-wifi nodetach
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

# Резервный маршрут нужен при отключении Ethernet.
PPP_ROUTE_HOOK_TEXT = """\
#!/bin/sh
# Настраивает только нашу PPP-связь; чужие маршруты не заменяет.
set -eu
[ "${1:-}" = ppp0 ] && [ "${4:-}" = 192.168.11.2 ] && [ "${5:-}" = 192.168.11.1 ] || exit 0
if ! /usr/sbin/ip -4 route show default | /bin/grep -q '^default via 192\\.168\\.11\\.1 dev ppp0.*metric 500'; then
    /usr/sbin/ip -4 route add default via 192.168.11.1 dev ppp0 metric 500
fi
"""


def install_ppp_routes():
    """Добавляет маршруты PPP, не меняя профиль Ethernet и его маршрут."""
    check_board_and_temperature()
    check_owned_config(PPP_ROUTE_HOOK, PPP_ROUTE_HOOK_TEXT)
    ip = shutil.which("ip")
    if not ip or not Path("/usr/sbin/ip").exists():
        raise RuntimeError("не найдена команда ip; маршрут не изменён")
    defaults = subprocess.run([ip, "-4", "route", "show", "default"], capture_output=True,
                              text=True, timeout=10, check=True).stdout.splitlines()
    if any("metric 500" in line and not line.startswith("default via 192.168.11.1 dev ppp0")
           for line in defaults):
        raise RuntimeError("метрика 500 уже занята; изменение остановлено")
    link = subprocess.run([ip, "-4", "addr", "show", "dev", "ppp0"],
                          capture_output=True, text=True, timeout=10, check=True)
    if "inet 192.168.11.2 peer 192.168.11.1" not in link.stdout:
        raise RuntimeError("ожидаемая PPP-связь не поднята; маршрут не изменён")
    if not PPP_ROUTE_HOOK.exists():
        with PPP_ROUTE_HOOK.open("x", encoding="utf-8") as hook:
            hook.write(PPP_ROUTE_HOOK_TEXT)
        os.chmod(PPP_ROUTE_HOOK, 0o755)
    run_checked([str(PPP_ROUTE_HOOK), "ppp0", "ttyS0", "115200", "192.168.11.2", "192.168.11.1"], timeout=15)
    run_checked([ip, "-4", "route", "show", "default"], timeout=10)
    check_board_and_temperature()
    print("[PPP] Маршруты настроены; Ethernet сохранён. Доступ проверит Маша.", flush=True)


def restore_ppp_routes():
    """Убирает только созданный проектом маршрут PPP и его обработчик."""
    check_board_and_temperature()
    if not PPP_ROUTE_HOOK.exists() or PPP_ROUTE_HOOK.read_text() != PPP_ROUTE_HOOK_TEXT:
        raise RuntimeError("наш обработчик не найден или изменён; откат остановлен")
    ip = shutil.which("ip")
    if not ip:
        raise RuntimeError("не найдена команда ip; откат остановлен")
    defaults = subprocess.run([ip, "-4", "route", "show", "default"], capture_output=True,
                              text=True, timeout=10, check=True).stdout.splitlines()
    expected = "default via 192.168.11.1 dev ppp0 metric 500"
    if expected in defaults:
        run_checked([ip, "-4", "route", "del", "default", "via", "192.168.11.1",
                     "dev", "ppp0", "metric", "500"], timeout=10)
    PPP_ROUTE_HOOK.unlink()
    print("[ОТКАТ] Убраны только маршрут ESP32 и его обработчик; Ethernet сохранён.", flush=True)


def run_checked(arguments, timeout=600):
    """Запускает системную команду и сообщает об ошибке без скрытого сбоя."""
    subprocess.run(arguments, check=True, timeout=timeout)


def check_board_and_temperature():
    """Подтверждает Orange Pi 5, активный Ethernet и безопасную температуру."""
    model = Path("/proc/device-tree/model").read_bytes().rstrip(b"\0").decode()
    if model != "Orange Pi 5":
        raise RuntimeError("SSH ведёт не к Orange Pi 5: " + model)

    temperatures = []
    for sensor_path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            temperatures.append(int(Path(sensor_path).read_text().strip()) / 1000)
        except (OSError, ValueError):
            continue
    if not temperatures:
        raise RuntimeError("не удалось прочитать температуру Orange Pi")
    current_temperature = max(temperatures)
    print("[Температура] %.1f C" % current_temperature, flush=True)
    if current_temperature >= TEMP_STOP_C:
        raise RuntimeError("температура достигла %.1f C; действие остановлено" % TEMP_STOP_C)

    link = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "dev", "end1"],
        check=True, capture_output=True, text=True, timeout=10,
    )
    if " inet " not in link.stdout:
        raise RuntimeError("Ethernet end1 не имеет IPv4; оставляю настройки без изменений")


def install_ppp():
    """Устанавливает ppp только при отсутствии pppd."""
    if shutil.which("pppd"):
        print("[PPP] pppd уже установлен.", flush=True)
        return
    print("[PPP] Устанавливаю пакет ppp через текущий Ethernet.", flush=True)
    run_checked(["apt-get", "update"])
    run_checked(["apt-get", "install", "-y", "--no-install-recommends", "ppp"])


def overlay_config_text(original_text):
    """Добавляет uart0-m2, сохраняя все уже включённые overlays."""
    lines = original_text.splitlines()
    overlay_lines = [index for index, line in enumerate(lines) if line.startswith("overlays=")]
    if len(overlay_lines) > 1:
        raise RuntimeError("в orangepiEnv.txt найдено несколько строк overlays")
    if overlay_lines:
        line_index = overlay_lines[0]
        existing_names = lines[line_index].split("=", 1)[1].split()
        if "uart0-m2" not in existing_names:
            existing_names.append("uart0-m2")
            lines[line_index] = "overlays=" + " ".join(existing_names)
    else:
        lines.append("overlays=uart0-m2")
    return "\n".join(lines) + "\n"


def prepare_uart_and_reboot():
    """Сохраняет рабочую загрузочную настройку и включает аппаратный UART."""
    check_board_and_temperature()
    if not BOOT_CONFIG.is_file() or not UART_OVERLAY.is_file():
        raise RuntimeError("не найдены orangepiEnv.txt или overlay rk3588-uart0-m2.dtbo")

    install_ppp()
    PROJECT_TMP.mkdir(parents=True, exist_ok=True)
    original_text = BOOT_CONFIG.read_text()
    updated_text = overlay_config_text(original_text)

    if not BOOT_BACKUP.exists():
        with BOOT_BACKUP.open("xb") as backup_file:
            backup_file.write(BOOT_CONFIG.read_bytes())
        os.chmod(BOOT_BACKUP, 0o600)
        print("[Резерв] Сохранён рабочий boot-конфиг: " + str(BOOT_BACKUP), flush=True)
    elif overlay_config_text(BOOT_BACKUP.read_text()) != original_text:
        raise RuntimeError("найденная копия boot-конфига не соответствует текущему состоянию; остановлено")

    if updated_text != original_text:
        file_mode = BOOT_CONFIG.stat().st_mode & 0o777
        BOOT_CONFIG.write_text(updated_text)
        os.chmod(BOOT_CONFIG, file_mode)
        print("[UART] Добавлен overlay uart0-m2; overlays i2c5-m3 сохранён.", flush=True)
    else:
        print("[UART] Overlay уже указан; нужен перезапуск, чтобы применить его.", flush=True)

    if not UART_DEVICE.exists():
        print("[ПЕРЕЗАГРУЗКА] Применяю overlay; SSH временно прервётся.", flush=True)
        run_checked(["systemctl", "--no-block", "reboot"], timeout=15)
        raise SystemExit(42)


def read_uart_until(fd, marker, timeout_seconds):
    """Читает UART до появления заданного маркера или тайм-аута."""
    received = bytearray()
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.5)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 256)
        except BlockingIOError:
            continue
        if chunk:
            received.extend(chunk)
            if marker in received:
                return True
            if len(received) > 2048:
                del received[:-512]
    return False


def read_uart_reply(fd, timeout_seconds):
    """Читает подтверждение ESP32 и различает успех и отказ."""
    received = bytearray()
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.5)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 256)
        except BlockingIOError:
            continue
        if chunk:
            received.extend(chunk)
            if UART_ACK in received:
                return "ok"
            if UART_ERROR in received:
                return "error"
            if len(received) > 1024:
                del received[:-256]
    return "timeout"


def write_uart_all(fd, data):
    """Передаёт полный буфер по UART, учитывая частичную запись."""
    offset = 0
    while offset < len(data):
        try:
            offset += os.write(fd, data[offset:])
        except BlockingIOError:
            select.select([], [fd], [], 1.0)


def provision_wifi():
    """Передаёт SSID и пароль ESP32 без вывода пароля в журнал."""
    if not sys.stdin.isatty():
        raise RuntimeError("для скрытого ввода Wi-Fi пароля нужен SSH-терминал")
    ssid_text = input("Имя домашней Wi-Fi сети [BSP]: ").strip() or "BSP"
    password_text = getpass.getpass("Пароль Wi-Fi (ввод скрыт): ")
    ssid_bytes = bytearray(ssid_text.encode("utf-8"))
    password_bytes = bytearray(password_text.encode("utf-8"))
    if not 1 <= len(ssid_bytes) <= 32:
        raise RuntimeError("длина SSID должна быть от 1 до 32 байт")
    if not 8 <= len(password_bytes) <= 63 and not (
        len(password_bytes) == 64 and all(byte in b"0123456789abcdefABCDEF" for byte in password_bytes)
    ):
        raise RuntimeError("пароль Wi-Fi должен быть длиной 8-63 символа или 64 hex-символа")

    # Формат кадра ECFG совпадает с проверкой версии и CRC32 в прошивке ESP32.
    header = bytes((1, len(ssid_bytes), len(password_bytes), 0))
    payload = ssid_bytes + password_bytes
    checksum_input = header + payload
    frame = bytearray(b"ECFG" + checksum_input + struct.pack("<I", zlib.crc32(checksum_input) & 0xffffffff))

    uart_fd = None
    old_attributes = None
    try:
        uart_fd = os.open(str(UART_DEVICE), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        old_attributes = termios.tcgetattr(uart_fd)
        uart_attributes = termios.tcgetattr(uart_fd)
        uart_attributes[0] = 0
        uart_attributes[1] = 0
        uart_attributes[2] = termios.CLOCAL | termios.CREAD | termios.CS8
        uart_attributes[3] = 0
        uart_attributes[4] = termios.B115200
        uart_attributes[5] = termios.B115200
        uart_attributes[6][termios.VMIN] = 0
        uart_attributes[6][termios.VTIME] = 0
        termios.tcsetattr(uart_fd, termios.TCSANOW, uart_attributes)
        termios.tcflush(uart_fd, termios.TCIOFLUSH)

        print("[ESP32] Жду маркер конфигурации по UART, пароль не выводится.", flush=True)
        if not read_uart_until(uart_fd, UART_MARKER, 30):
            raise RuntimeError("ESP32 не ждёт настройки на UART; проверь питание и состояние платы")
        write_uart_all(uart_fd, frame)
        reply = read_uart_reply(uart_fd, 8)
        if reply == "error":
            raise RuntimeError("ESP32 отклонила Wi-Fi данные; проверь SSID и пароль")
        if reply != "ok":
            raise RuntimeError("ESP32 не подтвердила приём Wi-Fi данных")
        print("[ESP32] Wi-Fi данные приняты и сохранены в NVS.", flush=True)
    finally:
        if uart_fd is not None:
            if old_attributes is not None:
                termios.tcsetattr(uart_fd, termios.TCSANOW, old_attributes)
            os.close(uart_fd)
        for secret_buffer in (password_bytes, frame):
            for index in range(len(secret_buffer)):
                secret_buffer[index] = 0
        password_text = ""


def write_owned_config(path, content, mode):
    """Создаёт файл проекта только если он отсутствует или уже совпадает."""
    check_owned_config(path, content)
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    os.chmod(path, mode)


def check_owned_config(path, content):
    """Проверяет существующую конфигурацию и запрещает перезапись чужой."""
    if path.exists() and path.read_text() != content:
        raise RuntimeError("не перезаписываю существующую конфигурацию: " + str(path))


def replace_ppp_peer(content):
    """Атомарно заменяет PPP-файл только через новый файл в том же каталоге."""
    temp_path = PPP_PEER.with_name(PPP_PEER.name + ".new")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(temp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, PPP_PEER)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def update_owned_ppp_peer():
    """Исправляет известный файл PPP и оставляет его копию для точного отката."""
    if not PPP_PEER.exists():
        return
    current_text = PPP_PEER.read_text()
    if current_text == PPP_PEER_TEXT:
        return
    if current_text not in (PPP_PEER_BAD_115, PPP_PEER_PREVIOUS_TEXT):
        raise RuntimeError("PPP-файл отличается от известных версий; не меняю: " + str(PPP_PEER))

    PROJECT_TMP.mkdir(parents=True, exist_ok=True)
    if PPP_FIX_BACKUP.exists():
        if PPP_FIX_BACKUP.read_text() != current_text:
            raise RuntimeError("файл отката PPP уже существует с другим содержимым: " + str(PPP_FIX_BACKUP))
    else:
        with PPP_FIX_BACKUP.open("x", encoding="utf-8") as backup:
            backup.write(current_text)
        os.chmod(PPP_FIX_BACKUP, 0o600)

    replace_ppp_peer(PPP_PEER_TEXT)
    print("[PPP] Исправлена скорость 115200 и метрика маршрута 500; прежний файл: " + str(PPP_FIX_BACKUP), flush=True)


def stop_ppp_for_uart():
    """Останавливает PPP при необходимости и возвращает прежнее состояние службы."""
    if not PPP_SERVICE.exists():
        return False
    state = subprocess.run(
        ["systemctl", "is-active", "--quiet", "opi-esp32-ppp.service"],
        check=False, timeout=10,
    )
    if state.returncode == 0:
        run_checked(["systemctl", "stop", "opi-esp32-ppp.service"], timeout=30)
        return True
    elif state.returncode not in (3, 4):
        raise RuntimeError("не удалось определить состояние службы PPP; UART не трогаю")
    return False


def restore_ppp_fix():
    """Возвращает точный файл PPP до исправления без изменения Ethernet и boot."""
    check_board_and_temperature()
    if not PPP_FIX_BACKUP.is_file():
        raise RuntimeError("копия PPP до исправления не найдена: " + str(PPP_FIX_BACKUP))
    backup_text = PPP_FIX_BACKUP.read_text()
    if backup_text not in (PPP_PEER_BAD_115, PPP_PEER_PREVIOUS_TEXT):
        raise RuntimeError("содержимое копии PPP не соответствует известной конфигурации")
    if not PPP_PEER.exists() or PPP_PEER.read_text() != PPP_PEER_TEXT:
        raise RuntimeError("текущий PPP-файл изменён; откат без проверки запрещён")
    check_owned_config(PPP_SERVICE, PPP_SERVICE_TEXT)
    was_active = stop_ppp_for_uart()
    try:
        replace_ppp_peer(backup_text)
    finally:
        if was_active:
            run_checked(["systemctl", "start", "opi-esp32-ppp.service"], timeout=30)
    print("[ОТКАТ] Восстановлен прежний PPP-файл. Ethernet и загрузочные настройки не менялись.", flush=True)


def start_ppp(provision=True):
    """Настраивает PPP, при необходимости передавая ESP32 Wi-Fi данные."""
    check_board_and_temperature()
    if not UART_DEVICE.exists():
        raise RuntimeError("/dev/ttyS0 отсутствует; сначала примени overlay и перезагрузи Orange Pi")
    install_ppp()
    # Проверяет конфликты до передачи секретных данных устройству.
    if PPP_PEER.exists() and PPP_PEER.read_text() not in PPP_PEER_KNOWN:
        raise RuntimeError("PPP-файл отличается от известных версий; не меняю: " + str(PPP_PEER))
    check_owned_config(PPP_SERVICE, PPP_SERVICE_TEXT)
    was_active = stop_ppp_for_uart()
    try:
        if provision:
            provision_wifi()
        update_owned_ppp_peer()
        write_owned_config(PPP_PEER, PPP_PEER_TEXT, 0o600)
        write_owned_config(PPP_SERVICE, PPP_SERVICE_TEXT, 0o644)
        run_checked(["systemctl", "daemon-reload"], timeout=30)
        run_checked(["systemctl", "enable", "--now", "opi-esp32-ppp.service"], timeout=30)
    except Exception:
        if was_active:
            subprocess.run(["systemctl", "start", "opi-esp32-ppp.service"], check=False, timeout=30)
        raise

    # PPP должен появиться только после того, как ESP32 подключилась к Wi-Fi.
    connected = False
    for attempt in range(60):
        if attempt and attempt % 10 == 0:
            check_board_and_temperature()
        result = subprocess.run(
            ["ip", "-4", "addr", "show", "dev", "ppp0"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0 and " inet " in result.stdout:
            print("[PPP] " + result.stdout.strip(), flush=True)
            connected = True
            break
        time.sleep(1)
    if not connected:
        subprocess.run(["systemctl", "status", "--no-pager", "opi-esp32-ppp.service"], check=False)
        raise RuntimeError("ppp0 не поднялся; Ethernet оставь подключённым")

    # Проверяет, что внешний IPv4 трафик проходит через ESP32, если ping установлен.
    if shutil.which("ping"):
        ping_result = subprocess.run(
            ["ping", "-I", "ppp0", "-c", "1", "-W", "3", "1.1.1.1"],
            capture_output=True, text=True, timeout=8, check=False,
        )
        print("[Интернет через PPP] " + ("доступен" if ping_result.returncode == 0 else "не подтверждён"), flush=True)
    check_board_and_temperature()
    print("[ГОТОВО] ESP32 подключена к Wi-Fi, PPP работает. Ethernet пока не отключай до проверки доступа.", flush=True)


def diagnose():
    """Показывает состояние PPP и аппаратного UART только для чтения."""
    check_board_and_temperature()

    commands = [
        ["systemctl", "status", "--no-pager", "opi-esp32-ppp.service"],
        ["journalctl", "-b", "-u", "opi-esp32-ppp.service", "--no-pager", "-n", "80"],
        ["ip", "-s", "link", "show", "ppp0"],
        ["cat", "/proc/tty/driver/serial"],
        ["stat", "/dev/ttyS0"],
        ["cat", "/etc/ppp/peers/opi-esp32-wifi"],
        ["grep", "^overlays=", "/boot/orangepiEnv.txt"],
        ["grep", "-i", "uart0", "/sys/kernel/debug/clk/clk_summary"],
    ]
    for command in commands:
        print("\n[Чтение] " + " ".join(command), flush=True)
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=20, check=False,
        )
        output = result.stdout + result.stderr
        print(output.rstrip() or "(нет вывода)", flush=True)

    # Два измерения отличают текущий обмен PPP от старого ввода Wi-Fi данных.
    print("\n[UART] Повторное чтение счётчиков через 12 секунд:", flush=True)
    time.sleep(12)
    try:
        serial_lines = Path("/proc/tty/driver/serial").read_text().splitlines()
        uart_lines = [line for line in serial_lines if line.startswith("0:")]
        print("\n".join(uart_lines) if uart_lines else "UART0 в счётчиках не найден", flush=True)
    except OSError as error:
        print("Не удалось прочитать счётчики UART: " + str(error), flush=True)
    check_board_and_temperature()


def trace_ppp():
    """Временно включает журнал управляющих кадров PPP и возвращает прежний режим."""
    check_board_and_temperature()
    service = "opi-esp32-ppp.service"
    recent = subprocess.run(
        ["journalctl", "-b", "-u", service, "--no-pager", "-n", "100", "-o", "cat"],
        capture_output=True, text=True, timeout=15, check=True,
    )
    if any("sent [LCP" in line or "rcvd [LCP" in line for line in recent.stdout.splitlines()):
        raise RuntimeError("в журнале уже есть подробные кадры LCP; состояние отладки нужно проверить вручную")
    result = subprocess.run(
        ["systemctl", "show", "--property=MainPID", "--value", service],
        capture_output=True, text=True, timeout=10, check=True,
    )
    pid = int(result.stdout.strip())
    if pid <= 1:
        raise RuntimeError("служба PPP не запущена; подробный журнал не включён")
    cursor_result = subprocess.run(
        ["journalctl", "-b", "-u", service, "--no-pager", "-n", "0", "--show-cursor"],
        capture_output=True, text=True, timeout=15, check=True,
    )
    cursor_lines = [line.split(": ", 1)[1] for line in cursor_result.stdout.splitlines()
                    if line.startswith("-- cursor: ")]
    if not cursor_lines:
        raise RuntimeError("не удалось определить позицию журнала; отладка не включена")
    pid_path = Path("/proc/%d/cmdline" % pid)
    if not pid_path.exists() or b"pppd" not in pid_path.read_bytes():
        raise RuntimeError("процесс PPP изменился; отладка не включена")

    def interrupt_trace(signum, frame):
        """Возвращает прежний режим отладки при завершении SSH или Ctrl+C."""
        raise RuntimeError("чтение журнала прервано сигналом %d" % signum)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, interrupt_trace)
    # SIGUSR1 только переключает временную отладку уже работающего pppd.
    toggled = False
    try:
        os.kill(pid, signal.SIGUSR1)
        toggled = True
        print("[PPP] Читаю управляющие кадры 22 секунды; настройки сети не меняются.", flush=True)
        time.sleep(22)
    finally:
        if toggled:
            current = subprocess.run(
                ["systemctl", "show", "--property=MainPID", "--value", service],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if current.returncode == 0 and current.stdout.strip() == str(pid) and pid_path.exists():
                os.kill(pid, signal.SIGUSR1)
                print("[PPP] Прежний режим журнала восстановлен.", flush=True)
            else:
                print("[PPP] Процесс сменился; повторный сигнал не отправлялся.", flush=True)

    trace = subprocess.run(
        ["journalctl", "-b", "-u", service, "--no-pager", "-o", "cat", "--after-cursor", cursor_lines[-1]],
        capture_output=True, text=True, timeout=15, check=True,
    )
    selected = [line for line in trace.stdout.splitlines()
                if any(marker in line for marker in ("sent [LCP", "rcvd [LCP", "sent [IPCP", "rcvd [IPCP",
                                                     "timeout sending Config", "Connect: ppp0", "Connection terminated"))]
    print("[PPP] Управляющие кадры и состояние:", flush=True)
    print("\n".join(selected[-50:]) if selected else "Подходящих строк в журнале нет.", flush=True)
    check_board_and_temperature()


def ppp_fcs(data):
    """Вычисляет внутреннее состояние контрольной суммы PPP FCS-16."""
    result = 0xffff
    for byte in data:
        result ^= byte
        for _ in range(8):
            result = (result >> 1) ^ (0x8408 if result & 1 else 0)
    return result


def ppp_lcp_probe(fd):
    """Слушает запуск PPP и отправляет пустой стандартный LCP Configure-Request."""
    if ppp_fcs(b"123456789") ^ 0xffff != 0x906e:
        raise RuntimeError("проверка алгоритма контрольной суммы PPP не пройдена")
    packet = b"\xff\x03\xc0\x21\x01\x71\x00\x04"
    packet += struct.pack("<H", ppp_fcs(packet) ^ 0xffff)
    escaped = bytearray(b"\x7e")
    for byte in packet:
        if byte < 0x20 or byte in (0x7d, 0x7e):
            escaped.extend((0x7d, byte ^ 0x20))
        else:
            escaped.append(byte)
    escaped.append(0x7e)

    print("[PPP] Ожидаю запуск ESP32 и проверяю служебный LCP; пароль не передаётся.", flush=True)
    start = time.monotonic()
    next_request = start + 8
    deadline = start + 23
    frame = bytearray()
    escape_next = False
    valid_lcp = 0
    lcp_responses = 0
    byte_count = 0
    requests = 0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_request:
            write_uart_all(fd, escaped)
            requests += 1
            next_request = now + 3
        ready, _, _ = select.select([fd], [], [], 0.25)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 1024)
        except BlockingIOError:
            continue
        byte_count += len(chunk)
        for byte in chunk:
            if byte == 0x7e:
                if len(frame) >= 6 and ppp_fcs(frame) == 0xf0b8:
                    payload = frame[:-2]
                    if payload[:2] == b"\xff\x03":
                        payload = payload[2:]
                    if len(payload) >= 6 and payload[:2] == b"\xc0\x21":
                        valid_lcp += 1
                        if payload[2] in (2, 3, 4) and payload[3] == 0x71:
                            lcp_responses += 1
                frame.clear()
                escape_next = False
            elif byte == 0x7d and not escape_next:
                escape_next = True
            else:
                frame.append(byte ^ 0x20 if escape_next else byte)
                escape_next = False
                if len(frame) > 4096:
                    frame.clear()
    print("[PPP] Принято байт: %d; корректных LCP-кадров: %d; запросов отправлено: %d; ответов на них: %d" %
          (byte_count, valid_lcp, requests, lcp_responses), flush=True)
    if lcp_responses:
        print("[PPP] ESP32 ответила на прямой LCP-запрос Orange Pi.", flush=True)
    elif valid_lcp:
        print("[PPP] ESP32 передаёт LCP, но ответ на прямой запрос не подтверждён.", flush=True)
    else:
        print("[PPP] Корректные LCP-кадры от ESP32 не получены.", flush=True)


def uart_probe():
    """Временно читает стартовый маркер ESP32 и восстанавливает службу PPP."""
    check_board_and_temperature()
    state = subprocess.run(["systemctl", "is-active", "--quiet", "opi-esp32-ppp.service"],
                           check=False, timeout=10)
    if state.returncode not in (0, 3):
        raise RuntimeError("не удалось определить исходное состояние PPP")
    was_active = state.returncode == 0
    fd = None
    old_attributes = None

    def interrupt_probe(signum, frame):
        """Выполняет восстановление PPP при получении сигнала завершения."""
        raise RuntimeError("проверка прервана сигналом %d" % signum)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, interrupt_probe)
    try:
        if was_active:
            run_checked(["systemctl", "stop", "opi-esp32-ppp.service"], timeout=30)
        fd = os.open(str(UART_DEVICE), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        old_attributes = termios.tcgetattr(fd)
        attributes = termios.tcgetattr(fd)
        attributes[0] = 0
        attributes[1] = 0
        attributes[2] = termios.CLOCAL | termios.CREAD | termios.CS8
        attributes[3] = 0
        attributes[4] = termios.B115200
        attributes[5] = termios.B115200
        attributes[6][termios.VMIN] = 0
        attributes[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attributes)
        termios.tcflush(fd, termios.TCIOFLUSH)
        print("[UART_READY] Ожидаю стартовый маркер ESP32 25 секунд", flush=True)
        if read_uart_until(fd, UART_MARKER, 25):
            print("[UART] Стартовый маркер ESP32 принят на 115200 бод", flush=True)
        else:
            raise RuntimeError("стартовый маркер ESP32 не получен")
        # Версия 0 отклоняется прошивкой до чтения данных и записи Wi-Fi в NVS.
        write_uart_all(fd, b"ECFG\x00\x01\x00\x00")
        if read_uart_until(fd, UART_ERROR, 3):
            print("[UART] Ответ ESP32 получен: обе линии работают на 115200 бод", flush=True)
        else:
            raise RuntimeError("маркер принят, но ESP32 не ответила на запрос Orange Pi")
        ppp_lcp_probe(fd)
    finally:
        try:
            if fd is not None:
                try:
                    if old_attributes is not None:
                        termios.tcsetattr(fd, termios.TCSANOW, old_attributes)
                finally:
                    os.close(fd)
        finally:
            if was_active:
                run_checked(["systemctl", "start", "opi-esp32-ppp.service"], timeout=30)
                print("[PPP] Исходное состояние службы восстановлено", flush=True)


def rollback():
    """Останавливает PPP и возвращает точную загрузочную конфигурацию из копии."""
    check_board_and_temperature()
    if not BOOT_BACKUP.is_file():
        raise RuntimeError("копия исходного boot-конфига не найдена: " + str(BOOT_BACKUP))
    current_text = BOOT_CONFIG.read_text()
    backup_text = BOOT_BACKUP.read_text()
    if current_text != overlay_config_text(backup_text):
        raise RuntimeError("boot-конфиг изменился после настройки; откат остановлен без перезаписи")
    if PPP_PEER_BACKUP.exists() and (
        not PPP_PEER.exists() or PPP_PEER.read_text() != PPP_PEER_TEXT
    ):
        raise RuntimeError("PPP-файл изменился после обновления; откат остановлен без перезаписи")
    subprocess.run(["systemctl", "disable", "--now", "opi-esp32-ppp.service"], check=False)
    if PPP_PEER_BACKUP.exists():
        PPP_PEER.write_text(PPP_PEER_BACKUP.read_text())
        os.chmod(PPP_PEER, 0o600)
        print("[ОТКАТ] Восстановлен прежний PPP-файл: " + str(PPP_PEER_BACKUP), flush=True)
    elif PPP_PEER.exists() and PPP_PEER.read_text() in (PPP_PEER_TEXT, PPP_PEER_PREVIOUS_TEXT):
        PPP_PEER.unlink()
    if PPP_SERVICE.exists() and PPP_SERVICE.read_text() == PPP_SERVICE_TEXT:
        PPP_SERVICE.unlink()
    BOOT_CONFIG.write_text(backup_text)
    run_checked(["systemctl", "daemon-reload"], timeout=30)
    print("[ОТКАТ] Восстановлен boot-конфиг. Перезапускаю Orange Pi.", flush=True)
    run_checked(["systemctl", "--no-block", "reboot"], timeout=15)
    raise SystemExit(42)


def main():
    """Запускает этап настройки, подключения или явно запрошенного отката."""
    if os.geteuid() != 0:
        raise RuntimeError("запустите этот этап через sudo из ./run")
    if len(sys.argv) != 2 or sys.argv[1] not in ("prepare", "connect", "reconnect", "routes", "routes-rollback", "rollback", "fix-rollback", "diag", "uart-probe", "trace"):
        raise RuntimeError("неизвестный режим настройки или диагностики")
    mode = sys.argv[1]
    if mode == "prepare":
        prepare_uart_and_reboot()
    elif mode == "connect":
        start_ppp()
    elif mode == "reconnect":
        start_ppp(provision=False)
    elif mode == "routes":
        install_ppp_routes()
    elif mode == "routes-rollback":
        restore_ppp_routes()
    elif mode == "diag":
        diagnose()
    elif mode == "uart-probe":
        uart_probe()
    elif mode == "trace":
        trace_ppp()
    elif mode == "fix-rollback":
        restore_ppp_fix()
    else:
        rollback()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print("[ОШИБКА] " + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
