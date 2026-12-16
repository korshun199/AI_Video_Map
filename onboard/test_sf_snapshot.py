"""Проверки сохранения параметров без полётника."""

from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch
import sf_snapshot


class Message:
    """Минимальная модель MAVLink."""
    def __init__(self, kind, **kwargs):
        self.kind = kind
        self.__dict__.update(kwargs)
    def get_type(self): return self.kind
    def get_srcSystem(self): return 1
    def get_srcComponent(self): return 1


class Link:
    """Возвращает ограниченный список параметров и пишет только запросы."""
    def __init__(self, items, armed=False):
        self.hb = Message('HEARTBEAT', autopilot=3, type=2, base_mode=128 if armed else 0)
        self.items = iter(items)
        self.requests = []
        self.mav = SimpleNamespace(param_request_list_send=lambda *a: self.requests.append(('list', a)),
                                   param_request_read_send=lambda *a: self.requests.append(('read', a)))
    def wait_heartbeat(self, timeout): return self.hb
    def recv_match(self, **kwargs): return next(self.items, None)


def param(index, name, value, count=2):
    return Message('PARAM_VALUE', param_count=count, param_index=index,
                   param_type=9, param_id=name, param_value=value)


class SnapshotTest(unittest.TestCase):
    """Проверить полноту, дисарм и сохранение без перезаписи."""
    def test_complete_out_of_order(self):
        link = Link([param(1, 'B', 2), param(0, 'A', 1)])
        data = sf_snapshot.collect(link, .1)
        self.assertEqual([x['name'] for x in data['params']], ['A', 'B'])
        self.assertEqual(data['count'], 2)
        self.assertEqual([x[0] for x in link.requests], ['list'])

    def test_armed_rejected_before_request(self):
        link = Link([], armed=True)
        with self.assertRaises(RuntimeError): sf_snapshot.collect(link, .1)
        self.assertEqual(link.requests, [])

    def test_incomplete_rejected(self):
        with self.assertRaises(RuntimeError): sf_snapshot.collect(Link([param(0, 'A', 1)]), .02)

    def test_unindexed_notification_does_not_break_snapshot(self):
        """Внеочередное сообщение без индекса не заменяет элемент списка."""
        link = Link([param(0, 'A', 1), param(65535, 'OTHER', 9), param(1, 'B', 2)])
        self.assertEqual(sf_snapshot.collect(link, .1)['count'], 2)

    def test_distinct_closed_files(self):
        root = Path(__file__).resolve().parent.parent / 'tmp'
        with tempfile.TemporaryDirectory(dir=root) as folder, patch.object(sf_snapshot, 'OUT', Path(folder)):
            a = sf_snapshot.save({'params': []})
            b = sf_snapshot.save({'params': []})
            self.assertNotEqual(a,b)
            self.assertEqual(a.stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
