#!/usr/bin/env python3
"""Модель состояний SF и индикации; не подключается к полётнику и OSD."""

from dataclasses import dataclass
from enum import Enum
import math


class State(str, Enum):
    """Состояния, которые можно показывать пилоту."""

    UNKNOWN = 'НЕТ ДАННЫХ'
    MANUAL_PENDING = 'ПЕРЕХВАТ'
    MANUAL = 'РУЧНОЕ'
    WAIT_MANUAL = 'СНАЧАЛА РУЧНОЕ'
    NOT_READY = 'АВТО НЕ ГОТОВ'
    AUTO_READY = 'АВТО ГОТОВ'
    AUTO_ACTIVE = 'АВТО РАБОТАЕТ'
    AUTO_INTERRUPTED = 'АВТО ПРЕРВАН'


@dataclass(frozen=True)
class Input:
    """Текущие проверенные сведения; времена задаются монотонными часами."""

    now: float
    rc_time: float | None
    sf_pwm: int | None
    heartbeat_time: float | None
    mode: str | None
    mission_time: float | None
    mission_running: bool
    ready: bool
    manual_confirmed: bool = False


class SFState:
    """Выбирает индикацию и разрешение старта без управления дроном."""

    def __init__(self, *, manual_above=1800, auto_below=1200, max_age=1.0):
        """Задать уровни переключателя и срок годности данных."""
        if not (800 <= auto_below < manual_above <= 2200 and 0 < max_age <= 5):
            raise ValueError('некорректные уровни SF или срок данных')
        self.manual_above = manual_above
        self.auto_below = auto_below
        self.max_age = max_age
        self.manual_seen = False
        self.previous_switch = None
        self.running_seen = False
        self.start_issued = False

    def _fresh(self, now, stamp):
        """Проверить возраст и не принимать время из будущего."""
        return (stamp is not None and math.isfinite(stamp) and
                0 <= now - stamp <= self.max_age)

    def update(self, sample):
        """Вернуть состояние и разовое разрешение старта после ручного режима."""
        if not math.isfinite(sample.now):
            raise ValueError('некорректное время')
        if not self._fresh(sample.now, sample.rc_time) or not self._fresh(sample.now, sample.heartbeat_time):
            self.manual_seen = False
            self.previous_switch = None
            self.running_seen = False
            self.start_issued = False
            return State.UNKNOWN, False
        pwm = sample.sf_pwm
        if not isinstance(pwm, int) or not 800 <= pwm <= 2200:
            self.manual_seen = False
            self.previous_switch = None
            self.running_seen = False
            self.start_issued = False
            return State.UNKNOWN, False
        if pwm >= self.manual_above:
            self.running_seen = False
            self.start_issued = False
            if sample.mode != 'STABILIZE' or not sample.manual_confirmed:
                self.manual_seen = False
                self.previous_switch = None
                return State.MANUAL_PENDING, False
            self.manual_seen = True
            self.previous_switch = 'manual'
            return State.MANUAL, False
        if pwm > self.auto_below:
            self.manual_seen = False
            self.previous_switch = None
            self.running_seen = False
            self.start_issued = False
            return State.UNKNOWN, False
        if not self.manual_seen:
            self.previous_switch = 'auto'
            return State.WAIT_MANUAL, False
        start = self.previous_switch == 'manual' and sample.ready
        self.previous_switch = 'auto'
        if start:
            self.start_issued = True
        alive = self._fresh(sample.now, sample.mission_time)
        if self.running_seen and (not alive or not sample.mission_running or
                                  sample.mode != 'GUIDED' or not sample.ready):
            self.manual_seen = False
            self.running_seen = False
            self.start_issued = False
            return State.AUTO_INTERRUPTED, False
        if (self.start_issued and not start and alive and sample.mission_running
                and sample.mode == 'GUIDED' and sample.ready):
            self.running_seen = True
            return State.AUTO_ACTIVE, False
        if not sample.ready:
            return State.NOT_READY, False
        if not self.start_issued:
            return State.WAIT_MANUAL, False
        return State.AUTO_READY, start
