#!/usr/bin/env python3
"""Формат экспериментального состояния для OSD; порт сам не открывает."""

from sf_state import State


# Пакет принимает только экспериментальная прошивка, установленная версия — нет.
NAME = b'MSHARUN'
ONBOARD_COMPONENT = 191


def publish(mav, state, now_ms):
    """Один раз сообщить состояние; вызывающая программа отвечает за частоту."""
    if not isinstance(state, State):
        raise ValueError('неизвестное состояние автоматики')
    if not isinstance(now_ms, int) or not 0 <= now_ms <= 0xFFFFFFFF:
        raise ValueError('время должно быть uint32 в миллисекундах')
    if getattr(mav, 'srcComponent', None) != ONBOARD_COMPONENT:
        raise ValueError('источником должен быть бортовой компьютер')
    # При любом состоянии, кроме подтверждённого активного, снимаем индикатор.
    mav.named_value_float_send(now_ms, NAME, 1.0 if state == State.AUTO_ACTIVE else 0.0)
