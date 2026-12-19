#!/usr/bin/env python3
"""Изолированное включение UART4 и проверяемый откат boot-файла Orange Pi 5."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


ROOT = Path('/home/work/AI_Video_Map1')
STORE = ROOT / 'tmp' / 'uart-boot'
CONFIG = Path('/boot/orangepiEnv.txt')
BACKUP = 'orangepiEnv.before'
STATE = 'state.json'
SSH = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
       '-o', 'StrictHostKeyChecking=yes']


def digest(data):
    """Вычислить контрольную сумму исходного или нового файла."""
    return hashlib.sha256(data).hexdigest()


def transform(data):
    """Добавить только uart4-m0, сохранив uart0-m2 и все прочие строки."""
    lines = data.splitlines(keepends=True)
    settings = {}
    for line in lines:
        match = re.fullmatch(rb'[ \t]*(overlay_prefix|fdtfile)[ \t]*=([^#\r\n]*)(?:#[^\r\n]*)?(?:\r?\n)?', line)
        if match:
            settings.setdefault(match.group(1), []).append(match.group(2).strip())
    if (settings.get(b'overlay_prefix') != [b'rk3588'] or
            settings.get(b'fdtfile') != [b'rockchip/rk3588s-orangepi-5.dtb']):
        raise RuntimeError('файл указывает на другую модель или набор overlay')
    positions = []
    for index, line in enumerate(lines):
        match = re.fullmatch(rb'([ \t]*overlays[ \t]*=)([^\r\n]*)(\r?\n)?', line)
        if match:
            positions.append((index, match))
    if len(positions) != 1:
        raise RuntimeError('нужна ровно одна строка overlays; файл не изменён')
    index, match = positions[0]
    body, mark, comment = match.group(2).partition(b'#')
    names = body.split()
    if names.count(b'uart0-m2') != 1 or any(x not in (b'uart0-m2', b'uart4-m0') for x in names):
        raise RuntimeError('набор overlay изменился; сначала нужна проверка совместимости')
    if names.count(b'uart4-m0') > 1:
        raise RuntimeError('uart4-m0 указан несколько раз')
    if b'uart4-m0' in names:
        return data
    trimmed = body.rstrip(b' \t')
    suffix = body[len(trimmed):]
    lines[index] = (match.group(1) + trimmed + b' uart4-m0' + suffix + mark + comment +
                    (match.group(3) or b''))
    return b''.join(lines)


def store_before(folder, data, uuid):
    """Один раз сохранить действующий файл и контрольные суммы для отката."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.is_symlink() or not folder.is_dir():
        raise RuntimeError('каталог копии является ссылкой или недоступен')
    state = {'before': digest(data), 'after': digest(transform(data)),
             'backup': BACKUP, 'uuid': uuid}
    backup, manifest = folder / BACKUP, folder / STATE
    if backup.exists() or manifest.exists():
        if not (backup.is_file() and manifest.is_file() and not backup.is_symlink() and
                not manifest.is_symlink() and backup.read_bytes() == data and
                json.loads(manifest.read_text()) == state):
            raise RuntimeError('существующая копия отличается; не перезаписываю её')
        return state
    for path, content in ((backup, data),
                          (manifest, (json.dumps(state, sort_keys=True) + '\n').encode())):
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, 'wb') as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
    verified, recovered_state = load_before(folder)
    if verified != data or recovered_state != state:
        raise RuntimeError('не удалось сверить созданную копию до записи boot-файла')
    return state


def load_before(folder):
    """Проверить копию и её описание до восстановления."""
    backup, manifest = folder / BACKUP, folder / STATE
    if backup.is_symlink() or manifest.is_symlink():
        raise RuntimeError('копия или её описание являются ссылкой')
    state = json.loads(manifest.read_text())
    data = backup.read_bytes()
    if (set(state) != {'before', 'after', 'backup', 'uuid'} or state['backup'] != BACKUP or
            state['before'] != digest(data) or state['after'] != digest(transform(data)) or
            not re.fullmatch(r'[0-9a-fA-F-]{36}', state['uuid'])):
        raise RuntimeError('контроль копии для восстановления не прошёл')
    return data, state


def atomic_write(path, data, scratch):
    """Атомарно заменить только проверенный boot-файл, сохранив его права."""
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('boot-файл отсутствует или является ссылкой')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_dev != scratch.stat().st_dev:
        raise RuntimeError('boot и временный каталог находятся на разных файловых системах')
    descriptor, name = tempfile.mkstemp(prefix='.uart-', dir=scratch)
    try:
        with os.fdopen(descriptor, 'wb') as out:
            os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
            if (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid()):
                os.fchown(out.fileno(), info.st_uid, info.st_gid)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def install_file(path, folder, expected, uuid):
    """Сохранить текущую конфигурацию и добавить UART4 с проверкой записи."""
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('неожиданный boot-файл')
    before = path.read_bytes()
    if digest(before) != expected:
        raise RuntimeError('boot-файл изменился после подготовки; запись отменена')
    after = transform(before)
    if after == before:
        raise RuntimeError('UART4 уже есть в настройках; повторная запись не нужна')
    state = store_before(folder, before, uuid)
    if digest(path.read_bytes()) != state['before']:
        raise RuntimeError('boot-файл изменился перед записью')
    try:
        atomic_write(path, after, folder)
        if digest(path.read_bytes()) != state['after']:
            raise RuntimeError('запись boot-файла не совпала')
    except Exception:
        if path.is_file() and digest(path.read_bytes()) == state['after']:
            atomic_write(path, before, folder)
        raise
    return state


def restore_file(path, folder, scratch=None):
    """Вернуть исходный файл только если текущий совпал с нашей версией."""
    before, state = load_before(folder)
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('не найден обычный boot-файл')
    current = digest(path.read_bytes())
    if current == state['before']:
        return False
    if current != state['after']:
        raise RuntimeError('boot-файл меняли после UART; автоматический откат запрещён')
    atomic_write(path, before, scratch or folder)
    if digest(path.read_bytes()) != state['before']:
        raise RuntimeError('не удалось сверить восстановленный файл')
    return True


def command(args, timeout=15):
    """Выполнить проверку без оболочки и с ограничением времени."""
    result = subprocess.run(args, capture_output=True, timeout=timeout, check=True)
    return result.stdout


def capture(target):
    """Сохранить резервную копию Orange на ноутбуке до запроса sudo."""
    if not re.fullmatch(r'[A-Za-z0-9._-]+@[A-Za-z0-9._-]+', target):
        raise RuntimeError('неверный SSH-адрес Orange')
    model = command([*SSH, target, "tr -d '\\000' </proc/device-tree/model"]).decode().strip()
    if model != 'Orange Pi 5':
        raise RuntimeError('SSH подключён не к Orange Pi 5')
    data = command([*SSH, target, 'cat /boot/orangepiEnv.txt'])
    uuid = command([*SSH, target, 'findmnt -n -o UUID -T /']).decode().strip()
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', uuid):
        raise RuntimeError('не удалось определить UUID системного раздела Orange')
    state = store_before(STORE, data, uuid)
    print('[Копия] На ноутбуке: ' + str(STORE / BACKUP), flush=True)
    print('[Копия] SHA-256: ' + state['before'], flush=True)
    return state


def check_board(require_ppp=True):
    """Ограничить запись Orange; для установки также проверить UART ESP32."""
    if Path('/proc/device-tree/model').read_bytes().rstrip(b'\0') != b'Orange Pi 5':
        raise RuntimeError('это не Orange Pi 5')
    if require_ppp:
        if Path('/proc/device-tree/serial@fd890000/status').read_bytes().rstrip(b'\0') != b'okay':
            raise RuntimeError('UART0 ESP32 не активен')
        command(['systemctl', 'is-active', '--quiet', 'opi-esp32-ppp.service'])
        kernel = os.uname().release
        overlay = Path('/boot') / ('dtb-' + kernel) / 'rockchip/overlay/rk3588-uart4-m0.dtbo'
        if not overlay.is_file():
            raise RuntimeError('overlay UART4 для текущего ядра отсутствует')


def verify_overlays():
    """В памяти проверить, что UART4 не изменяет работающий UART0."""
    folder = Path('/boot') / ('dtb-' + os.uname().release) / 'rockchip'
    base = str(folder / 'rk3588s-orangepi-5.dtb')
    uart0 = str(folder / 'overlay/rk3588-uart0-m2.dtbo')
    uart4 = str(folder / 'overlay/rk3588-uart4-m0.dtbo')
    descriptors = []
    try:
        for overlays in ([uart0], [uart0, uart4]):
            fd = os.memfd_create('uart-overlay', 0)
            descriptors.append(fd)
            subprocess.run(['fdtoverlay', '-i', base, '-o', '/proc/self/fd/' + str(fd),
                            *overlays], pass_fds=(fd,), capture_output=True, check=True, timeout=10)
        blobs = ['/proc/' + str(os.getpid()) + '/fd/' + str(fd) for fd in descriptors]

        def get(blob, node, key, hexadecimal=False):
            """Прочитать одно свойство собранного дерева устройств."""
            args = ['fdtget'] + (['-tx'] if hexadecimal else []) + [blob, node, key]
            return command(args).decode().strip()

        u0, u4 = '/serial@fd890000', '/serial@feb70000'
        if (get(blobs[0], u0, 'status') != 'okay' or get(blobs[1], u0, 'status') != 'okay' or
                get(blobs[0], u0, 'pinctrl-0', True) != get(blobs[1], u0, 'pinctrl-0', True) or
                get(blobs[1], u4, 'status') != 'okay' or
                get(blobs[1], u4, 'pinctrl-0', True) !=
                get(blobs[1], '/pinctrl/uart4/uart4m0-xfer', 'phandle', True)):
            raise RuntimeError('дерево устройств не сохранило UART0 или не включило UART4_M0')
    finally:
        for fd in descriptors:
            os.close(fd)


def card_restore():
    """Откатить только смонтированную SD с тем же UUID, что у Orange."""
    _, state = load_before(STORE)
    try:
        raw = command(['findmnt', '--json', '--source', 'UUID=' + state['uuid'],
                       '--output', 'TARGET,UUID'])
    except subprocess.CalledProcessError as error:
        raise RuntimeError('SD Orange не найдена среди смонтированных разделов') from error
    mounts = json.loads(raw).get('filesystems', [])
    if len(mounts) != 1 or mounts[0].get('uuid', '').lower() != state['uuid'].lower():
        raise RuntimeError('нужна одна смонтированная SD с UUID Orange')
    root = Path(mounts[0]['target']).resolve(strict=True)
    if root == Path('/') or root.stat().st_dev == Path('/').stat().st_dev:
        raise RuntimeError('выбран системный диск ноутбука; откат запрещён')
    destination = root / 'boot/orangepiEnv.txt'
    if not destination.resolve(strict=True).is_relative_to(root):
        raise RuntimeError('boot-файл выходит за пределы SD')
    scratch = root / 'home/work/AI_Video_Map1/tmp/uart-boot'
    if not scratch.resolve(strict=True).is_relative_to(root):
        raise RuntimeError('каталог восстановления выходит за пределы SD')
    changed = restore_file(destination, STORE, scratch)
    print('[Откат] SD: ' + ('исходный boot-файл восстановлен' if changed else 'исходный boot-файл уже установлен'))


def perform_root(args):
    """Изменить одну выбранную конфигурацию при исключительной блокировке."""
    if args.action == 'card':
        card_restore()
        return
    check_board(require_ppp=args.action == 'install')
    if args.action == 'install':
        if not args.value or not re.fullmatch(r'[0-9a-f]{64}', args.value):
            raise RuntimeError('не указана контрольная сумма исходного файла')
        if not args.uuid or not re.fullmatch(r'[0-9a-fA-F-]{36}', args.uuid):
            raise RuntimeError('не указан UUID Orange')
        actual_uuid = command(['findmnt', '-n', '-o', 'UUID', '-T', '/']).decode().strip()
        if actual_uuid.lower() != args.uuid.lower():
            raise RuntimeError('UUID системы Orange изменился; запись отменена')
        verify_overlays()
        state = install_file(CONFIG, STORE, args.value, args.uuid)
        print('[UART] UART0 сохранён, UART4 добавлен; запись сверена.', flush=True)
        print('[Откат] Копия Orange: ' + str(STORE / BACKUP), flush=True)
        print('[UART] Контрольная сумма: ' + state['after'], flush=True)
    else:
        changed = restore_file(CONFIG, STORE)
        print('[Откат] ' + ('Исходный boot-файл восстановлен.' if changed else 'Исходный файл уже установлен.'), flush=True)
    print('[Orange Pi] Перезагружаюсь; SSH временно прервётся.', flush=True)
    command(['systemctl', 'reboot'], timeout=15)


def main(argv=None):
    """Подготовить копию, включить UART4 либо восстановить прежнее состояние."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['capture', 'install', 'restore', 'card'])
    parser.add_argument('value', nargs='?')
    parser.add_argument('uuid', nargs='?')
    args = parser.parse_args(argv)
    if args.action == 'capture':
        capture(args.value or '')
        return
    if os.geteuid() != 0:
        raise RuntimeError('нужно запустить действие через ./run и ввести sudo')
    lockpath = ROOT / 'tmp' / 'uart-boot.lock'
    descriptor = os.open(lockpath, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('другая настройка UART ещё выполняется') from error
        perform_root(args)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print('[ОШИБКА] ' + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
