#!/usr/bin/env python3
"""Библиотека бортового журнала JSONL; сама к дрону не подключается."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import threading
import time
import uuid


class LogError(RuntimeError):
    """Журнал не принимает события или запись завершилась ошибкой."""


class Blackbox:
    """Записывать принятые события в отдельном потоке с контролем переполнения."""

    def __init__(self, directory, *, capacity=4096, sync_interval=1.0):
        """Создать новый закрытый файл; существующие журналы не заменять."""
        if capacity < 1 or not 0 < sync_interval <= 10:
            raise ValueError('некорректный размер очереди или период записи')
        folder = Path(directory)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.session = uuid.uuid4().hex
        self.path = folder / (self.session + '.jsonl')
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        self.fd = os.open(self.path, flags, 0o600)
        self.pending = queue.Queue(maxsize=capacity)
        self.lock = threading.Lock()
        self.error = None
        self.closed = False
        self.sequence = 0
        self.sync_interval = sync_interval
        self.thread = threading.Thread(target=self._write_loop, name='blackbox', daemon=True)
        self.thread.start()

    def record(self, kind, data, *, critical=False):
        """Поставить событие в очередь без блокировки; ошибка не скрывается."""
        if not isinstance(kind, str) or not kind or not isinstance(data, dict):
            raise ValueError('нужны название события и словарь данных')
        with self.lock:
            if self.closed or self.error is not None:
                raise LogError('бортовой журнал недоступен') from self.error
            seq = self.sequence + 1
            now = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
            event = {'version': 1, 'session': self.session, 'seq': seq,
                     'mono_ns': time.monotonic_ns(), 'utc': now,
                     'type': kind, 'data': data}
            # Сериализуем до постановки, чтобы клиент сразу узнал об ошибке данных.
            payload = (json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')
            try:
                self.pending.put_nowait((payload, bool(critical)))
            except queue.Full as err:
                self.error = err
                raise LogError('очередь бортового журнала переполнена') from err
            self.sequence = seq
            return seq

    def _write_loop(self):
        """Записывать события последовательно и синхронизировать критические."""
        next_sync = time.monotonic() + self.sync_interval
        dirty = False
        try:
            while True:
                timeout = max(0.0, next_sync - time.monotonic())
                try:
                    item = self.pending.get(timeout=timeout)
                except queue.Empty:
                    item = None
                if item is _STOP:
                    break
                if item is not None:
                    payload, critical = item
                    view = memoryview(payload)
                    while view:
                        written = os.write(self.fd, view)
                        if written <= 0:
                            raise OSError('запись журнала остановилась')
                        view = view[written:]
                    dirty = True
                    if critical:
                        os.fsync(self.fd)
                        dirty = False
                        next_sync = time.monotonic() + self.sync_interval
                if time.monotonic() >= next_sync:
                    if dirty:
                        os.fsync(self.fd)
                        dirty = False
                    next_sync = time.monotonic() + self.sync_interval
            if dirty:
                os.fsync(self.fd)
        except BaseException as err:
            self.error = err
        finally:
            try:
                os.close(self.fd)
            except OSError as err:
                if self.error is None:
                    self.error = err

    def health(self):
        """Вернуть работоспособность для отдельного контроля готовности."""
        return not self.closed and self.error is None and self.thread.is_alive()

    def close(self, timeout=5.0):
        """Завершить запись с синхронизацией и сообщить об ошибке."""
        with self.lock:
            if self.closed:
                raise LogError('бортовой журнал уже закрыт')
            self.closed = True
        if self.thread.is_alive():
            try:
                self.pending.put(_STOP, timeout=timeout)
            except queue.Full as err:
                raise LogError('журнал не освободил очередь при завершении') from err
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise LogError('журнал не завершился в допустимое время')
        if self.error is not None:
            raise LogError('ошибка бортового журнала') from self.error


_STOP = object()
