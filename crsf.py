"""Пассивное чтение кадров CRSF: только распаковка каналов, без передачи команд."""


# Длина полного кадра CRSF ограничена спецификацией 64 байтами.
MAX_FRAME_SIZE = 64
RC_CHANNELS_PACKED = 0x16


def crc8(data: bytes) -> int:
    """Вычисляет контрольную сумму CRSF по типу и содержимому кадра."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0xD5) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def unpack_channels(payload: bytes) -> tuple:
    """Распаковывает 16 каналов по 11 бит; дополнительные поля игнорируются."""
    if len(payload) < 22:
        raise ValueError("Кадр каналов CRSF слишком короткий")
    bits = int.from_bytes(payload[:22], "little")
    return tuple((bits >> (index * 11)) & 0x7FF for index in range(16))


class FrameParser:
    """Собирает входящие байты в проверенные кадры каналов CRSF."""

    def __init__(self):
        """Создаёт пустой буфер частичного кадра."""
        self.buffer = bytearray()

    def clear(self) -> None:
        """Отбрасывает частичный кадр после потери потока."""
        self.buffer.clear()

    def feed(self, chunk: bytes) -> list:
        """Возвращает только пакеты каналов с корректной длиной и CRC."""
        self.buffer.extend(chunk)
        channels = []
        while len(self.buffer) >= 2:
            length = self.buffer[1]
            if length < 2 or length + 2 > MAX_FRAME_SIZE:
                del self.buffer[0]
                continue
            frame_size = length + 2
            if len(self.buffer) < frame_size:
                break
            frame = bytes(self.buffer[:frame_size])
            if crc8(frame[2:-1]) != frame[-1]:
                del self.buffer[0]
                continue
            del self.buffer[:frame_size]
            if frame[2] == RC_CHANNELS_PACKED and len(frame[3:-1]) >= 22:
                channels.append(unpack_channels(frame[3:-1]))
        return channels
