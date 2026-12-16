"""Проверки макета индикатора без подключения к устройствам."""

import unittest
from sf_osd import label
from sf_state import State


class SFOSDTest(unittest.TestCase):
    """Проверять соответствие сообщений состоянию и отказам."""

    def test_only_active_displays_run(self):
        """Только подтверждённое выполнение показывает AUTO RUN."""
        for state in State:
            self.assertEqual(label(state)[0] == 'AUTO RUN', state == State.AUTO_ACTIVE)

    def test_loss_and_unknown_blink(self):
        """Неизвестное состояние и потеря задания выделяются миганием."""
        for state in (State.UNKNOWN, State.AUTO_INTERRUPTED, State.MANUAL_PENDING):
            self.assertTrue(label(state)[1])
        self.assertEqual(label(None), ('NO DATA', True))


if __name__ == '__main__':
    unittest.main()
