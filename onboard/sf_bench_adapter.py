"""Подготовленный адаптер последовательного MAVLink для стенда; без CLI.

Открывается только явным вызовом. Модуль сам не запускает транзакции и не
меняет полётник при импорте. Использовать после отдельной проверки стенда.
"""

import math
import os
import time
import serial
from pymavlink.dialects.v20 import ardupilotmega as mavlink

# Разрешён только проверяемый профиль SF и обратный возврат его значений.
ALLOWED = {'RC_OPTIONS': (32, 34), 'FLTMODE_GCSBLOCK': (0, 16777215),
           'FLTMODE1': (0, 4), 'FLTMODE_CH': (0, 6)}
# Типы прочитаны у полётника; допустимы только для этого профиля и снимка.
PARAM_TYPES = {'RC_OPTIONS': mavlink.MAV_PARAM_TYPE_INT32,
               'FLTMODE_GCSBLOCK': mavlink.MAV_PARAM_TYPE_INT32,
               'FLTMODE1': mavlink.MAV_PARAM_TYPE_INT8,
               'FLTMODE_CH': mavlink.MAV_PARAM_TYPE_INT8}


class BenchAdapter:
    """Чтение и запись параметров с защитой и синхронным журналом."""
    def __init__(self, port, audit, *, target=(1, 1), baud=115200, timeout=3, model_only=False):
        if not port.startswith('/dev/') or not 0 < timeout <= 10:
            raise ValueError('неверный порт или таймаут')
        self.target = target
        self.timeout = timeout
        self.audit = audit
        # Пока запоздавший идентичный PARAM_VALUE неотличим от ответа на запрос,
        # запись разрешена исключительно для явно выбранного PTY модели.
        if model_only and not os.path.realpath(port).startswith('/dev/pts/'):
            raise ValueError('режим модели допускает только псевдотерминал')
        self.model_only = model_only
        self.serial = serial.Serial(port, baudrate=baud, timeout=0.05, write_timeout=1, exclusive=True)
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True
        self.mav = mavlink.MAVLink(self.serial, srcSystem=249, srcComponent=190)
        self.queue = []

    def close(self):
        """Освободить порт и завершить работу адаптера."""
        self.serial.close()

    def _flush(self):
        """Удалить накопленные ответы перед новым запросом."""
        self.queue.clear()
        self.serial.reset_input_buffer()
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True

    def _next(self, deadline):
        """Читать пакеты целевого устройства до конечного времени."""
        while time.monotonic() < deadline:
            if self.queue:
                msg = self.queue.pop(0)
                if (msg.get_srcSystem(), msg.get_srcComponent()) == self.target:
                    return msg
                continue
            data = self.serial.read(min(self.serial.in_waiting or 1, 4096))
            if data:
                self.queue.extend(self.parser.parse_buffer(data) or [])
        raise TimeoutError('нет свежего ответа полётника')

    def safety_check(self):
        """Проверить свежие DISARM, Stabilize и выбранный ручной режим SF."""
        self._flush()
        end = time.monotonic() + self.timeout
        hb = rc = None
        while hb is None or rc is None:
            msg = self._next(end)
            if msg.get_type() == 'HEARTBEAT':
                if (msg.autopilot != mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA or
                    msg.type != mavlink.MAV_TYPE_QUADROTOR or
                    msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED or msg.custom_mode != 0):
                    raise RuntimeError('не подтверждён разоружённый ArduCopter в Stabilize')
                hb = msg
            elif msg.get_type() == 'RC_CHANNELS':
                if msg.chancount < 6 or not 800 <= msg.chan5_raw <= 1200 or not 1800 <= msg.chan6_raw <= 2200:
                    raise RuntimeError('ARM или SF не в ожидаемом ручном положении')
                rc = msg
        self.audit.record('safety', {'armed': False, 'mode': 'STABILIZE',
                                     'rc5': rc.chan5_raw, 'rc6': rc.chan6_raw})

    def _param(self, name):
        """Ожидать значение требуемого параметра от целевого полётника."""
        deadline = time.monotonic() + self.timeout
        while True:
            msg = self._next(deadline)
            if msg.get_type() == 'HEARTBEAT' and (msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED or msg.custom_mode != 0):
                raise RuntimeError('ARM или режим изменился во время обмена')
            if msg.get_type() == 'RC_CHANNELS' and (msg.chancount < 6 or not 800 <= msg.chan5_raw <= 1200 or not 1800 <= msg.chan6_raw <= 2200):
                raise RuntimeError('положение ARM или SF изменилось во время обмена')
            if msg.get_type() == 'PARAM_VALUE' and msg.param_id.rstrip('\x00') == name:
                if not math.isfinite(msg.param_value):
                    raise RuntimeError('некорректное значение параметра')
                return msg.param_value, msg.param_type

    def read(self, name):
        """Запросить параметр и записать полученный результат в журнал."""
        self._flush()
        self.mav.param_request_read_send(*self.target, name.encode('ascii'), -1)
        value, typ = self._param(name)
        self.audit.record('parameter_read', {'name': name, 'value': value, 'type': typ})
        return value, typ

    def write(self, name, value, typ):
        """После проверки и записи попытки отправить изменение и проверить ответ."""
        if not self.model_only:
            raise RuntimeError('запись на стенд заблокирована: нет надёжной корреляции ответа')
        if name not in ALLOWED or value not in ALLOWED[name] or typ != PARAM_TYPES[name]:
            raise RuntimeError('значение или тип не относится к стендовому профилю SF')
        self.safety_check()
        self._flush()
        self.audit.record('parameter_send', {'name': name, 'value': value, 'type': typ})
        self.mav.param_set_send(*self.target, name.encode('ascii'), value, typ)
        got, got_type = self._param(name)
        if got != value or got_type != typ:
            raise RuntimeError('подтверждение записи не совпадает')
        self.audit.record('parameter_echo', {'name': name, 'value': got, 'type': got_type})
