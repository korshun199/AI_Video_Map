#!/usr/bin/env python3
"""Экспериментальный MAVLink-адаптер: только локальная пара сокетов модели.

Нет открытия последовательных портов, сети, исполнительного сценария или
подключения к полётнику. Защита здесь проверяет синтетические данные модели.
"""

import select
import socket
import time
from pymavlink.dialects.v20 import ardupilotmega as mavlink


class _Writer:
    """Передавать сериализованные сообщения в закрытый канал модели."""
    def __init__(self, sock):
        self.sock = sock

    def write(self, data):
        self.sock.sendall(data)


class ModelAdapter:
    """Адаптер транзакции SF с ограничением на созданный им сокет модели."""
    def __init__(self, timeout=0.4):
        self._sock, self._peer = socket.socketpair()
        self._sock.setblocking(False)
        self._codec = mavlink.MAVLink(_Writer(self._sock), srcSystem=255, srcComponent=190)
        self._parser = mavlink.MAVLink(None)
        self._queue = []
        self.timeout = timeout

    def model_socket(self):
        """Отдать модели второй конец сокета; порт оборудования недоступен."""
        return self._peer

    def close(self):
        """Закрыть оба конца локального канала."""
        self._sock.close()
        self._peer.close()

    def _next(self, deadline):
        """Получить следующее корректное сообщение до истечения времени."""
        while not self._queue:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self._sock], [], [], max(0, remaining))[0]:
                raise TimeoutError('модель не ответила вовремя')
            data = self._sock.recv(8192)
            if not data:
                raise OSError('связь с моделью потеряна')
            self._queue.extend(self._parser.parse_buffer(data) or [])
        return self._queue.pop(0)

    def _flush(self):
        """Отбросить накопленные ответы перед новым запросом."""
        self._queue.clear()
        while select.select([self._sock], [], [], 0)[0]:
            data = self._sock.recv(8192)
            if not data:
                raise OSError('связь с моделью потеряна')
            self._parser.parse_buffer(data)

    @staticmethod
    def _target(msg):
        """Принимать сообщения только виртуального контроллера 1:1."""
        return msg.get_srcSystem() == 1 and msg.get_srcComponent() == 1

    def safety_check(self):
        """Получить свежие heartbeat и RC модели: DISARM, Stabilize и ручной SF."""
        self._flush()
        deadline = time.monotonic() + self.timeout
        heartbeat = channels = None
        while heartbeat is None or channels is None:
            msg = self._next(deadline)
            if not self._target(msg):
                continue
            if msg.get_type() == 'HEARTBEAT':
                heartbeat = msg
            elif msg.get_type() == 'RC_CHANNELS':
                channels = msg
        if (heartbeat.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED or
                heartbeat.custom_mode != 0 or not 800 <= channels.chan5_raw <= 1200 or
                not 1800 <= channels.chan6_raw <= 2200):
            raise RuntimeError('модель не подтверждает DISARM и ручное положение SF')

    def _param(self, name, deadline):
        """Ожидать ответ целевой модели по конкретному имени параметра."""
        while True:
            msg = self._next(deadline)
            if (self._target(msg) and msg.get_type() == 'PARAM_VALUE' and
                    msg.param_id.rstrip('\x00') == name):
                return msg.param_value, msg.param_type

    def read(self, name):
        """Запросить и прочитать значение и тип параметра модели."""
        self._flush()
        self._codec.param_request_read_send(1, 1, name.encode('ascii'), -1)
        return self._param(name, time.monotonic() + self.timeout)

    def write(self, name, value, typ):
        """Записать параметр модели и дождаться соответствующего эха."""
        self._flush()
        self._codec.param_set_send(1, 1, name.encode('ascii'), value, typ)
        got, got_type = self._param(name, time.monotonic() + self.timeout)
        if got != value or got_type != typ:
            raise RuntimeError(f'{name}: неверное подтверждение модели')
