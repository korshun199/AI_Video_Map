"""Проверки транзакции на адаптере в памяти, без полётника."""

import copy
import unittest
from sf_profile_plan import make_plan
from sf_transaction import apply, restore, TransactionError
from test_sf_profile_plan import sample


class FakeDevice:
    """Виртуальные параметры и управляемые отказы при чтении и записи."""
    def __init__(self, snapshot):
        self.values = {row['name']: (row['value'], row['type']) for row in snapshot['params']}
        self.writes = []
        self.safe = True
        self.fail_after_write = None
        self.fail_read = None
        self.fail_restore = None
    def safety_check(self):
        if not self.safe:
            raise RuntimeError('не подтверждён DISARM')
    def read(self, name):
        if name == self.fail_read:
            raise OSError('потеряна связь')
        return self.values[name]
    def write(self, name, value, typ):
        if self.fail_restore == name and value == 0:
            raise OSError('возврат не подтверждён')
        self.values[name] = (value, typ)
        self.writes.append((name, value))
        if name == self.fail_after_write:
            self.fail_after_write = None
            raise OSError('запись прошла, подтверждение потеряно')


def audit(*event):
    """В этой модели журнал — отдельный пустой адаптер."""
    return None


class TransactionTest(unittest.TestCase):
    """Проверить порядок, актуальность и ошибки, не открывая устройства."""
    def setUp(self):
        self.snapshot = sample()
        self.plan = make_plan(self.snapshot, 'digest')
        self.device = FakeDevice(self.snapshot)
        self.original = copy.deepcopy(self.device.values)

    def test_apply_and_restore(self):
        a = apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(a['status'], 'applied')
        self.assertEqual([x[0] for x in self.device.writes],
                         ['RC_OPTIONS', 'FLTMODE_GCSBLOCK', 'FLTMODE1', 'FLTMODE_CH'])
        b = restore(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(b['status'], 'restored')
        self.assertEqual(self.device.values, self.original)
        self.assertEqual([x[0] for x in self.device.writes[4:]],
                         ['FLTMODE_CH', 'FLTMODE1', 'FLTMODE_GCSBLOCK', 'RC_OPTIONS'])

    def test_ack_lost_after_write_is_rolled_back(self):
        self.device.fail_after_write = 'FLTMODE1'
        with self.assertRaises(TransactionError) as caught:
            apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(caught.exception.status, 'restored')
        self.assertEqual(self.device.values, self.original)
        self.assertIn(('FLTMODE1', 4), self.device.writes)
        self.assertIn(('FLTMODE1', 0), self.device.writes)

    def test_unreachable_during_rollback_is_not_success(self):
        def write_then_disconnect(name, value, typ):
            self.device.values[name] = (value, typ)
            self.device.writes.append((name, value))
            self.device.fail_read = name
            raise OSError('нет подтверждения')
        self.device.write = write_then_disconnect
        with self.assertRaises(TransactionError) as caught:
            apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(caught.exception.status, 'restore_unconfirmed')

    def test_stale_snapshot_stops_before_writes(self):
        self.device.values['RC6_REVERSED'] = (1, self.device.values['RC6_REVERSED'][1])
        with self.assertRaises(TransactionError) as caught:
            apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertEqual(self.device.writes, [])

    def test_armed_stops_before_writes(self):
        self.device.safe = False
        with self.assertRaises(TransactionError) as caught:
            apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertEqual(self.device.writes, [])

    def test_restore_failure_does_not_remove_guards(self):
        apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.device.fail_restore = 'FLTMODE_CH'
        before = list(self.device.writes)
        with self.assertRaises(TransactionError) as caught:
            restore(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(caught.exception.status, 'restore_unconfirmed')
        self.assertEqual(self.device.writes, before)
        self.assertEqual(self.device.values['RC_OPTIONS'][0], 34)

    def test_bad_digest_cannot_write(self):
        with self.assertRaises(ValueError):
            apply(self.device, self.plan, self.snapshot, 'wrong', audit)
        self.assertEqual(self.device.writes, [])

    def test_safety_loss_stops_without_more_writes(self):
        """При потере безопасных условий восстановление не выдумывается."""
        write = self.device.write
        def lose_safety(name, value, typ):
            write(name, value, typ)
            self.device.safe = False
        self.device.write = lose_safety
        with self.assertRaises(TransactionError) as caught:
            apply(self.device, self.plan, self.snapshot, 'digest', audit)
        self.assertEqual(caught.exception.status, 'restore_unconfirmed')
        self.assertEqual([x[0] for x in self.device.writes], ['RC_OPTIONS'])

    def test_modified_plan_cannot_write(self):
        altered = copy.deepcopy(self.plan)
        altered['changes'][0]['proposed'] = 7
        with self.assertRaises(ValueError):
            apply(self.device, altered, self.snapshot, 'digest', audit)
        self.assertEqual(self.device.writes, [])

    def test_durable_audit_failure_prevents_write(self):
        def bad_audit(*args): raise OSError('журнал недоступен')
        with self.assertRaises(TransactionError) as caught:
            apply(self.device, self.plan, self.snapshot, 'digest', bad_audit)
        self.assertEqual(caught.exception.status, 'restored')
        self.assertEqual(self.device.writes, [])


if __name__ == '__main__':
    unittest.main()
