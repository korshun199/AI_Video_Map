"""Проверка наблюдателя SF только через виртуальный PTY."""

import os
import pty
import tempfile
import threading
import unittest
from pymavlink import mavutil
from sf_audit import SyncAudit
from sf_watch import observe
from test_sf_bench_adapter import Master, bench_sample
from test_sf_mav_adapter import Model


class WatchTest(unittest.TestCase):
    """Проверить оба положения, ARM и отсутствие записей параметров."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/home/work/AI_Video_Map1/tmp')
        self.audit = SyncAudit(self.tmp.name, {'purpose': 'test'})
        self.master, self.slave = pty.openpty()
        self.conn = mavutil.mavlink_connection(os.ttyname(self.slave), baud=115200, source_system=249)
        self.model = Model(Master(self.master), bench_sample())

    def tearDown(self):
        self.model.close()
        self.conn.close()
        os.close(self.master)
        os.close(self.slave)
        self.audit.close()
        self.tmp.cleanup()

    def test_both_positions_without_parameter_writes(self):
        timer = threading.Timer(.15, setattr, args=(self.model, 'manual', False))
        timer.start()
        try:
            result = observe(self.conn, self.audit, .35)
        finally:
            timer.join()
        self.assertTrue(result['both_positions_seen'])
        self.assertFalse(self.model.writes)

    def test_armed_is_rejected(self):
        self.model.armed = True
        with self.assertRaises(RuntimeError):
            observe(self.conn, self.audit, .2)
        self.assertFalse(self.model.writes)


if __name__ == '__main__':
    unittest.main()
