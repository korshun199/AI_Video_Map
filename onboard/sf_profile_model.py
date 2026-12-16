#!/usr/bin/env python3
"""Проверить порядок профиля SF только на словаре в памяти; MAVLink не используется."""


ORDER = ('RC_OPTIONS', 'FLTMODE_GCSBLOCK', 'FLTMODE1', 'FLTMODE_CH')


def simulate(plan, *, fail_at=None, fail_restore=None):
    """Проверить порядок и восстановление на модели; вернуть все события."""
    if plan.get('mode') != 'DRY_RUN_ONLY' or plan.get('flight_ready') is not False:
        raise ValueError('нужен неприменённый сухой план')
    changes = plan.get('changes')
    if not isinstance(changes, list):
        raise ValueError('нет списка изменений')
    by_name = {item['name']: item for item in changes}
    if len(by_name) != len(changes) or not set(by_name) <= set(ORDER):
        raise ValueError('неизвестный или повторный параметр')
    if 'FLTMODE_CH' in by_name and by_name['FLTMODE_CH']['current'] != 0:
        raise ValueError('порядок рассчитан на отключённый канал режимов')
    values = {name: item['current'] for name, item in by_name.items()}
    events = []
    written = []
    try:
        for name in ORDER:
            if name not in by_name:
                continue
            if name == fail_at:
                raise RuntimeError('модельный отказ записи ' + name)
            values[name] = by_name[name]['proposed']
            written.append(name)
            events.append(('apply', name, values[name]))
        return {'result': 'applied_model_only', 'values': values, 'events': events}
    except RuntimeError as err:
        events.append(('error', str(err)))
        for name in reversed(written):
            if name == fail_restore:
                events.append(('restore_error', name))
                continue
            values[name] = by_name[name]['current']
            events.append(('restore', name, values[name]))
        restored = all(values[name] == by_name[name]['current'] for name in written)
        return {'result': 'restored_model_only' if restored else 'restore_incomplete_model',
                'values': values, 'events': events}
