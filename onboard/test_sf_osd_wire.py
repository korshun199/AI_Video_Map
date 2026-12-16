"""Проверки формата экспериментальной индикации без устройств."""

import unittest
from sf_osd_wire import publish
from sf_state import State


class Mav:
    """Сохраняет сообщение в памяти для проверки."""
    srcComponent = 191
    def __init__(self): self.events = []
    def named_value_float_send(self, *args): self.events.append(args)


class WireTest(unittest.TestCase):
    """Проверить признак выполнения и запрет некорректного источника."""
    def test_only_active_sets_one(self):
        """Любое иное состояние снимает индикатор."""
        m = Mav()
        for state in State: publish(m, state, 123)
        self.assertEqual([x[2] for x in m.events], [1.0 if x == State.AUTO_ACTIVE else 0.0 for x in State])
        self.assertTrue(all(x[1] == b'MSHARUN' for x in m.events))

    def test_reject_other_component(self):
        """Отказ не отправляет сообщение от неподходящего источника."""
        m = Mav()
        m.srcComponent = 1
        with self.assertRaises(ValueError): publish(m, State.AUTO_ACTIVE, 123)
        self.assertEqual(m.events, [])


if __name__ == '__main__':
    unittest.main()
