"""Проверить ограничение отправки пакетов собственным UDP-портом модели."""

import os
import socket
import unittest

import handoff_sim


class PortOwnershipTest(unittest.TestCase):
    """Не допустить отправку в порт, принадлежащий другому процессу."""

    def test_only_socket_owner_is_accepted(self):
        """Порт настоящего локального сокета распознаётся только у владельца."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(('127.0.0.1', 0))
            port = receiver.getsockname()[1]
            self.assertTrue(handoff_sim.owned_udp(os.getpid(), port))
            self.assertFalse(handoff_sim.owned_udp(99999999, port))
        self.assertFalse(handoff_sim.owned_udp(os.getpid(), port))


if __name__ == '__main__':
    unittest.main()
