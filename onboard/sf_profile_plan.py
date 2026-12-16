#!/usr/bin/env python3
"""Подготовить сухое сравнение одноканального профиля SF; ничего не записывать в полётник."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import uuid


ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'tmp' / 'sf-profile'
# Только исследовательские значения, проверенные в SITL в DISARM.
CANDIDATE = {'FLTMODE_CH': 6, 'FLTMODE1': 4, 'FLTMODE2': 0,
             'FLTMODE3': 0, 'FLTMODE4': 0, 'FLTMODE5': 0, 'FLTMODE6': 0,
             'RC6_OPTION': 0, 'FLTMODE_GCSBLOCK': 16777215}


def make_plan(snapshot, digest):
    """Проверить полноту снимка и рассчитать разницу без соединения с устройством."""
    if snapshot.get('version') != 1 or not isinstance(snapshot.get('params'), list):
        raise ValueError('неизвестный формат снимка')
    rows = snapshot['params']
    count = snapshot.get('count')
    if not isinstance(count, int) or count <= 0 or len(rows) != count:
        raise ValueError('неполный снимок')
    indices = set()
    params = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('неверная запись параметра')
        index, name, value, typ = (row.get(k) for k in ('index', 'name', 'value', 'type'))
        if not isinstance(index, int) or index in indices or not 0 <= index < count:
            raise ValueError('некорректный индекс')
        if not isinstance(name, str) or not name or name in params or not isinstance(typ, int):
            raise ValueError('неверное имя или тип параметра')
        if not isinstance(value, (float, int)) or not math.isfinite(value):
            raise ValueError('недопустимое значение параметра')
        indices.add(index)
        params[name] = row
    needed = set(CANDIDATE) | {'RC_OPTIONS', 'RC5_OPTION', 'RC_OVERRIDE_TIME', 'FS_THR_ENABLE', 'BATT_MONITOR'}
    if not needed <= params.keys():
        raise ValueError('в снимке отсутствуют обязательные параметры')
    options = params['RC_OPTIONS']['value']
    if options != int(options) or not 0 <= options <= 0x7FFFFF:
        raise ValueError('некорректная маска RC_OPTIONS')
    if params['RC5_OPTION']['value'] != 153:
        raise ValueError('ARM назначен иначе: профиль требует отдельного разбора')
    proposed = dict(CANDIDATE, RC_OPTIONS=int(options) | 2)
    changes = []
    for name, value in proposed.items():
        row = params[name]
        if row['value'] != value:
            changes.append({'name': name, 'current': row['value'], 'proposed': value,
                            'type': row['type']})
    return {'version': 1, 'utc': datetime.now(timezone.utc).isoformat(),
            'source_sha256': digest, 'mode': 'DRY_RUN_ONLY', 'flight_ready': False,
            'changes': changes,
            'restore': [{'name': item['name'], 'value': item['current'], 'type': item['type']} for item in changes],
            'warnings': ['RC override будет запрещён; старый тест виртуальных стиков не работает до восстановления',
                         'радио failsafe и монитор батареи требуют отдельной настройки и проверки',
                         'одноканальная схема проверена лишь в SITL с GPS в DISARM',
                         'профиль не применялся и не допускает полёт']}


def save(plan):
    """Сохранить новый сухой план с закрытым доступом."""
    OUT.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = OUT / ('plan-' + uuid.uuid4().hex + '.json')
    contents = (json.dumps(plan, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode()
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(contents)
        out.flush()
        os.fsync(out.fileno())
    if path.read_bytes() != contents:
        raise RuntimeError('не совпадают записанные данные плана')
    return path


def main():
    """Показать предложенные изменения и путь к сухому плану."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    args = parser.parse_args()
    try:
        raw = args.snapshot.read_bytes()
        plan = make_plan(json.loads(raw), hashlib.sha256(raw).hexdigest())
        path = save(plan)
        for item in plan['changes']:
            print(f"{item['name']}: {item['current']} → {item['proposed']}")
        print(f'[План] {path} (только сравнение; в полётник не записано)')
        return 0
    except (OSError, ValueError, RuntimeError) as err:
        print(f'[ОШИБКА] {err}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
