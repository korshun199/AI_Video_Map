#!/usr/bin/env python3
"""Проверить Betaflight-плату и отправить безопасный переход в системный DFU."""

import glob
import time

import serial


EXPECTED_PORT_ID = "TBF81_GENERIC_F4UNI_0x8000000"
EXPECTED_USB_PATH = "/sys/bus/usb/devices/3-1"


def read_v1_frame(port, expected_code, timeout=2.0):
    """Прочитать ответ MSPv1, сверив код и XOR-контрольную сумму."""
    deadline = time.monotonic() + timeout
    buffer = bytearray()
    while time.monotonic() < deadline:
        value = port.read(1)
        if not value:
            continue
        buffer.extend(value)
        while len(buffer) >= 3 and buffer[:3] not in (b"$M>", b"$M!"):
            del buffer[0]
        if len(buffer) < 6:
            continue
        length = buffer[3]
        frame_size = length + 6
        if len(buffer) < frame_size:
            continue
        frame = bytes(buffer[:frame_size])
        checksum = frame[3] ^ frame[4]
        for byte in frame[5:-1]:
            checksum ^= byte
        if checksum != frame[-1]:
            raise RuntimeError("Ответ Betaflight имеет неверную контрольную сумму.")
        code = frame[4]
        if frame[1:3] == b"M!":
            raise RuntimeError(f"Betaflight отклонил MSP-команду {code}.")
        if code != expected_code:
            del buffer[:frame_size]
            continue
        return frame[5:-1]
    raise TimeoutError(f"Нет ответа Betaflight на MSP-команду {expected_code}.")


def send_v1(port, code, payload=b""):
    """Отправить MSPv1-команду и вернуть данные подтверждения."""
    body = bytes((len(payload), code)) + payload
    checksum = 0
    for byte in body:
        checksum ^= byte
    port.write(b"$M<" + body + bytes((checksum,)))
    port.flush()
    return read_v1_frame(port, code)


def check_same_board():
    """Проверить USB-серийный путь до платы и наличие USB-питания без LiPo."""
    candidates = glob.glob("/dev/serial/by-id/usb-Betaflight*" + EXPECTED_PORT_ID + "*-if00")
    if len(candidates) != 1:
        raise RuntimeError(f"Ожидался один USB-порт TBF81; найдено: {len(candidates)}.")
    return candidates[0]


def main():
    """Проверить плату, затем запросить ROM DFU через MSP_REBOOT mode=1."""
    device = check_same_board()
    port = serial.Serial(port=None, baudrate=115200, timeout=0.1, write_timeout=1)
    port.dtr = False
    port.rts = False
    port.exclusive = True
    port.port = device
    try:
        port.open()
        variant = send_v1(port, 2)
        name = send_v1(port, 10)
        battery = send_v1(port, 130)
        if variant != b"BTFL":
            raise RuntimeError(f"Ожидался Betaflight BTFL; получено {variant!r}.")
        print(f"[Цель] FC_VARIANT={variant.decode('ascii')}; имя={name.decode('ascii', 'replace')}; USB={device}")
        if len(battery) < 2:
            raise RuntimeError("Не удалось прочитать напряжение аккумулятора; переход в DFU отменён.")
        voltage = int.from_bytes(battery[-2:], "little") / 100
        print(f"[Питание] MAVLink-independent MSP battery voltage={voltage:.2f} V")
        if voltage > 1.0:
            raise RuntimeError("По телеметрии подключён аккумулятор; переход в DFU отменён.")
        print("[DFU] Отправляю только MSP_REBOOT mode=1 (STM32 ROM DFU); запись и стирание не выполняются.")
        try:
            ack = send_v1(port, 68, b"\x01")
            print(f"[DFU] Ответ Betaflight на MSP_REBOOT: {ack.hex(' ')}")
        except (serial.SerialException, TimeoutError) as error:
            print(f"[DFU] USB закрылся во время перехода; проверяю ROM DFU: {error}")
    finally:
        port.close()

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        vendor_file = EXPECTED_USB_PATH + "/idVendor"
        product_file = EXPECTED_USB_PATH + "/idProduct"
        try:
            vendor = open(vendor_file, encoding="ascii").read().strip().lower()
            product = open(product_file, encoding="ascii").read().strip().lower()
        except OSError:
            time.sleep(0.2)
            continue
        if (vendor, product) == ("0483", "df11"):
            print(f"[ГОТОВО] Эта плата появилась в системном DFU на USB-порту {EXPECTED_USB_PATH}.")
            return
        time.sleep(0.2)
    raise RuntimeError("Контроллер не появился как STM32 DFU 0483:df11; повторный сброс автоматически не делаю.")


if __name__ == "__main__":
    main()
