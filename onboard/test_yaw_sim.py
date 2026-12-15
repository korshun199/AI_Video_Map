"""Проверки измерений и локальной изоляции симулятора поворотов."""

import os
import socket
import unittest
import yaw_sim


class YawSimulationTest(unittest.TestCase):
    """Исключить выдачу противоположных команд за доказанные обороты."""

    def test_opposite_differential_outputs(self):
        """Учитывать диагональные пары при раме BetaFlightX."""
        result = yaw_sim.compare([1500, 1200, 1200, 1500], [1200, 1500, 1500, 1200])
        self.assertTrue(result['opposite_response'])
        self.assertLess(result['left_pair_delta'], 0)
        self.assertGreater(result['right_pair_delta'], 0)

    def test_same_outputs_do_not_pass(self):
        """Одинаковые выходы не подтверждают реакцию на поворот."""
        self.assertFalse(yaw_sim.compare([1200] * 4, [1200] * 4)['opposite_response'])
        with self.assertRaises(ValueError):
            yaw_sim.compare([1200] * 3, [1200] * 4)

    def test_only_own_process_can_own_listener(self):
        """Проверить реальную привязку локального порта к идентификатору процесса."""
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen(1)
            port = server.getsockname()[1]
            self.assertTrue(yaw_sim.owned_listener(os.getpid(), port))
            self.assertFalse(yaw_sim.owned_listener(99999999, port))


if __name__ == '__main__':
    unittest.main()
