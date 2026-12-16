"""Проверки модели тумблера и индикации без устройств."""

import unittest
from dataclasses import replace
from sf_state import Input, SFState, State


class SFStateTest(unittest.TestCase):
    """Проверить переходы и устаревшие данные."""

    def setUp(self):
        """Создать свежие данные и независимый экземпляр."""
        self.engine = SFState()
        self.sample = Input(10.0, 10.0, 2000, 10.0, 'STABILIZE', None, False, True, True)

    def change(self, **kw):
        """Подать на модель изменённые входные данные."""
        self.sample = replace(self.sample, **kw)
        return self.engine.update(self.sample)

    def test_normal_and_manual_takeover(self):
        """Старт только по переходу; затем режим выполнения и ручной перехват."""
        self.assertEqual(self.change(), (State.MANUAL, False))
        self.assertEqual(self.change(sf_pwm=999), (State.AUTO_READY, True))
        self.assertEqual(self.change(), (State.AUTO_READY, False))
        self.assertEqual(self.change(mode='GUIDED', mission_time=10.0, mission_running=True), (State.AUTO_ACTIVE, False))
        self.assertEqual(self.change(sf_pwm=2000), (State.MANUAL_PENDING, False))
        self.assertEqual(self.change(mode='STABILIZE'), (State.MANUAL, False))

    def test_startup_auto_cannot_start(self):
        """При запуске с SF в АВТО нужен переход через ручное положение."""
        self.assertEqual(self.change(sf_pwm=999, mode='GUIDED', mission_time=10.0, mission_running=True), (State.WAIT_MANUAL, False))

    def test_stale_and_interruption(self):
        """Потеря состояния снимает признак работы и запрещает повторный старт."""
        self.change()
        self.change(sf_pwm=999)
        self.change(mode='GUIDED', mission_time=10.0, mission_running=True)
        self.assertEqual(self.change(now=11.1, rc_time=11.1, heartbeat_time=11.1), (State.AUTO_INTERRUPTED, False))
        self.assertEqual(self.change(mission_time=11.1), (State.WAIT_MANUAL, False))
        self.assertEqual(self.change(sf_pwm=2000), (State.MANUAL_PENDING, False))
        self.assertEqual(self.change(mode='STABILIZE'), (State.MANUAL, False))
        self.assertEqual(self.change(sf_pwm=999), (State.AUTO_READY, True))

    def test_stale_rc_and_invalid_range(self):
        """Потеря приёмника и промежуточный уровень не считаются ручным режимом."""
        self.change()
        self.assertEqual(self.change(now=12.0, heartbeat_time=12.0), (State.UNKNOWN, False))
        self.assertEqual(self.change(rc_time=12.0, sf_pwm=1500), (State.UNKNOWN, False))
        self.assertEqual(self.change(sf_pwm=999), (State.WAIT_MANUAL, False))

    def test_not_ready_does_not_start_later_without_new_edge(self):
        """Переход при неготовности не запускается сам после исправления данных."""
        self.change()
        self.assertEqual(self.change(sf_pwm=999, ready=False), (State.NOT_READY, False))
        self.assertEqual(self.change(ready=True), (State.WAIT_MANUAL, False))

    def test_unexpected_mission_does_not_light_active(self):
        """GUIDED и сообщения без разрешённого старта не означают работу задания."""
        self.change()
        self.change(sf_pwm=999, ready=False)
        self.assertEqual(self.change(mode='GUIDED', ready=True, mission_time=10.0, mission_running=True), (State.WAIT_MANUAL, False))

    def test_loss_of_readiness_interrupts(self):
        """Активный признак пропадает при потере готовности системы."""
        self.change()
        self.change(sf_pwm=999)
        self.change(mode='GUIDED', mission_time=10.0, mission_running=True)
        self.assertEqual(self.change(ready=False), (State.AUTO_INTERRUPTED, False))

    def test_manual_not_claimed_without_confirmed_authority(self):
        """Положение SF и режим не заменяют подтверждение приоритета пилота."""
        self.assertEqual(self.change(manual_confirmed=False), (State.MANUAL_PENDING, False))


if __name__ == '__main__':
    unittest.main()
