#!/usr/bin/env python3
"""Проверка и отдельная согласованная запись приложения TBF81 без mass erase."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import tempfile
import zlib
from pathlib import Path

import flash_tbf81_uart_diag as original


def load_image(manifest_path: Path, expected_sha: str) -> bytes:
    """Проверяет цель, точный хеш, контрольную сборку и соответствие APJ/BIN."""
    manifest_path = manifest_path.resolve(strict=True)
    if not manifest_path.is_relative_to(original.TMP_DIR.resolve()):
        raise RuntimeError('Манифест должен находиться в tmp проекта')
    if not re.fullmatch(r'[0-9a-f]{64}', expected_sha):
        raise RuntimeError('Нужен полный SHA-256 образа')
    values = {}
    for line in manifest_path.read_text(encoding='utf-8').splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            if key in values:
                raise RuntimeError(f'Повтор ключа манифеста: {key}')
            values[key] = value
    required = {
        'board': original.BOARD_NAME, 'board_id': str(original.BOARD_ID),
        'source_commit': 'd9c5097c3d8333435712ffed86bca8ce00c4bb46',
        'imu_candidate': 'ROTATION_PITCH_180', 'flashed': 'no',
        'baseline_matches_installed': 'true',
        'installed_build_sha256': original.KNOWN_GOOD_APP_SHA256,
        'baseline_sha256': original.KNOWN_GOOD_APP_SHA256,
        'candidate_sha256': expected_sha,
    }
    if any(values.get(k) != v for k, v in required.items()):
        raise RuntimeError('Манифест не соответствует проверенной исходной сборке или запрошенному образу')
    image_path = Path(values.get('bin', '')).resolve(strict=True)
    apj_path = Path(values.get('apj', '')).resolve(strict=True)
    root = manifest_path.parent
    if not image_path.is_relative_to(root) or not apj_path.is_relative_to(root):
        raise RuntimeError('Образ находится вне каталога данной сборки')
    data = image_path.read_bytes()
    if len(data) != int(values.get('size', '-1')) or not 0 < len(data) <= original.APP_LIMIT:
        raise RuntimeError('Размер BIN неверен или выходит за область приложения')
    if hashlib.sha256(data).hexdigest() != expected_sha:
        raise RuntimeError('SHA-256 BIN не совпадает с явно указанным хешем')
    apj = json.loads(apj_path.read_text(encoding='utf-8'))
    if apj.get('board_id') != original.BOARD_ID or apj.get('image_size') != len(data):
        raise RuntimeError('Board ID или размер APJ не совпадают')
    if zlib.decompress(base64.b64decode(apj['image'], validate=True)) != data:
        raise RuntimeError('APJ и BIN содержат разные данные')
    print(f'[Образ] {image_path}; {len(data)} байт; SHA-256 {expected_sha}')
    return data


def verify_sector_geometry(listing: str) -> None:
    """Проверяет карту стираемых секторов и границу области параметров."""
    matching = [line for line in listing.splitlines()
                if f'[{original.USB_ID}]' in line and f'path="{original.USB_PATH}"' in line
                and 'alt=0' in line and f'serial="{original.USB_SERIAL}"' in line
                and 'name="@Internal Flash' in line]
    if len(matching) != 1:
        raise RuntimeError('Не найден единственный ожидаемый ROM DFU')
    match = re.search(r'name="@Internal Flash\s*/(0x[0-9A-Fa-f]+)/([^\"]+)"', matching[0])
    if not match or int(match.group(1), 16) != original.FLASH_BASE:
        raise RuntimeError('Неверная база внутренней Flash')
    descriptors = match.group(2).split(',')
    sectors = []
    for entry in descriptors:
        part = re.fullmatch(r'\s*(\d+)\*(\d+)([KkMm])([a-g])\s*', entry)
        if part is None:
            raise RuntimeError(f'Неизвестный сектор DFU: {entry}')
        count, size, unit, access = part.groups()
        if access != 'g':
            raise RuntimeError(f'Сектор не имеет полного доступа чтения/стирания/записи: {entry}')
        sectors.extend([int(size) * (1024 if unit.lower() == 'k' else 1024 * 1024)] * int(count))
    cursor = 0
    boundaries = {0}
    for size in sectors:
        cursor += size
        boundaries.add(cursor)
    expected_sectors = [16 * 1024] * 4 + [64 * 1024] + [128 * 1024] * 7
    if sectors != expected_sectors or cursor != original.FLASH_SIZE or original.APP_LIMIT not in boundaries:
        raise RuntimeError('Размер Flash или граница параметров не совпадают с картой секторов')
    print('[Геометрия] 1 МиБ; граница параметров 0x080C0000 совпадает с границей секторов.')


def write_application(data: bytes, scratch: Path) -> None:
    """Записывает только 768 КиБ приложения и проверяет всю Flash чтением."""
    original.verify_dfu()
    verify_sector_geometry(original.run_command(['dfu-util', '--list']))
    before_path, second_path = scratch / 'before.bin', scratch / 'before-check.bin'
    app_path, result_path = scratch / 'app.bin', scratch / 'after.bin'
    original.read_flash(before_path)
    original.read_flash(second_path)
    before = before_path.read_bytes()
    if before != second_path.read_bytes():
        raise RuntimeError('Два чтения Flash различаются: запись не выполнялась')
    original.verify_current_app(before)
    image = data + bytes([0xFF]) * (original.APP_LIMIT - len(data))
    app_path.write_bytes(image)
    app_path.chmod(0o600)
    original.verify_dfu()
    verify_sector_geometry(original.run_command(['dfu-util', '--list']))
    # Без mass-erase: dfu-util стирает только секторы, покрываемые файлом.
    original.run_command([
        'dfu-util', '--device', original.USB_ID, '--path', original.USB_PATH,
        '--serial', original.USB_SERIAL, '--alt', '0',
        '--dfuse-address', f'0x{original.FLASH_BASE:08X}', '--download', str(app_path),
    ])
    original.verify_dfu()
    original.read_flash(result_path)
    result = result_path.read_bytes()
    if result[:original.APP_LIMIT] != image:
        raise RuntimeError('Область приложения не совпала; полётник оставлен в DFU')
    if result[original.APP_LIMIT:] != before[original.APP_LIMIT:]:
        raise RuntimeError('Область параметров изменилась; полётник оставлен в DFU')
    original.write_receipt(scratch / 'result.txt', [
        f'Образ SHA-256: {hashlib.sha256(data).hexdigest()}',
        f'Полная Flash до записи: {before_path}',
        f'Контрольное чтение Flash до записи: {second_path}',
        f'Полная Flash после записи: {result_path}',
        'Результат: приложение совпало; параметры 0x080C0000..0x080FFFFF сохранены побайтно.',
        'Контроллер оставлен в ROM DFU; работу прошивки ещё требуется проверить.',
    ])
    print('[ГОТОВО] Приложение и параметры сверены; контроллер остаётся в DFU.')


def main() -> int:
    """Без --execute выполняет только проверку файлов; запись требует явного запуска."""
    parser = argparse.ArgumentParser(description='Проверка и согласованная запись образа осей TBF81.')
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--execute', action='store_true', help='записать образ после всех проверок')
    args = parser.parse_args()
    image = load_image(args.manifest, args.sha256)
    if not args.execute:
        print('[Проверка] Только файлы; к полётнику не обращались и ничего не записывали.')
        return 0
    folder = Path(tempfile.mkdtemp(prefix='tbf81-axis-flash-', dir=original.TMP_DIR))
    folder.chmod(0o700)
    write_application(image, folder)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f'[ОШИБКА] {error}', file=sys.stderr)
        sys.exit(1)
