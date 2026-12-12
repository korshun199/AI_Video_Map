#!/usr/bin/env python3
"""Архивирование настроек подключения доступных устройств без sudo."""

import base64
import datetime as dt
import getpass
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(globals().get('__file__', '.')).resolve().parent
LIMIT = 2 * 1024 * 1024


def call(args, *, input_data=None, timeout=12):
    """Выполняет диагностическую команду, не печатая её секретный вывод."""
    try:
        proc = subprocess.run(args, input=input_data, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout, check=False)
        if proc.returncode:
            return None, 'код %s' % proc.returncode
        if len(proc.stdout) > LIMIT:
            return None, 'превышен лимит размера'
        return proc.stdout, None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, type(exc).__name__


def add_file(files, warnings, archive_name, path):
    """Добавляет только обычный доступный файл ограниченного размера."""
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            return
        if path.stat().st_size > LIMIT:
            warnings.append('%s: слишком большой файл' % archive_name)
            return
        files[archive_name] = path.read_bytes()
    except (OSError, PermissionError):
        warnings.append('%s: нет доступа к файлу' % archive_name)


def linux_collect():
    """Собирает сетевые конфигурации и ключи текущего Linux-пользователя."""
    files, warnings = {}, []
    commands = {
        'host.txt': ['hostnamectl', '--static'],
        'ip-address.json': ['ip', '-j', 'address'],
        'ip-route.json': ['ip', '-j', 'route', 'show', 'table', 'all'],
        'devices.txt': ['nmcli', '-f', 'DEVICE,TYPE,STATE,CONNECTION', 'device', 'status'],
        'profiles.txt': ['nmcli', '-t', '--escape', 'yes', '-f', 'UUID,NAME,TYPE,DEVICE', 'connection', 'show'],
        'usb.txt': ['lsusb'],
        'bluetooth.txt': ['bluetoothctl', 'devices', 'Paired'],
    }
    for name, args in commands.items():
        data, error = call(args, timeout=4 if name == 'bluetooth.txt' else 12)
        if error:
            warnings.append('%s: команда недоступна (%s)' % (name, error))
        else:
            files[name] = data
    uuids, error = call(['nmcli', '-t', '-f', 'UUID', 'connection', 'show'])
    if error:
        warnings.append('Профили NetworkManager: список недоступен')
    else:
        for uid in uuids.decode('utf-8', 'replace').splitlines():
            if not re.fullmatch(r'[0-9a-fA-F-]{36}', uid):
                warnings.append('Обнаружен неожиданный идентификатор профиля')
                continue
            data, error = call(['nmcli', '--show-secrets', 'connection', 'show', 'uuid', uid])
            if error:
                warnings.append('Профиль %s: не удалось прочитать' % uid)
            else:
                files['networkmanager/%s.txt' % uid] = data
    warnings.append('Пароли NetworkManager сохранены только если система разрешила их чтение без sudo')

    home = Path.home()
    # Алиасы SSH и другие настройки оболочки нужны для восстановления доступа.
    add_file(files, warnings, 'shell/bashrc', home / '.bashrc')
    ssh = home / '.ssh'
    if ssh.is_dir():
        for path in sorted(ssh.iterdir()):
            if path.name in {'config', 'known_hosts', 'known_hosts.old', 'authorized_keys'} or path.name.startswith('id_'):
                add_file(files, warnings, 'ssh/' + path.name, path)
    else:
        warnings.append('Каталог SSH текущего пользователя не найден')
    for name in ('adbkey', 'adbkey.pub', 'adb_known_hosts'):
        add_file(files, warnings, 'android/' + name, home / '.android' / name)
    for path in (Path('/etc/NetworkManager/NetworkManager.conf'),
                 Path('/etc/resolv.conf'), Path('/etc/hosts'),
                 Path('/boot/orangepiEnv.txt'),
                 Path('/etc/ppp/ip-up.d/opi-esp-wifi'),
                 Path('/etc/systemd/system/opi-esp32-ppp.service')):
        add_file(files, warnings, 'system/' + str(path).lstrip('/'), path)
    for directory, patterns in [('/etc/NetworkManager/conf.d', ('*.conf',)),
                                ('/etc/NetworkManager/system-connections', ('*',)),
                                ('/etc/systemd/network', ('*.network', '*.netdev', '*.link')),
                                ('/etc/netplan', ('*.yaml', '*.yml')),
                                ('/etc/wpa_supplicant', ('*.conf',))]:
        try:
            folder = Path(directory)
            if not folder.exists():
                continue
            # Явная проверка чтения каталога не скрывает отказ glob из-за прав.
            entries = list(folder.iterdir())
            for path in sorted(entries):
                if any(path.match(pattern) for pattern in patterns):
                    add_file(files, warnings, 'system/' + str(path).lstrip('/'), path)
        except OSError:
            warnings.append('%s: нет доступа без sudo' % directory)
    if Path('/var/lib/bluetooth').exists():
        warnings.append('Bluetooth: системные ключи сопряжения могут требовать sudo и не проверялись')
    if Path('/boot/orangepiEnv.txt').exists():
        warnings.append('ESP32: настройки Wi-Fi внутри NVS микроконтроллера отдельно не считывались')
    # Сохраняем состояние подключённых дисплеев, включая выбранные режимы.
    for folder in Path('/sys/class/drm').glob('card*-*'):
        for name in ('status', 'enabled', 'modes', 'edid'):
            add_file(files, warnings, 'display/%s-%s' % (folder.name, name), folder / name)
    # Текущий размер рабочего стола дополняет список поддерживаемых режимов.
    display_code = ("import ctypes as c; x=c.CDLL('libX11.so.6'); "
                    "x.XOpenDisplay.argtypes=[c.c_char_p]; x.XOpenDisplay.restype=c.c_void_p; "
                    "x.XDefaultScreen.argtypes=[c.c_void_p]; x.XDefaultScreen.restype=c.c_int; "
                    "x.XDisplayWidth.argtypes=[c.c_void_p,c.c_int]; x.XDisplayHeight.argtypes=[c.c_void_p,c.c_int]; "
                    "d=x.XOpenDisplay(None); assert d; s=x.XDefaultScreen(d); "
                    "print('%sx%s' % (x.XDisplayWidth(d,s),x.XDisplayHeight(d,s)))")
    display, error = call(['env', 'DISPLAY=' + os.environ.get('DISPLAY', ':0'),
                           'python3', '-c', display_code], timeout=4)
    if not error:
        files['display/screen.txt'] = display
    return files, warnings


def root_collect():
    """Собирает защищённые сетевые файлы и ключи сопряжения Bluetooth."""
    files, warnings = {}, []
    if os.geteuid() != 0:
        return files, ['Защищённые файлы: нет прав администратора']
    for directory in ('/etc/NetworkManager/system-connections', '/etc/netplan',
                      '/etc/wpa_supplicant', '/var/lib/bluetooth'):
        folder = Path(directory)
        if not folder.is_dir():
            continue
        try:
            for path in sorted(folder.rglob('*')):
                # Ссылки не обходим: архив должен содержать только сетевые данные.
                if path.is_file() and not path.is_symlink():
                    add_file(files, warnings, 'system/' + str(path).lstrip('/'), path)
        except OSError:
            warnings.append('%s: не удалось прочитать каталог' % directory)
    # Пароль и другие настройки PPP могут быть доступны только администратору.
    add_file(files, warnings, 'system/etc/ppp/peers/opi-esp32-wifi',
             Path('/etc/ppp/peers/opi-esp32-wifi'))
    return files, warnings


def aliases():
    """Находит SSH-адреса Orange Pi и MiniBOOK в пользовательском bashrc."""
    data, error = call(['bash', '-ic', 'alias ssh_orange_pi5 ssh_mini_linux'], timeout=8)
    found = {}
    if error:
        return found
    for line in data.decode('utf-8', 'replace').splitlines():
        try:
            parts = shlex.split(line)
            name, value = parts[1].split('=', 1)
            cmd = shlex.split(value)
            if len(cmd) == 2 and cmd[0] == 'ssh' and re.fullmatch(r'[A-Za-z0-9_.@:-]+', cmd[1]):
                found[name] = cmd[1]
        except (ValueError, IndexError):
            continue
    return found


def esp_ssh_arguments():
    """Безопасно читает наш алиас SSH через ESP32, сохраняя проверку ключа платы."""
    data, error = call(['bash', '-ic', 'alias ssh_esp'], timeout=8)
    if error:
        return None
    try:
        parts = shlex.split(data.decode('utf-8', 'replace').strip())
        name, value = parts[1].split('=', 1)
        cmd = shlex.split(value)
        if (name == 'ssh_esp' and len(cmd) == 4 and cmd[0:2] == ['ssh', '-o']
                and re.fullmatch(r'HostKeyAlias=[A-Za-z0-9_.:-]+', cmd[2])
                and re.fullmatch(r'[A-Za-z0-9_.-]+@[A-Za-z0-9_.:-]+', cmd[3])):
            return cmd[1:]
    except (ValueError, IndexError):
        pass
    return None


def android_collect(serial):
    """Собирает доступные сетевые свойства Android через ADB, не получая root."""
    files, warnings = {}, []
    commands = {
        'identity.txt': ['shell', 'getprop', 'ro.product.model'],
        'android-version.txt': ['shell', 'getprop', 'ro.build.version.release'],
        'network.txt': ['shell', 'ip', '-brief', 'address'],
        'routes.txt': ['shell', 'ip', 'route'],
        'wifi-profiles.txt': ['shell', 'cmd', 'wifi', 'list-networks'],
    }
    for name, args in commands.items():
        data, error = call(['adb', '-s', serial] + args, timeout=10)
        if error:
            warnings.append('%s: недоступно (%s)' % (name, error))
        else:
            files[name] = data
    warnings.append('Android: сохранённые Wi-Fi пароли и системные ключи не доступны через обычный ADB без root')
    return files, warnings


def write_archive(groups, warnings, source_archive=None):
    """Пишет единственный локальный архив с закрытыми правами доступа."""
    save = ROOT / 'saves'
    save.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    path = save / ('links-' + stamp + '.tar.gz')
    manifest = {'created': dt.datetime.now().astimezone().isoformat(),
                'encrypted': False, 'devices': sorted(groups), 'warnings': warnings}
    if source_archive:
        manifest['based_on'] = source_archive
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as out, tarfile.open(fileobj=out, mode='w:gz') as archive:
        for device, files in sorted(groups.items()):
            for name, content in sorted(files.items()):
                item = tarfile.TarInfo('%s/%s' % (device, name))
                item.mode = 0o600
                item.size = len(content)
                item.mtime = int(dt.datetime.now().timestamp())
                archive.addfile(item, io.BytesIO(content))
        data = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8') + b'\n'
        item = tarfile.TarInfo('manifest.json')
        item.mode = 0o600
        item.size = len(data)
        archive.addfile(item, io.BytesIO(data))
    return path


def orange_only():
    """Создаёт новый архив на основе последнего, добавляя файлы Orange Pi."""
    candidates = sorted((ROOT / 'saves').glob('links-*.tar.gz'))
    if not candidates:
        print('[ОШИБКА] Сначала создайте обычный архив ./run links', file=sys.stderr)
        return 1
    previous = candidates[-1]
    try:
        groups = {}
        with tarfile.open(previous, 'r:gz') as old:
            manifest = json.load(old.extractfile('manifest.json'))
            for item in old.getmembers():
                if item.name == 'manifest.json':
                    continue
                parts = Path(item.name).parts
                if (not item.isfile() or len(parts) < 2 or '..' in parts or
                        item.name.startswith('/') or item.size > LIMIT or parts[0] not in manifest['devices']):
                    raise ValueError('недопустимый элемент архива')
                groups.setdefault(parts[0], {})['/'.join(parts[1:])] = old.extractfile(item).read()
        if 'orange' not in groups:
            raise ValueError('в исходном архиве нет Orange Pi')
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
        print('[ОШИБКА] Не удалось безопасно прочитать исходный архив', file=sys.stderr)
        return 1
    target = aliases().get('ssh_orange_pi5')
    if not target:
        print('[ОШИБКА] Алиас ssh_orange_pi5 не найден', file=sys.stderr)
        return 1
    try:
        password = getpass.getpass('[orange] Пароль sudo Orange Pi: ')
    except (EOFError, OSError):
        print('[ОШИБКА] Пароль sudo не введён', file=sys.stderr)
        return 1
    if not password:
        print('[ОШИБКА] Пароль sudo Orange Pi не введён', file=sys.stderr)
        return 1
    source = base64.b64encode(Path(__file__).read_bytes()).decode('ascii')
    code = "exec(compile(__import__('base64').b64decode('%s'), 'links.py', 'exec'))" % source
    command = "sudo -S -p '' python3 -c %s --linux-root" % shlex.quote(code)
    data, error = call(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                        '-o', 'StrictHostKeyChecking=yes', target, command],
                       input_data=(password + '\n').encode(), timeout=45)
    del password
    if error:
        print('[ОШИБКА] Orange Pi: sudo не дал доступ (%s)' % error, file=sys.stderr)
        return 1
    try:
        result = json.loads(data)
        protected = {k: base64.b64decode(v, validate=True) for k, v in result['files'].items()}
        groups['orange'].update(protected)
        warnings = [w for w in manifest['warnings'] if w not in (
            'orange: защищённые файлы пропущены владельцем',
            'orange: Bluetooth: системные ключи сопряжения могут требовать sudo и не проверялись')
            and not any(w == 'orange: %s: нет доступа к файлу' % name for name in protected)]
        warnings.extend('orange: ' + w for w in result['warnings'])
        path = write_archive(groups, warnings, previous.name)
    except (OSError, ValueError, KeyError, TypeError):
        print('[ОШИБКА] Не удалось дополнить архив', file=sys.stderr)
        return 1
    print('[orange] Защищённые файлы собраны: %d' % len(protected))
    print('[ГОТОВО] Новый архив: %s' % path)
    print('[НЕПОЛНО] Замечаний: %d. Полный список — manifest.json в архиве.' % len(warnings))
    return 0


def main():
    """Собирает локальный компьютер, два SSH-узла и найденные ADB-устройства."""
    if sys.argv[1:] == ['--linux']:
        files, warnings = linux_collect()
        print(json.dumps({'files': {k: base64.b64encode(v).decode('ascii') for k, v in files.items()},
                          'warnings': warnings}, ensure_ascii=False))
        return 0
    if sys.argv[1:] == ['--linux-root']:
        files, warnings = root_collect()
        print(json.dumps({'files': {k: base64.b64encode(v).decode('ascii') for k, v in files.items()},
                          'warnings': warnings}, ensure_ascii=False))
        return 0 if os.geteuid() == 0 else 1
    if sys.argv[1:] == ['--orange-only']:
        return orange_only()
    use_sudo = sys.argv[1:] == ['--sudo']
    if sys.argv[1:] and not use_sudo:
        print('Использование: ./run links [--sudo|--orange-only]', file=sys.stderr)
        return 2
    groups, warnings = {}, []
    groups['laptop'], found = linux_collect()
    warnings.extend('laptop: ' + item for item in found)
    # Исходники и конфигурация текущей связи помогают восстановить мост ESP32.
    for name in ('run', 'links.py', 'onboard/opi_wifi.py', 'onboard/opi_dns.py',
                 'onboard/esp_led.py',
                 'onboard/esp_wifi/platformio.ini', 'onboard/esp_wifi/sdkconfig.defaults',
                 'onboard/esp_wifi/sdkconfig.esp32dev', 'onboard/esp_wifi/src/main.c',
                 'onboard/esp_wifi/wiring.md', 'onboard/esp_wifi/README.md'):
        add_file(groups['laptop'], warnings, 'project/' + name, ROOT / name)
    hosts = aliases()
    groups['laptop']['ssh-aliases.json'] = json.dumps(hosts, ensure_ascii=False, indent=2).encode()
    source = Path(__file__).read_bytes()
    connections = {}
    for label, alias in [('orange', 'ssh_orange_pi5'), ('minibook', 'ssh_mini_linux')]:
        target = hosts.get(alias)
        candidates = [[target]] if target else []
        if label == 'orange':
            esp = esp_ssh_arguments()
            if esp:
                candidates.append(esp)
        if not candidates:
            warnings.append('%s: SSH-алиас не найден или имеет неподдерживаемый формат' % label)
            continue
        print('[%s] Сбор по SSH...' % label, flush=True)
        data, error = None, 'нет соединения'
        for connection in candidates:
            data, error = call(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                                '-o', 'StrictHostKeyChecking=yes'] + connection +
                               ['python3', '-', '--linux'], input_data=source, timeout=90)
            if not error:
                connections[label] = connection
                break
        if error:
            warnings.append('%s: недоступен по SSH (%s)' % (label, error))
            continue
        try:
            result = json.loads(data)
            groups[label] = {k: base64.b64decode(v, validate=True) for k, v in result['files'].items()}
            warnings.extend('%s: %s' % (label, w) for w in result['warnings'])
        except (ValueError, KeyError, TypeError):
            warnings.append('%s: некорректный ответ сборщика' % label)
    if use_sudo:
        # Пароль вводит владелец: он передаётся только в stdin sudo и не попадает в архив и лог.
        encoded = base64.b64encode(source).decode('ascii')
        code = "exec(compile(__import__('base64').b64decode('%s'), 'links.py', 'exec'))" % encoded
        for label in ('laptop', 'orange', 'minibook'):
            connection = connections.get(label)
            if label not in groups or (label != 'laptop' and not connection):
                continue
            try:
                password = getpass.getpass('[%s] Пароль sudo (Enter — пропустить): ' % label)
            except (EOFError, OSError):
                warnings.append('%s: пароль sudo не введён' % label)
                continue
            if not password:
                warnings.append('%s: защищённые файлы пропущены владельцем' % label)
                continue
            if connection:
                command = "sudo -S -p '' python3 -c %s --linux-root" % shlex.quote(code)
                args = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                        '-o', 'StrictHostKeyChecking=yes'] + connection + [command]
            else:
                args = ['sudo', '-S', '-p', '', 'python3', '-c', code, '--linux-root']
            data, error = call(args, input_data=(password + '\n').encode(), timeout=90)
            del password
            if error:
                warnings.append('%s: sudo не дал доступ к защищённым файлам (%s)' % (label, error))
                continue
            try:
                result = json.loads(data)
                protected = {k: base64.b64decode(v, validate=True) for k, v in result['files'].items()}
                groups[label].update(protected)
                # Убираем отказ чтения, если тот же файл позднее получен с sudo.
                warnings[:] = [w for w in warnings if not any(
                    w == '%s: %s: нет доступа к файлу' % (label, name) for name in protected)]
                # Успешный сбор заменяет прежнее предупреждение о непроверенных ключах.
                if not any('/var/lib/bluetooth' in w for w in result['warnings']):
                    warnings[:] = [w for w in warnings if w !=
                                   label + ': Bluetooth: системные ключи сопряжения могут требовать sudo и не проверялись']
                warnings.extend('%s: %s' % (label, w) for w in result['warnings'])
                print('[%s] Защищённые файлы собраны: %d' % (label, len(protected)), flush=True)
            except (ValueError, KeyError, TypeError):
                warnings.append('%s: некорректный ответ sudo-сборщика' % label)
    devices, error = call(['adb', 'devices', '-l'])
    active = [] if error else [line.split() for line in devices.decode('utf-8', 'replace').splitlines()
                               if len(line.split()) >= 2 and line.split()[1] == 'device']
    for label, model in [('phone', 'model:TECNO_KL7'), ('modem', 'model:UFI')]:
        matches = [line[0] for line in active if model in line]
        if len(matches) != 1:
            warnings.append('%s: устройство ADB не подключено или обнаружено неоднозначно' % label)
            continue
        print('[%s] Сбор по ADB...' % label, flush=True)
        groups[label], found = android_collect(matches[0])
        warnings.extend('%s: %s' % (label, item) for item in found)
    warnings.append('Параметры полётного контроллера не считывались; сохранено только обнаружение USB на Linux-устройствах')
    try:
        path = write_archive(groups, warnings)
    except OSError as exc:
        print('[ОШИБКА] Не удалось записать архив: %s' % exc, file=sys.stderr)
        return 1
    print('[ГОТОВО] Архив: %s' % path)
    print('[ВАЖНО] Архив содержит пароли и ключи, не зашифрован и доступен владельцу файла.')
    if warnings:
        print('[НЕПОЛНО] Замечаний: %s. Полный список — manifest.json в архиве.' % len(warnings))
        for label in ('laptop', 'orange', 'minibook', 'phone', 'modem'):
            count = sum(item.startswith(label + ':') for item in warnings)
            if count:
                print('[ОГРАНИЧЕНИЕ] %s: %s' % (label, count))
        print('[ОГРАНИЧЕНИЕ] Пароли Wi-Fi телефона без root и параметры полётника отдельно не считывались.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
