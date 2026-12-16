"""Проверки настоящих MAVLink-пакетов через локальную модель, без устройств."""

import select
import threading
import time
import unittest
from pymavlink.dialects.v20 import ardupilotmega as mavlink
from sf_mav_adapter import ModelAdapter, _Writer
from sf_profile_plan import make_plan
from sf_transaction import apply, restore, TransactionError
from test_sf_profile_plan import sample


class Model:
    """Виртуальный полётник с параметрами и управляемыми отказами."""
    def __init__(self, sock, snapshot):
        self.sock = sock
        self.values = {r['name']: (r['value'], r['type']) for r in snapshot['params']}
        self.codec = mavlink.MAVLink(_Writer(sock), srcSystem=1, srcComponent=1)
        self.parser = mavlink.MAVLink(None)
        self.writes = []
        self.armed = False
        self.manual = True
        self.drop_ack = None
        self.disconnect_after = None
        self.disconnected = False
        self.running = True
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def reply(self, name):
        """Отправить виртуальное значение параметра."""
        value, typ = self.values[name]
        self.codec.param_value_send(name.encode(), value, typ, len(self.values), 0)

    def run(self):
        """Обрабатывать запросы и регулярно передавать состояние модели."""
        next_status = 0
        while self.running:
            if not self.disconnected and time.monotonic() >= next_status:
                self.codec.heartbeat_send(2, 3, 128 if self.armed else 0, 0, 4)
                self.codec.rc_channels_send(0, 8, 1500, 1500, 1000, 1500, 999,
                                           2000 if self.manual else 999, *([1500] * 12), 100)
                next_status = time.monotonic() + 0.02
            ready, _, _ = select.select([self.sock], [], [], 0.01)
            if not ready:
                continue
            data = self.sock.recv(8192)
            if not data:
                return
            for msg in self.parser.parse_buffer(data) or []:
                if self.disconnected:
                    continue
                if msg.get_type() == 'PARAM_REQUEST_READ':
                    name = msg.param_id.rstrip('\x00')
                    if name in self.values:
                        self.reply(name)
                elif msg.get_type() == 'PARAM_SET':
                    name = msg.param_id.rstrip('\x00')
                    self.values[name] = (msg.param_value, msg.param_type)
                    self.writes.append((name, msg.param_value))
                    if self.disconnect_after == name:
                        self.disconnected = True
                    elif self.drop_ack == name:
                        self.drop_ack = None
                    else:
                        self.reply(name)

    def close(self):
        """Остановить поток модели."""
        self.running = False
        self.thread.join(timeout=1)


class MavAdapterTest(unittest.TestCase):
    """Проверить транзакцию на пакете MAVLink через локальный сокет."""
    def setUp(self):
        self.snapshot = sample()
        self.plan = make_plan(self.snapshot, 'digest')
        self.adapter = ModelAdapter(timeout=0.25)
        self.model = Model(self.adapter.model_socket(), self.snapshot)
        self.original = dict(self.model.values)
        self.events = []

    def tearDown(self):
        self.model.close()
        self.adapter.close()

    def test_apply_and_restore(self):
        self.assertEqual(apply(self.adapter, self.plan, self.snapshot, 'digest',
                               lambda *e: self.events.append(e))['status'], 'applied')
        self.assertEqual(restore(self.adapter, self.plan, self.snapshot, 'digest',
                                 lambda *e: self.events.append(e))['status'], 'restored')
        self.assertEqual(self.model.values, self.original)
        self.assertEqual([x[0] for x in self.model.writes],
                         ['RC_OPTIONS', 'FLTMODE_GCSBLOCK', 'FLTMODE1', 'FLTMODE_CH',
                          'FLTMODE_CH', 'FLTMODE1', 'FLTMODE_GCSBLOCK', 'RC_OPTIONS'])
        self.assertEqual(len(self.events), 16)

    def test_lost_ack_restores_applied_parameter(self):
        self.model.drop_ack = 'FLTMODE1'
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', lambda *e: None)
        self.assertEqual(caught.exception.status, 'restored')
        self.assertEqual(self.model.values, self.original)

    def test_lost_connection_does_not_claim_restore(self):
        self.model.disconnect_after = 'FLTMODE_CH'
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', lambda *e: None)
        self.assertEqual(caught.exception.status, 'restore_unconfirmed')
        self.assertEqual(len(self.model.writes), 4)

    def test_armed_rejected_before_write(self):
        self.model.armed = True
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', lambda *e: None)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertEqual(self.model.writes, [])

    def test_auto_switch_rejected_before_write(self):
        self.model.manual = False
        with self.assertRaises(TransactionError) as caught:
            apply(self.adapter, self.plan, self.snapshot, 'digest', lambda *e: None)
        self.assertEqual(caught.exception.status, 'unchanged')
        self.assertEqual(self.model.writes, [])


if __name__ == '__main__':
    unittest.main()
