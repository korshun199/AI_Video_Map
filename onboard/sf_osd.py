#!/usr/bin/env python3
"""Макет отдельного индикатора SF; к полётнику и OSD не подключается."""

from sf_state import State


# ASCII соответствует символам, которые проще проверить в аналоговом OSD.
LABELS = {
    State.UNKNOWN: ('NO DATA', True),
    State.MANUAL: ('PILOT', False),
    State.MANUAL_PENDING: ('TAKEOVER', True),
    State.WAIT_MANUAL: ('SF MANUAL', True),
    State.NOT_READY: ('AUTO WAIT', True),
    State.AUTO_READY: ('AUTO READY', False),
    State.AUTO_ACTIVE: ('AUTO RUN', False),
    State.AUTO_INTERRUPTED: ('AUTO LOST', True),
}


def label(state):
    """Вернуть текст и флаг мигания; неизвестное состояние показывает ошибку."""
    return LABELS.get(state, ('NO DATA', True))


def main():
    """Показать локальный макет; это не состояние реального дрона."""
    print('МАКЕТ: НЕ ДАННЫЕ ДРОНА')
    for state in State:
        text, blink = label(state)
        print(f'{state.value:18} | {text:10} | {"мигать" if blink else "постоянно"}')


if __name__ == '__main__':
    main()
