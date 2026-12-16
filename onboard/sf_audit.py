"""Синхронный журнал настройки SF; не управляет полётником."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import uuid


class SyncAudit:
    """Создать отдельный журнал и подтверждать каждую запись через fsync."""
    def __init__(self, directory, metadata):
        folder = Path(directory)
        if not folder.is_dir():
            raise ValueError('каталог журнала должен существовать')
        self.path = folder / ('sf-' + uuid.uuid4().hex + '.jsonl')
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        self.fd = os.open(self.path, flags, 0o600)
        self.lock = threading.Lock()
        self.failed = False
        self.closed = False
        self.seq = 0
        self.last = '0' * 64
        try:
            dirfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
            self.record('session', metadata)
        except BaseException:
            os.close(self.fd)
            self.closed = True
            raise

    def record(self, kind, data):
        """Полностью записать событие, синхронизировать и вернуть его номер."""
        with self.lock:
            if self.failed or self.closed:
                raise OSError('журнал закрыт или неисправен')
            if not isinstance(kind, str) or not kind or not isinstance(data, dict):
                raise ValueError('ожидаются имя события и словарь')
            event = {'version': 1, 'seq': self.seq + 1,
                     'utc': datetime.now(timezone.utc).isoformat(),
                     'mono_ns': time.monotonic_ns(), 'type': kind,
                     'data': data, 'prev_sha256': self.last}
            try:
                payload = (json.dumps(event, sort_keys=True, ensure_ascii=False,
                                      allow_nan=False, separators=(',', ':')) + '\n').encode()
                view = memoryview(payload)
                while view:
                    n = os.write(self.fd, view)
                    if n <= 0:
                        raise OSError('журнал не записан полностью')
                    view = view[n:]
                os.fsync(self.fd)
            except BaseException:
                self.failed = True
                raise
            self.seq += 1
            self.last = hashlib.sha256(payload).hexdigest()
            return self.seq

    def audit(self, stage, name, value):
        """Интерфейс журнала для существующего механизма транзакции."""
        self.record('parameter_' + stage, {'name': name, 'value': value})

    def close(self):
        """Закрыть журнал, не скрывая ошибку записи."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            os.close(self.fd)
            if self.failed:
                raise OSError('состояние журнала после ошибки неизвестно')
