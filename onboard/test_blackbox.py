"""Проверки библиотеки журнала без подключения к устройствам."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import blackbox


class BlackboxTest(unittest.TestCase):
    """Проверить порядок, безопасность данных и явные отказы."""

    def setUp(self):
        """Создать каталог проверки в tmp проекта."""
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent.parent / 'tmp')
        self.addCleanup(self.temp.cleanup)

    def test_records_and_permissions(self):
        """Сохраняются последовательные события и закрытый режим доступа."""
        log = blackbox.Blackbox(self.temp.name)
        self.assertEqual(log.record('sf', {'channel': 6, 'value': 2000}, critical=True), 1)
        self.assertEqual(log.record('mode', {'mode': 'STABILIZE'}), 2)
        log.close()
        rows = [json.loads(x) for x in log.path.read_text().splitlines()]
        self.assertEqual([x['seq'] for x in rows], [1, 2])
        self.assertEqual([x['type'] for x in rows], ['sf', 'mode'])
        self.assertLessEqual(rows[0]['mono_ns'], rows[1]['mono_ns'])
        self.assertEqual(log.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(blackbox.LogError): log.record('late', {})

    def test_reject_invalid_values(self):
        """Некорректные данные не превращаются в недостоверную запись."""
        log = blackbox.Blackbox(self.temp.name)
        with self.assertRaises(ValueError): log.record('sensor', {'value': float('nan')})
        log.close()
        self.assertEqual(log.path.read_text(), '')

    def test_disk_error_visible(self):
        """Ошибка записи становится видимой через health и close."""
        log = blackbox.Blackbox(self.temp.name)
        with patch.object(blackbox.os, 'write', side_effect=OSError('диск недоступен')):
            log.record('sf', {'value': 2000})
            log.thread.join(2)
        self.assertFalse(log.health())
        with self.assertRaises(blackbox.LogError): log.close()

    def test_queue_overflow_is_visible(self):
        """При переполнении ошибка не маскируется успешной записью."""
        started = threading.Event()
        unblock = threading.Event()
        original_write = blackbox.os.write

        def delayed_write(fd, data):
            """Удержать запись до заполнения ограниченной очереди."""
            started.set()
            if not unblock.wait(2):
                raise OSError('истёк срок проверки')
            return original_write(fd, data)

        log = blackbox.Blackbox(self.temp.name, capacity=1)
        with patch.object(blackbox.os, 'write', side_effect=delayed_write):
            try:
                log.record('first', {})
                self.assertTrue(started.wait(1))
                log.record('second', {})
                with self.assertRaises(blackbox.LogError): log.record('third', {})
                self.assertFalse(log.health())
            finally:
                unblock.set()
            with self.assertRaises(blackbox.LogError): log.close()


if __name__ == '__main__':
    unittest.main()
