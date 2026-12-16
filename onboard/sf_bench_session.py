"""Подготовка одной транзакции SF: нет CLI и автоматического запуска."""

import hashlib
import json
from sf_transaction import apply, restore, TransactionError
from sf_bench_adapter import PARAM_TYPES


def run(device, audit, snapshot_bytes, plan, operation):
    """Проверить хеш снимка и синхронно журналировать начало и итог операции."""
    if operation not in ('apply', 'restore'):
        raise ValueError('неизвестная операция')
    digest = hashlib.sha256(snapshot_bytes).hexdigest()
    if digest != plan.get('source_sha256'):
        raise ValueError('хеш файла снимка не соответствует плану')
    snapshot = json.loads(snapshot_bytes)
    changes = plan.get('changes', [])
    if not isinstance(changes, list) or {item.get('name') for item in changes} != set(PARAM_TYPES):
        raise ValueError('план не содержит ровно четыре параметра стенда')
    if any(item.get('type') != PARAM_TYPES[item['name']] for item in changes):
        raise ValueError('тип параметра не соответствует проверенному профилю стенда')
    audit.record('transaction_begin', {'operation': operation, 'snapshot_sha256': digest})
    try:
        action = apply if operation == 'apply' else restore
        result = action(device, plan, snapshot, digest, audit.audit)
    except TransactionError as err:
        try:
            audit.record('transaction_end', {'operation': operation, 'status': err.status,
                                             'error': str(err)})
        except OSError as log_err:
            raise TransactionError(f'{err}; итог не записан: {log_err}', err.status, err.events) from err
        raise
    try:
        audit.record('transaction_end', {'operation': operation, 'status': result['status']})
    except OSError as err:
        raise TransactionError(f'итог не записан: {err}', 'audit_unconfirmed', result['events']) from err
    return result
