"""Проверки пассивного наблюдателя SF без устройств."""

import contextlib
import io
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pymavlink import mavutil
import sf_observe


class Message:
    """Минимальная модель свежего MAVLink-сообщения."""
    def __init__(self, kind, armed=False):
        self.kind = kind
        self.base_mode = 128 if armed else 0
        self.autopilot = mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
        self.custom_mode = 0
        self.chancount = 8
        self.chan6_raw, self.chan7_raw = 2000, 1000
    def get_type(self): return self.kind
    def get_srcSystem(self): return 1
    def get_srcComponent(self): return 1


class Link:
    """Запоминает запросы и выдаёт модельные сообщения."""
    def __init__(self, armed=False):
        self.h = Message('HEARTBEAT', armed)
        self.mav = SimpleNamespace(command_long_send=self.command)
        self.commands = []
        self.closed = False
    def wait_heartbeat(self, timeout): return self.h
    def command(self, *args): self.commands.append(args[2])
    def recv_match(self, **kwargs): return Message('RC_CHANNELS')
    def close(self): self.closed = True


class ObserverTest(unittest.TestCase):
    """Проверить отказ при ARM и характер отправляемых команд."""
    def test_only_message_requests(self):
        """Наблюдатель передаёт только запрос RC_CHANNELS и закрывает порт."""
        link = Link()
        with patch.object(sf_observe, 'find_port', return_value='/dev/fake'), \
             patch.object(mavutil, 'mavlink_connection', return_value=link), \
             contextlib.redirect_stdout(io.StringIO()):
            sf_observe.observe(.03, 6, 7)
        self.assertTrue(link.closed)
        self.assertTrue(link.commands)
        self.assertEqual(set(link.commands), {mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE})

    def test_reject_armed(self):
        """При вооружённом полётнике не отправлять даже запросы данных."""
        link = Link(armed=True)
        with patch.object(sf_observe, 'find_port', return_value='/dev/fake'), \
             patch.object(mavutil, 'mavlink_connection', return_value=link):
            with self.assertRaises(RuntimeError):
                sf_observe.observe(.03, 6, 7)
        self.assertEqual(link.commands, [])
        self.assertTrue(link.closed)


if __name__ == '__main__':
    unittest.main()
