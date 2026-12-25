"""Компактный бинарный UDP-протокол управления и телеметрии (версия 1).

Особенности:
- фиксированный компактный формат без тяжёлой сериализации (экономия трафика LTE);
- проверка сигнатуры, версии, типа, диапазонов значений и контрольной суммы CRC32;
- счётчик последовательности (SequenceTracker) для оценки потерь и устаревших пакетов;
- перевод нормализованных осей в микросекунды RC (1000..2000).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import struct
import time
from typing import Any
import zlib

# Сигнатура и версия протокола.
MAGIC = b"AV"
PROTOCOL_VERSION = 1

# Типы UDP-пакетов.
MSG_CONTROL = 1
MSG_TELEMETRY = 2
MSG_PING = 3
MSG_PONG = 4
MSG_SERVICE_REQ = 5
MSG_SERVICE_RESP = 6

# Коды сервисных команд (окно ТЕСТ / стендовая диагностика / бортовые службы).
SVC_CMD_DIAG_SENSORS = 1    # Запрос диагностики датчиков полётника и БК.
SVC_CMD_MOTOR_TEST = 2      # Ограниченный тест одного мотора (arg1=1..4, arg2=газ%, arg3=0.1*сек).
SVC_CMD_MOTOR_STOP = 3      # Экстренная остановка моторного теста.
SVC_CMD_VIDEO_CTRL = 4      # Управление видеопотоком на БК (arg1=профиль, arg2=test_pattern).
SVC_CMD_ESP_LED = 5         # Управление светофором ESP32 (arg1=цвет/режим, arg2=сек, arg3=Гц).
VALID_SVC_CMDS = (
    SVC_CMD_DIAG_SENSORS,
    SVC_CMD_MOTOR_TEST,
    SVC_CMD_MOTOR_STOP,
    SVC_CMD_VIDEO_CTRL,
    SVC_CMD_ESP_LED,
)

# Коды профилей видеопотока для SVC_CMD_VIDEO_CTRL.
SVC_VIDEO_OFF = 0
SVC_VIDEO_PPP = 1
SVC_VIDEO_LTE = 2
SVC_VIDEO_HD = 3
SVC_VIDEO_STATUS = 255
SVC_VIDEO_CODE_TO_NAME = {
    SVC_VIDEO_OFF: "off",
    SVC_VIDEO_PPP: "ppp",
    SVC_VIDEO_LTE: "lte",
    SVC_VIDEO_HD: "hd",
}
SVC_VIDEO_NAME_TO_CODE = {name: code for code, name in SVC_VIDEO_CODE_TO_NAME.items()}

# Коды цветов и режимов светофора ESP32 для SVC_CMD_ESP_LED.
SVC_LED_OFF = 0
SVC_LED_GREEN = 1
SVC_LED_YELLOW = 2
SVC_LED_BLUE = 3
SVC_LED_RED = 4
SVC_LED_TEST = 5
SVC_LED_CODE_TO_NAME = {
    SVC_LED_OFF: "off",
    SVC_LED_GREEN: "green",
    SVC_LED_YELLOW: "yellow",
    SVC_LED_BLUE: "blue",
    SVC_LED_RED: "red",
    SVC_LED_TEST: "test",
}
SVC_LED_NAME_TO_CODE = {name: code for code, name in SVC_LED_CODE_TO_NAME.items()}
SVC_LED_DEFAULT_SEC = 3
SVC_LED_MAX_SEC = 30
SVC_LED_DEFAULT_HZ = 2
SVC_LED_MAX_HZ = 10

# Коды статуса сервисного ответа.
SVC_STATUS_OK = 0
SVC_STATUS_WARN = 1
SVC_STATUS_ERR = 2

# Жёсткие пределы для моторного теста на уровне протокола.
SVC_MOTOR_MAX_PCT = 15
SVC_MOTOR_MIN_DSEC = 5      # 0.5 с
SVC_MOTOR_MAX_DSEC = 30     # 3.0 с
SVC_MAX_JSON_BYTES = 960

# Идентификаторы источников ввода на ПК.
SOURCE_UNKNOWN = 0
SOURCE_KEYBOARD = 1
SOURCE_GAMEPAD = 2
SOURCE_RC_USB = 3

SOURCE_NAMES = {
    SOURCE_UNKNOWN: "unknown",
    SOURCE_KEYBOARD: "keyboard",
    SOURCE_GAMEPAD: "gamepad",
    SOURCE_RC_USB: "rc_usb",
}

SOURCE_IDS = {name: code for code, name in SOURCE_NAMES.items() if code != SOURCE_UNKNOWN}

# Коды полётных режимов для компактной передачи по UDP (соответствуют ArduCopter).
MODE_STABILIZE = 0
MODE_ALT_HOLD = 2
MODE_LAND = 9
MODE_GUIDED_NOGPS = 20

MODE_NAMES = {
    MODE_STABILIZE: "STABILIZE",
    MODE_ALT_HOLD: "ALT_HOLD",
    MODE_LAND: "LAND",
    MODE_GUIDED_NOGPS: "GUIDED_NOGPS",
}

# Битовые флаги пакета управления.
CTRL_FLAG_DEADMAN = 1 << 0    # Оператор/агент подтверждает активность управления.
CTRL_FLAG_ARM_REQ = 1 << 1    # Запрос ARM (после проверок безопасности).
CTRL_FLAG_DISARM_REQ = 1 << 2 # Запрос DISARM.
CTRL_FLAG_ESTOP = 1 << 3      # Аварийный сброс управления / нейтраль.

# Битовые флаги пакета телеметрии.
TLM_FLAG_ARMED = 1 << 0       # Полётник находится в состоянии ARM.
TLM_FLAG_WATCHDOG = 1 << 1    # На БК сработал watchdog (нет свежих команд).
TLM_FLAG_FC_OK = 1 << 2       # Связь БК ↔ полётник жива.
TLM_FLAG_VIDEO_OK = 1 << 3    # Видеопоток запущен и отдаёт кадры.

# Заголовок: magic(2s), version(B), msg_type(B).
_HEADER_STRUCT = struct.Struct("<2sBB")
# Тело управления: seq(I), ts_ms(I), roll(h), pitch(h), yaw(h), thr(H), mode(B), src(B), flags(B).
_CTRL_BODY_STRUCT = struct.Struct("<IIhhhHBBB")
# Тело телеметрии: seq(I), echo_seq(I), echo_ts_ms(I), uptime_ms(I),
# batt_mv(H), batt_ca(h), roll_cd(h), pitch_cd(h), yaw_cd(H), alt_cm(i),
# mode(B), flags(B), opi_temp_c10(h), rx_age_ms(H), rx_loss_pct(B).
_TLM_BODY_STRUCT = struct.Struct("<IIIIHhhhHiBBhHB")
# Тело ping/pong: seq(I), ts_ms(I).
_PING_BODY_STRUCT = struct.Struct("<II")
# Тело сервисного запроса: seq(I), ts_ms(I), cmd(B), arg1(B), arg2(B), arg3(B).
_SVC_REQ_STRUCT = struct.Struct("<IIBBBB")
# Заголовок тела сервисного ответа: seq(I), req_seq(I), cmd(B), status(B), payload_len(H).
_SVC_RESP_HDR_STRUCT = struct.Struct("<IIBBH")
# Контрольная сумма CRC32 в конце пакета.
_CRC_STRUCT = struct.Struct("<I")

# Границы преобразования осей.
AXIS_INT_MAX = 10000
THR_INT_MAX = 10000
RC_MIN_US = 1000
RC_MID_US = 1500
RC_MAX_US = 2000

# Ограничения полей для защиты от битых пакетов.
MAX_UINT32 = 0xFFFFFFFF
MAX_UINT16 = 0xFFFF
MAX_INT16 = 32767
MIN_INT16 = -32768
MAX_INT32 = 2147483647
MIN_INT32 = -2147483648


class ProtocolError(ValueError):
    """Ошибка формата, диапазона или контрольной суммы пакета."""


def _check_uint(value: int, maximum: int, name: str) -> int:
    """Проверяет целочисленное беззнаковое значение в диапазоне [0, maximum]."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"Поле {name} должно быть целым числом")
    if value < 0 or value > maximum:
        raise ProtocolError(f"Поле {name}={value} вне диапазона [0, {maximum}]")
    return value


def _check_int(value: int, minimum: int, maximum: int, name: str) -> int:
    """Проверяет знаковое целое значение в диапазоне [minimum, maximum]."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"Поле {name} должно быть целым числом")
    if value < minimum or value > maximum:
        raise ProtocolError(f"Поле {name}={value} вне диапазона [{minimum}, {maximum}]")
    return value


def _check_float_range(value: float, minimum: float, maximum: float, name: str) -> float:
    """Проверяет конечное вещественное число в заданном диапазоне."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError(f"Поле {name} должно быть числом")
    fval = float(value)
    if not math.isfinite(fval):
        raise ProtocolError(f"Поле {name} не должно быть NaN или Inf")
    if fval < minimum or fval > maximum:
        raise ProtocolError(f"Поле {name}={fval} вне диапазона [{minimum}, {maximum}]")
    return fval


def _append_crc(payload: bytes) -> bytes:
    """Добавляет CRC32 (little-endian) в конец пакета."""
    crc = zlib.crc32(payload) & MAX_UINT32
    return payload + _CRC_STRUCT.pack(crc)


def _verify_and_strip_header(data: bytes) -> tuple[int, bytes]:
    """Проверяет CRC32, сигнатуру и версию, возвращает (msg_type, body)."""
    min_len = _HEADER_STRUCT.size + _CRC_STRUCT.size
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < min_len:
        raise ProtocolError("Пакет слишком короткий или имеет неверный тип")
    raw = bytes(data)
    payload = raw[:-_CRC_STRUCT.size]
    (expected_crc,) = _CRC_STRUCT.unpack(raw[-_CRC_STRUCT.size:])
    actual_crc = zlib.crc32(payload) & MAX_UINT32
    if actual_crc != expected_crc:
        raise ProtocolError("Несовпадение CRC32")
    magic, version, msg_type = _HEADER_STRUCT.unpack(payload[:_HEADER_STRUCT.size])
    if magic != MAGIC:
        raise ProtocolError(f"Неверная сигнатура пакета: {magic!r}")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Неподдерживаемая версия протокола: {version}")
    return msg_type, payload[_HEADER_STRUCT.size:]


def norm_axis_to_rc(value: float) -> int:
    """Переводит нормализованную ось [-1.0, +1.0] в микросекунды RC [1000, 2000]."""
    val = _check_float_range(value, -1.0, 1.0, "axis")
    return int(round(RC_MID_US + val * 500.0))


def norm_throttle_to_rc(value: float) -> int:
    """Переводит нормализованный газ [0.0, 1.0] в микросекунды RC [1000, 2000]."""
    val = _check_float_range(value, 0.0, 1.0, "throttle")
    return int(round(RC_MIN_US + val * 1000.0))


def seq_is_newer(seq: int, last_seq: int) -> bool:
    """Сравнивает uint32-номера пакетов с учётом переполнения (wrap-around)."""
    diff = (seq - last_seq) & MAX_UINT32
    return 0 < diff < (1 << 31)


@dataclass(frozen=True)
class ControlPacket:
    """Пакет управления от ПК к бортовому компьютеру (OPi5)."""

    seq: int            # Порядковый номер пакета (uint32).
    ts_mono_ms: int     # Монотонное время отправки в мс (uint32).
    roll: float         # Крен [-1.0, +1.0].
    pitch: float        # Тангаж [-1.0, +1.0].
    yaw: float          # Рыскание [-1.0, +1.0].
    throttle: float     # Газ [0.0, 1.0].
    mode_id: int = MODE_STABILIZE  # Код режима ArduCopter.
    source_id: int = SOURCE_KEYBOARD  # Код источника ввода.
    flags: int = CTRL_FLAG_DEADMAN    # Битовые флаги CTRL_FLAG_*.

    def validate(self) -> None:
        """Проверяет корректность всех полей пакета управления."""
        _check_uint(self.seq, MAX_UINT32, "seq")
        _check_uint(self.ts_mono_ms, MAX_UINT32, "ts_mono_ms")
        _check_float_range(self.roll, -1.0, 1.0, "roll")
        _check_float_range(self.pitch, -1.0, 1.0, "pitch")
        _check_float_range(self.yaw, -1.0, 1.0, "yaw")
        _check_float_range(self.throttle, 0.0, 1.0, "throttle")
        _check_uint(self.mode_id, 255, "mode_id")
        if self.source_id not in SOURCE_NAMES:
            raise ProtocolError(f"Неизвестный source_id={self.source_id}")
        _check_uint(self.flags, 255, "flags")

    def to_bytes(self) -> bytes:
        """Сериализует пакет управления в компактные байты с CRC32."""
        self.validate()
        header = _HEADER_STRUCT.pack(MAGIC, PROTOCOL_VERSION, MSG_CONTROL)
        body = _CTRL_BODY_STRUCT.pack(
            self.seq,
            self.ts_mono_ms,
            int(round(self.roll * AXIS_INT_MAX)),
            int(round(self.pitch * AXIS_INT_MAX)),
            int(round(self.yaw * AXIS_INT_MAX)),
            int(round(self.throttle * THR_INT_MAX)),
            self.mode_id,
            self.source_id,
            self.flags,
        )
        return _append_crc(header + body)

    @classmethod
    def from_bytes(cls, data: bytes) -> "ControlPacket":
        """Разбирает байты и возвращает проверенный ControlPacket."""
        msg_type, body = _verify_and_strip_header(data)
        if msg_type != MSG_CONTROL:
            raise ProtocolError(f"Ожидался MSG_CONTROL, получен тип {msg_type}")
        if len(body) != _CTRL_BODY_STRUCT.size:
            raise ProtocolError(f"Неверная длина ControlPacket: {len(body)}")
        seq, ts_ms, roll_i, pitch_i, yaw_i, thr_i, mode_id, src_id, flags = _CTRL_BODY_STRUCT.unpack(body)
        if abs(roll_i) > AXIS_INT_MAX or abs(pitch_i) > AXIS_INT_MAX or abs(yaw_i) > AXIS_INT_MAX:
            raise ProtocolError("Значение оси вне допустимого диапазона")
        if thr_i > THR_INT_MAX:
            raise ProtocolError("Значение газа вне допустимого диапазона")
        pkt = cls(
            seq=seq,
            ts_mono_ms=ts_ms,
            roll=roll_i / AXIS_INT_MAX,
            pitch=pitch_i / AXIS_INT_MAX,
            yaw=yaw_i / AXIS_INT_MAX,
            throttle=thr_i / THR_INT_MAX,
            mode_id=mode_id,
            source_id=src_id,
            flags=flags,
        )
        pkt.validate()
        return pkt

    def to_rc_channels(self) -> tuple[int, int, int, int]:
        """Возвращает кортеж (ch1_roll, ch2_pitch, ch3_throttle, ch4_yaw) в мкс."""
        return (
            norm_axis_to_rc(self.roll),
            norm_axis_to_rc(self.pitch),
            norm_throttle_to_rc(self.throttle),
            norm_axis_to_rc(self.yaw),
        )


@dataclass(frozen=True)
class TelemetryPacket:
    """Пакет телеметрии от бортового компьютера (OPi5) к ПК пилота."""

    seq: int            # Порядковый номер телеметрии (uint32).
    echo_seq: int       # Последний принятый seq управления (для диагностики).
    echo_ts_ms: int     # Метка ts_mono_ms последнего пакета управления (для RTT).
    uptime_ms: int      # Время работы бортового агента в мс.
    batt_mv: int        # Напряжение АКБ в милливольтах.
    batt_ca: int        # Ток АКБ в сантиамперах (100 = 1.00 А).
    roll_cd: int        # Крен в сантиградусах (100 = 1.00°).
    pitch_cd: int       # Тангаж в сантиградусах.
    yaw_cd: int         # Курс [0..35999] в сантиградусах.
    alt_cm: int         # Относительная высота в сантиметрах.
    mode_id: int        # Текущий режим полётника.
    flags: int          # Битовые флаги TLM_FLAG_*.
    opi_temp_c10: int   # Температура OPi5 в десятых долях градуса (355 = 35.5 °C).
    rx_age_ms: int      # Возраст последней принятой команды управления в мс.
    rx_loss_pct: int    # Оценка потерь входящих команд на борту в процентах [0..100].

    def validate(self) -> None:
        """Проверяет допустимость всех полей пакета телеметрии."""
        _check_uint(self.seq, MAX_UINT32, "seq")
        _check_uint(self.echo_seq, MAX_UINT32, "echo_seq")
        _check_uint(self.echo_ts_ms, MAX_UINT32, "echo_ts_ms")
        _check_uint(self.uptime_ms, MAX_UINT32, "uptime_ms")
        _check_uint(self.batt_mv, MAX_UINT16, "batt_mv")
        _check_int(self.batt_ca, MIN_INT16, MAX_INT16, "batt_ca")
        _check_int(self.roll_cd, -18000, 18000, "roll_cd")
        _check_int(self.pitch_cd, -18000, 18000, "pitch_cd")
        _check_uint(self.yaw_cd, 36000, "yaw_cd")
        _check_int(self.alt_cm, MIN_INT32, MAX_INT32, "alt_cm")
        _check_uint(self.mode_id, 255, "mode_id")
        _check_uint(self.flags, 255, "flags")
        _check_int(self.opi_temp_c10, -500, 1500, "opi_temp_c10")
        _check_uint(self.rx_age_ms, MAX_UINT16, "rx_age_ms")
        _check_uint(self.rx_loss_pct, 100, "rx_loss_pct")

    def to_bytes(self) -> bytes:
        """Сериализует пакет телеметрии в компактные байты с CRC32."""
        self.validate()
        header = _HEADER_STRUCT.pack(MAGIC, PROTOCOL_VERSION, MSG_TELEMETRY)
        body = _TLM_BODY_STRUCT.pack(
            self.seq,
            self.echo_seq,
            self.echo_ts_ms,
            self.uptime_ms,
            self.batt_mv,
            self.batt_ca,
            self.roll_cd,
            self.pitch_cd,
            self.yaw_cd,
            self.alt_cm,
            self.mode_id,
            self.flags,
            self.opi_temp_c10,
            self.rx_age_ms,
            self.rx_loss_pct,
        )
        return _append_crc(header + body)

    @classmethod
    def from_bytes(cls, data: bytes) -> "TelemetryPacket":
        """Разбирает байты и возвращает проверенный TelemetryPacket."""
        msg_type, body = _verify_and_strip_header(data)
        if msg_type != MSG_TELEMETRY:
            raise ProtocolError(f"Ожидался MSG_TELEMETRY, получен тип {msg_type}")
        if len(body) != _TLM_BODY_STRUCT.size:
            raise ProtocolError(f"Неверная длина TelemetryPacket: {len(body)}")
        pkt = cls(*_TLM_BODY_STRUCT.unpack(body))
        pkt.validate()
        return pkt


@dataclass(frozen=True)
class PingPacket:
    """Короткий служебный пакет проверки задержки (PING / PONG)."""

    seq: int        # Порядковый номер зонда (uint32).
    ts_mono_ms: int # Метка времени отправителя в мс (uint32).
    is_pong: bool = False  # False = PING, True = PONG.

    def to_bytes(self) -> bytes:
        """Сериализует PING или PONG пакет."""
        _check_uint(self.seq, MAX_UINT32, "seq")
        _check_uint(self.ts_mono_ms, MAX_UINT32, "ts_mono_ms")
        msg_type = MSG_PONG if self.is_pong else MSG_PING
        return _append_crc(_HEADER_STRUCT.pack(MAGIC, PROTOCOL_VERSION, msg_type) + _PING_BODY_STRUCT.pack(self.seq, self.ts_mono_ms))

    @classmethod
    def from_bytes(cls, data: bytes) -> "PingPacket":
        """Разбирает PING или PONG пакет."""
        msg_type, body = _verify_and_strip_header(data)
        if msg_type not in (MSG_PING, MSG_PONG):
            raise ProtocolError(f"Ожидался PING/PONG, получен тип {msg_type}")
        if len(body) != _PING_BODY_STRUCT.size:
            raise ProtocolError(f"Неверная длина PingPacket: {len(body)}")
        seq, ts_ms = _PING_BODY_STRUCT.unpack(body)
        return cls(seq=seq, ts_mono_ms=ts_ms, is_pong=(msg_type == MSG_PONG))


@dataclass(frozen=True)
class ServiceReqPacket:
    """Компактный пакет сервисной команды (диагностика / тест мотора)."""

    seq: int        # Порядковый номер запроса (uint32).
    ts_mono_ms: int # Метка времени отправителя в мс (uint32).
    cmd: int        # Код команды SVC_CMD_*.
    arg1: int = 0   # Для MOTOR_TEST: номер мотора 1..4.
    arg2: int = 0   # Для MOTOR_TEST: мощность % 1..15.
    arg3: int = 0   # Для MOTOR_TEST: длительность в 0.1 с (5..30).

    def validate(self) -> None:
        """Проверяет допустимость команды и жёстких безопасных пределов."""
        _check_uint(self.seq, MAX_UINT32, "seq")
        _check_uint(self.ts_mono_ms, MAX_UINT32, "ts_mono_ms")
        if self.cmd not in VALID_SVC_CMDS:
            raise ProtocolError(f"Неизвестный cmd={self.cmd}")
        _check_uint(self.arg1, 255, "arg1")
        _check_uint(self.arg2, 255, "arg2")
        _check_uint(self.arg3, 255, "arg3")
        if self.cmd == SVC_CMD_MOTOR_TEST:
            if not (1 <= self.arg1 <= 4):
                raise ProtocolError(f"Номер мотора arg1={self.arg1} вне [1..4]")
            if not (1 <= self.arg2 <= SVC_MOTOR_MAX_PCT):
                raise ProtocolError(f"Газ мотора arg2={self.arg2}% вне [1..{SVC_MOTOR_MAX_PCT}]")
            if not (SVC_MOTOR_MIN_DSEC <= self.arg3 <= SVC_MOTOR_MAX_DSEC):
                raise ProtocolError(
                    f"Время теста arg3={self.arg3} дс вне [{SVC_MOTOR_MIN_DSEC}..{SVC_MOTOR_MAX_DSEC}]"
                )
        elif self.cmd == SVC_CMD_VIDEO_CTRL:
            if self.arg1 not in SVC_VIDEO_CODE_TO_NAME and self.arg1 != SVC_VIDEO_STATUS:
                raise ProtocolError(f"Неизвестный код видеопрофиля arg1={self.arg1}")
            if self.arg2 not in (0, 1):
                raise ProtocolError(f"Неверный флаг test_pattern arg2={self.arg2}")
        elif self.cmd == SVC_CMD_ESP_LED:
            if self.arg1 not in SVC_LED_CODE_TO_NAME:
                raise ProtocolError(f"Неизвестный код светофора arg1={self.arg1}")
            if self.arg2 > SVC_LED_MAX_SEC:
                raise ProtocolError(f"Длительность светофора arg2={self.arg2} > {SVC_LED_MAX_SEC}")
            if self.arg3 > SVC_LED_MAX_HZ:
                raise ProtocolError(f"Частота светофора arg3={self.arg3} > {SVC_LED_MAX_HZ}")

    def to_bytes(self) -> bytes:
        """Сериализует сервисный запрос в байты с CRC32."""
        self.validate()
        header = _HEADER_STRUCT.pack(MAGIC, PROTOCOL_VERSION, MSG_SERVICE_REQ)
        body = _SVC_REQ_STRUCT.pack(self.seq, self.ts_mono_ms, self.cmd, self.arg1, self.arg2, self.arg3)
        return _append_crc(header + body)

    @classmethod
    def from_bytes(cls, data: bytes) -> "ServiceReqPacket":
        """Разбирает и проверяет ServiceReqPacket."""
        msg_type, body = _verify_and_strip_header(data)
        if msg_type != MSG_SERVICE_REQ:
            raise ProtocolError(f"Ожидался MSG_SERVICE_REQ, получен тип {msg_type}")
        if len(body) != _SVC_REQ_STRUCT.size:
            raise ProtocolError(f"Неверная длина ServiceReqPacket: {len(body)}")
        pkt = cls(*_SVC_REQ_STRUCT.unpack(body))
        pkt.validate()
        return pkt


@dataclass(frozen=True)
class ServiceRespPacket:
    """Ответ бортового агента с JSON-результатом диагностики или теста мотора."""

    seq: int            # Порядковый номер ответа (uint32).
    req_seq: int        # Повтор seq исходного ServiceReqPacket.
    cmd: int            # Код команды SVC_CMD_*.
    status: int         # Статус: SVC_STATUS_OK / WARN / ERR.
    data: dict[str, Any]  # Компактные поля результата.

    def validate(self) -> bytes:
        """Проверяет поля и возвращает сериализованный UTF-8 JSON полезной нагрузки."""
        _check_uint(self.seq, MAX_UINT32, "seq")
        _check_uint(self.req_seq, MAX_UINT32, "req_seq")
        if self.cmd not in VALID_SVC_CMDS:
            raise ProtocolError(f"Неизвестный cmd={self.cmd}")
        if self.status not in (SVC_STATUS_OK, SVC_STATUS_WARN, SVC_STATUS_ERR):
            raise ProtocolError(f"Неизвестный status={self.status}")
        if not isinstance(self.data, dict):
            raise ProtocolError("Поле data должно быть словарём")
        encoded = json.dumps(self.data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > SVC_MAX_JSON_BYTES:
            raise ProtocolError(f"Слишком длинный сервисный ответ: {len(encoded)} > {SVC_MAX_JSON_BYTES}")
        return encoded

    def to_bytes(self) -> bytes:
        """Сериализует сервисный ответ в компактную UDP-датаграмму с CRC32."""
        encoded = self.validate()
        header = _HEADER_STRUCT.pack(MAGIC, PROTOCOL_VERSION, MSG_SERVICE_RESP)
        sub_hdr = _SVC_RESP_HDR_STRUCT.pack(self.seq, self.req_seq, self.cmd, self.status, len(encoded))
        return _append_crc(header + sub_hdr + encoded)

    @classmethod
    def from_bytes(cls, data: bytes) -> "ServiceRespPacket":
        """Разбирает и проверяет ServiceRespPacket."""
        msg_type, body = _verify_and_strip_header(data)
        if msg_type != MSG_SERVICE_RESP:
            raise ProtocolError(f"Ожидался MSG_SERVICE_RESP, получен тип {msg_type}")
        if len(body) < _SVC_RESP_HDR_STRUCT.size:
            raise ProtocolError("Слишком короткий ServiceRespPacket")
        seq, req_seq, cmd, status, payload_len = _SVC_RESP_HDR_STRUCT.unpack(body[:_SVC_RESP_HDR_STRUCT.size])
        raw_json = body[_SVC_RESP_HDR_STRUCT.size:]
        if payload_len > SVC_MAX_JSON_BYTES or len(raw_json) != payload_len:
            raise ProtocolError("Некорректная длина JSON в ServiceRespPacket")
        try:
            decoded = json.loads(raw_json.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError(f"Битый JSON в ServiceRespPacket: {exc}") from exc
        if not isinstance(decoded, dict):
            raise ProtocolError("JSON сервисного ответа должен быть объектом")
        pkt = cls(seq=seq, req_seq=req_seq, cmd=cmd, status=status, data=decoded)
        pkt.validate()
        return pkt


def decode_packet(
    data: bytes,
) -> ControlPacket | TelemetryPacket | PingPacket | ServiceReqPacket | ServiceRespPacket:
    """Определяет тип UDP-пакета и возвращает соответствующий объект."""
    msg_type, _ = _verify_and_strip_header(data)
    if msg_type == MSG_CONTROL:
        return ControlPacket.from_bytes(data)
    if msg_type == MSG_TELEMETRY:
        return TelemetryPacket.from_bytes(data)
    if msg_type in (MSG_PING, MSG_PONG):
        return PingPacket.from_bytes(data)
    if msg_type == MSG_SERVICE_REQ:
        return ServiceReqPacket.from_bytes(data)
    if msg_type == MSG_SERVICE_RESP:
        return ServiceRespPacket.from_bytes(data)
    raise ProtocolError(f"Неизвестный тип пакета: {msg_type}")


class SequenceTracker:
    """Отслеживает принятые, потерянные и устаревшие пакеты по seq с безопасным рестартом."""

    def __init__(self) -> None:
        # Последний принятый свежий номер пакета.
        self.last_seq: int | None = None
        # Число принятых свежих пакетов в текущей сессии.
        self.received: int = 0
        # Оценка числа потерянных пакетов в текущей сессии.
        self.lost: int = 0
        # Число дубликатов или опоздавших (out-of-order) пакетов.
        self.dropped_old: int = 0
        # Число переподключений (автосбросов при перезапуске удалённого процесса).
        self.resets: int = 0
        # Время последнего принятого свежего пакета (monotonic).
        self.last_accept_time: float | None = None
        # Счётчик подтверждений новой сессии с малым seq.
        self._restart_streak: int = 0
        self._restart_last_seq: int | None = None

    def reset_session(self, seq: int, now: float | None = None) -> None:
        """Сбрасывает счётчики при подтверждённом перезапуске удалённой стороны."""
        _check_uint(seq, MAX_UINT32, "seq")
        self.last_seq = seq
        self.received = 1
        self.lost = 0
        self.resets += 1
        self.last_accept_time = time.monotonic() if now is None else now
        self._restart_streak = 0
        self._restart_last_seq = None

    def update(self, seq: int) -> bool:
        """Регистрирует seq. Возвращает True, если пакет свежий и принят."""
        _check_uint(seq, MAX_UINT32, "seq")
        if self.last_seq is None:
            self.last_seq = seq
            self.received = 1
            self.last_accept_time = time.monotonic()
            self._restart_streak = 0
            self._restart_last_seq = None
            return True
        if seq_is_newer(seq, self.last_seq):
            gap = ((seq - self.last_seq) & MAX_UINT32) - 1
            if gap > 0:
                self.lost += gap
            self.last_seq = seq
            self.received += 1
            self.last_accept_time = time.monotonic()
            self._restart_streak = 0
            self._restart_last_seq = None
            return True
        self.dropped_old += 1
        return False

    def update_resync(
        self,
        seq: int,
        *,
        now: float | None = None,
        allow_restart: bool = True,
        max_restart_seq: int = 50,
        min_streak: int = 2,
    ) -> tuple[bool, bool]:
        """Принимает свежий пакет или переподключает новую сессию по серии малых seq.

        Возвращает `(accepted, reset_happened)`: при серии минимум из `min_streak`
        возрастающих пакетов с `1 <= seq <= max_restart_seq` (и разрешении `allow_restart`)
        трекер безопасно сбрасывается и принимает новую сессию без потери защиты от
        одиночных запоздавших UDP-пакетов.
        """
        _check_uint(seq, MAX_UINT32, "seq")
        cur = time.monotonic() if now is None else now
        if self.last_seq is None or seq_is_newer(seq, self.last_seq):
            accepted = self.update(seq)
            self.last_accept_time = cur
            return accepted, False

        if not allow_restart or seq == 0 or seq > max_restart_seq:
            self._restart_streak = 0
            self._restart_last_seq = None
            self.dropped_old += 1
            return False, False

        if self._restart_last_seq is None or seq < self._restart_last_seq:
            self._restart_streak = 1
            self._restart_last_seq = seq
        elif seq > self._restart_last_seq:
            self._restart_streak += 1
            self._restart_last_seq = seq

        if self._restart_streak >= max(1, min_streak):
            self.reset_session(seq, now=cur)
            return True, True

        self.dropped_old += 1
        return False, False

    def loss_percent(self) -> int:
        """Возвращает оценку потерь в целых процентах [0..100]."""
        total = self.received + self.lost
        if total <= 0:
            return 0
        pct = int(round((self.lost * 100.0) / total))
        return max(0, min(100, pct))
