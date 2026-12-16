#!/usr/bin/env python3
"""Транзакция SF для модели: модуль не открывает устройства и не имеет CLI."""

from sf_profile_plan import make_plan


# Включение канала режимов выполняется после ограничений; выключение — первым.
ORDER = ('RC_OPTIONS', 'FLTMODE_GCSBLOCK', 'FLTMODE1', 'FLTMODE_CH')
CHECK = ('RC5_OPTION', 'RC6_OPTION', 'RC6_REVERSED', 'FLTMODE_CH',
         'FLTMODE1', 'FLTMODE2', 'FLTMODE3', 'FLTMODE4', 'FLTMODE5',
         'FLTMODE6', 'FLTMODE_GCSBLOCK', 'RC_OPTIONS', 'RC_OVERRIDE_TIME')


class TransactionError(RuntimeError):
    """Транзакция остановлена; статус восстановления записан отдельно."""

    def __init__(self, message, status, events):
        super().__init__(message)
        self.status = status
        self.events = tuple(events)


def _prepare(plan, snapshot, digest):
    """Сверить план со снимком и отвергнуть неподдерживаемые изменения."""
    expected = make_plan(snapshot, digest)
    if (plan.get('source_sha256') != digest or plan.get('mode') != 'DRY_RUN_ONLY' or
            plan.get('flight_ready') is not False or plan.get('changes') != expected['changes'] or
            plan.get('restore') != expected['restore']):
        raise ValueError('план не соответствует исходному снимку')
    items = {x['name']: x for x in plan['changes']}
    if set(items) != set(ORDER):
        raise ValueError('поддерживается только текущий четырёхпараметрический план')
    params = {x['name']: x for x in snapshot['params']}
    if not set(CHECK) <= params.keys():
        raise ValueError('в снимке отсутствуют защитные параметры')
    if params['FLTMODE_CH']['value'] != 0:
        raise ValueError('исходный канал выбора режимов не выключен')
    if any(params[f'FLTMODE{i}']['value'] != 0 for i in range(2, 7)):
        raise ValueError('промежуточные положения отличаются от STABILIZE')
    if params['RC6_OPTION']['value'] != 0:
        raise ValueError('RC6 занят дополнительной функцией')
    return items, params


def _verify(device, params, names):
    """Сверить фактические значения и типы с заданной картой."""
    for name in names:
        expected = params[name]
        got_value, got_type = device.read(name)
        if got_type != expected['type'] or got_value != expected['value']:
            raise RuntimeError(f'{name}: текущее значение или тип изменились')


def _set_checked(device, name, value, typ, audit, events):
    """Сначала журналировать попытку, затем записать и проверить чтением."""
    device.safety_check()
    audit('attempt', name, value)
    events.append(('attempt', name, value))
    device.write(name, value, typ)
    got, got_type = device.read(name)
    if got != value or got_type != typ:
        raise RuntimeError(f'{name}: нет подтверждённого значения')
    audit('confirmed', name, value)
    events.append(('confirmed', name, value))


def apply(device, plan, snapshot, digest, audit):
    """Применить к переданному адаптеру; настоящий адаптер не реализован."""
    items, params = _prepare(plan, snapshot, digest)
    events = []
    attempted = []
    try:
        device.safety_check()
        _verify(device, params, CHECK)
        for name in ORDER:
            # Запись может пройти при потерянном подтверждении — помним попытку заранее.
            attempted.append(name)
            item = items[name]
            _set_checked(device, name, item['proposed'], item['type'], audit, events)
        device.safety_check()
        _verify(device, {n: {'value': items[n]['proposed'], 'type': items[n]['type']}
                         for n in ORDER}, ORDER)
        return {'status': 'applied', 'events': tuple(events)}
    except (OSError, RuntimeError) as err:
        if not attempted:
            raise TransactionError(str(err), 'unchanged', events) from err
        for name in reversed(attempted):
            try:
                device.safety_check()
                item = items[name]
                current, typ = device.read(name)
                if typ != item['type']:
                    raise RuntimeError('тип изменился')
                if current != item['current']:
                    _set_checked(device, name, item['current'], item['type'], audit, events)
            except (OSError, RuntimeError) as restore_err:
                # Не ослаблять защиту, если предыдущий шаг возврата неизвестен.
                events.append(('restore_failed', name, str(restore_err)))
                raise TransactionError(str(err), 'restore_unconfirmed', events) from restore_err
        try:
            device.safety_check()
            _verify(device, params, CHECK)
        except (OSError, RuntimeError) as verify_err:
            raise TransactionError(str(err), 'restore_unconfirmed', events) from verify_err
        raise TransactionError(str(err), 'restored', events) from err


def restore(device, plan, snapshot, digest, audit):
    """Вернуть исходные значения в обратном порядке с проверкой каждого шага."""
    items, params = _prepare(plan, snapshot, digest)
    events = []
    try:
        device.safety_check()
        expected = {name: dict(params[name]) for name in CHECK}
        for name in ORDER:
            expected[name]['value'] = items[name]['proposed']
        _verify(device, expected, CHECK)
        for name in reversed(ORDER):
            item = items[name]
            _set_checked(device, name, item['current'], item['type'], audit, events)
        device.safety_check()
        _verify(device, params, CHECK)
        return {'status': 'restored', 'events': tuple(events)}
    except (OSError, RuntimeError) as err:
        raise TransactionError(str(err), 'restore_unconfirmed', events) from err
