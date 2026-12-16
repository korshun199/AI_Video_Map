"""Проверки стендового адаптера через PTY и настоящие MAVLink-пакеты."""

import json
import hashlib
import os
import pty
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from sf_audit import SyncAudit
from sf_bench_adapter import BenchAdapter
from sf_profile_plan import make_plan
from sf_transaction import apply, restore, TransactionError
from sf_bench_session import run
from test_sf_mav_adapter import Model
from test_sf_profile_plan import sample


def bench_sample():
    """Воспроизвести считанные типы параметров стенда без копии его данных."""
    snapshot = sample()
    types = {'RC_OPTIONS': 6, 'FLTMODE_GCSBLOCK': 6,
             'FLTMODE_CH': 2, 'FLTMODE1': 2, 'FLTMODE2': 2,
             'FLTMODE3': 2, 'FLTMODE4': 2, 'FLTMODE5': 2, 'FLTMODE6': 2,
             'RC5_OPTION': 4, 'RC6_OPTION': 4, 'RC6_REVERSED': 2,
             'RC_OVERRIDE_TIME': 9, 'FS_THR_ENABLE': 2, 'BATT_MONITOR': 2}
    for row in snapshot['params']:
        row['type'] = types[row['name']]
    return snapshot


class Master:
    """Представить мастер PTY как соединение для модели полётника."""
    def __init__(self, fd):
        self.fd = fd
    def fileno(self):
        return self.fd
    def recv(self, count):
        return os.read(self.fd, count)
    def sendall(self, data):
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view):]


class BenchTest(unittest.TestCase):
    """Проверить реальный транспорт и сбои на виртуальном порту."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/home/work/AI_Video_Map1/tmp')
        self.audit = SyncAudit(self.tmp.name, {'purpose': 'model-only'})
        self.master, self.slave = pty.openpty()
        self.adapter = BenchAdapter(os.ttyname(self.slave), self.audit, timeout=.35, model_only=True)
        self.snapshot = bench_sample()
        self.plan = make_plan(self.snapshot, 'digest')
        self.model = Model(Master(self.master), self.snapshot)
        self.original = dict(self.model.values)

    def tearDown(self):
        self.model.close()
        self.adapter.close()
        os.close(self.master)
        os.close(self.slave)
        try:
            self.audit.close()
        except OSError:
            pass
        self.tmp.cleanup()

    def test_apply_and_restore_through_serial(self):
        self.assertEqual(apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)['status'], 'applied')
        self.assertEqual(restore(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)['status'], 'restored')
        self.assertEqual(self.model.values, self.original)
        events = [json.loads(x) for x in Path(self.audit.path).read_text().splitlines()]
        sent = [(x['data']['name'], x['data']['value'], x['data']['type'])
                for x in events if x['type'] == 'parameter_send']
        self.assertIn(('FLTMODE_GCSBLOCK', 16777215, 6), sent)
        self.assertIn(('RC_OPTIONS', 34, 6), sent)
        self.assertIn(('FLTMODE1', 4, 2), sent)
        self.assertIn(('FLTMODE_CH', 6, 2), sent)
        for name, value in self.model.writes:
            self.assertTrue(any(x['type'] == 'parameter_send' and x['data']['name'] == name
                                and x['data']['value'] == value for x in events))
        self.assertEqual([x['seq'] for x in events], list(range(1, len(events) + 1)))

    def test_ack_loss_then_restore(self):
        self.model.drop_ack = 'FLTMODE1'
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'restored')
        self.assertEqual(self.model.values, self.original)

    def test_journal_failure_stops_before_parameter_write(self):
        with patch('sf_audit.os.fsync', side_effect=OSError('диск недоступен')):
            with self.assertRaises(TransactionError):
                apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(self.model.writes, [])

    def test_armed_is_rejected(self):
        self.model.armed = True
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertFalse(self.model.writes)

    def test_outside_profile_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.adapter.write('ARMING_CHECK', 0, 9)
        self.assertFalse(self.model.writes)

    def test_wrong_param_type_is_rejected_before_write(self):
        with self.assertRaises(RuntimeError):
            self.adapter.write('FLTMODE1', 4, 9)
        self.assertFalse(self.model.writes)

    def test_write_blocked_without_explicit_model_mode(self):
        self.adapter.model_only = False
        with self.assertRaisesRegex(RuntimeError, 'заблокирована'):
            self.adapter.write('FLTMODE1', 4, 2)
        self.assertFalse(self.model.writes)

    def test_late_old_value_stops_preflight(self):
        reply = self.model.reply
        def late(name):
            if name == 'FLTMODE1':
                self.model.codec.param_value_send(name.encode(), 4, 2, len(self.model.values), 0)
            else:
                reply(name)
        self.model.reply = late
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertFalse(self.model.writes)

    def test_identical_stale_response_is_indistinguishable(self):
        # Модель показывает ограничение протокола: одинаковый по полям старый
        # ответ может выглядеть как ответ на текущий запрос, хотя значение иное.
        self.model.values['FLTMODE1'] = (4, 2)
        def delayed_old(name):
            time.sleep(.05)
            self.model.codec.param_value_send(name.encode(), 0, 2, len(self.model.values), 0)
        self.model.reply = delayed_old
        self.assertEqual(self.adapter.read('FLTMODE1'), (0, 2))
        self.assertEqual(self.model.values['FLTMODE1'], (4, 2))

    def test_device_type_mismatch_stops_transaction(self):
        self.model.values['FLTMODE1'] = (0, 9)
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertFalse(self.model.writes)

    def test_unsupported_snapshot_type_rolls_back_earlier_writes(self):
        for row in self.snapshot['params']:
            if row['name'] == 'FLTMODE1':
                row['type'] = 9
        self.model.values['FLTMODE1'] = (0, 9)
        original = dict(self.model.values)
        plan = make_plan(self.snapshot, 'digest')
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'restored')
        self.assertEqual(self.model.values, original)

    def test_session_hash_and_recorded_result(self):
        raw = json.dumps(self.snapshot).encode()
        plan = make_plan(self.snapshot, hashlib.sha256(raw).hexdigest())
        self.assertEqual(run(self.adapter, self.audit, raw, plan, 'apply')['status'], 'applied')
        events = [json.loads(x) for x in Path(self.audit.path).read_text().splitlines()]
        self.assertEqual(events[-1]['type'], 'transaction_end')
        self.assertEqual(events[-1]['data']['status'], 'applied')

    def test_session_bad_hash_never_writes(self):
        with self.assertRaises(ValueError):
            run(self.adapter, self.audit, json.dumps(self.snapshot).encode(), self.plan, 'apply')
        self.assertFalse(self.model.writes)

    def test_session_rejects_bad_type_before_any_write(self):
        for row in self.snapshot['params']:
            if row['name'] == 'FLTMODE1':
                row['type'] = 9
        raw = json.dumps(self.snapshot).encode()
        plan = make_plan(self.snapshot, hashlib.sha256(raw).hexdigest())
        with self.assertRaises(ValueError):
            run(self.adapter, self.audit, raw, plan, 'apply')
        self.assertFalse(self.model.writes)

    def test_auto_switch_is_rejected(self):
        self.model.manual = False
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertFalse(self.model.writes)

    def test_link_lost_does_not_claim_restore(self):
        self.model.disconnect_after = 'FLTMODE_CH'
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', self.audit.audit)
        self.assertEqual(caught.exception.status, 'restore_unconfirmed')


if __name__ == '__main__':
    unittest.main()
