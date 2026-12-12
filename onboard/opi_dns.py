#!/usr/bin/env python3
"""Настраивает DNS Orange Pi через NetworkManager без изменения Ethernet."""

import glob
import os
import subprocess
import sys
from pathlib import Path

CONFIG = Path('/etc/NetworkManager/conf.d/90-opi-esp-dns.conf')
RESOLVER = Path('/etc/resolv.conf')
BACKUP = Path('/home/work/AI_Video_Map1/tmp/opi_resolv.pre_dns')
CONTENT = '[global-dns-domain-*]\nservers=192.168.20.1,1.1.1.1\n'


def command(args, timeout=15):
    """Выполняет команду с контролем ошибки и времени."""
    return subprocess.run(args, check=True, timeout=timeout, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def check_board():
    """Проверяет модель платы, температуру и активную PPP-связь."""
    if Path('/proc/device-tree/model').read_bytes().rstrip(b'\0') != b'Orange Pi 5':
        raise RuntimeError('SSH подключён не к Orange Pi 5')
    temperatures = []
    for path in glob.glob('/sys/class/thermal/thermal_zone*/temp'):
        try:
            temperatures.append(int(Path(path).read_text().strip()) / 1000)
        except (OSError, ValueError):
            continue
    if not temperatures or max(temperatures) >= 65:
        raise RuntimeError('температура не прочитана или достигла 65 °C')
    print('[Температура] %.1f C' % max(temperatures), flush=True)
    link = command(['ip', '-4', 'addr', 'show', 'dev', 'ppp0']).stdout
    if 'inet 192.168.11.2 peer 192.168.11.1' not in link:
        raise RuntimeError('ожидаемая связь PPP не работает')


def reload_dns():
    """Перечитывает DNS-конфигурацию, не перезапуская сетевые службы."""
    command(['nmcli', 'general', 'reload', 'conf,dns-rc'], timeout=20)


def check_conflicts():
    """Не затрагивает существующие глобальные DNS-настройки владельца."""
    paths = [Path('/etc/NetworkManager/NetworkManager.conf'),
             Path('/var/lib/NetworkManager/NetworkManager-intern.conf')]
    paths += sorted(Path('/etc/NetworkManager/conf.d').glob('*.conf'))
    paths += sorted(Path('/run/NetworkManager/conf.d').glob('*.conf'))
    paths += sorted(Path('/usr/lib/NetworkManager/conf.d').glob('*.conf'))
    for path in paths:
        if path == CONFIG or not path.is_file():
            continue
        for line in path.read_text().splitlines():
            if line.strip().lower().startswith('[global-dns'):
                raise RuntimeError('глобальный DNS уже настроен в ' + str(path))
    if CONFIG.exists() and CONFIG.read_text() != CONTENT:
        raise RuntimeError('существующий файл отличается; не перезаписываю: ' + str(CONFIG))


def install():
    """Сохраняет прежний resolver и устанавливает DNS с автоматическим откатом при ошибке."""
    check_board()
    check_conflicts()
    if not RESOLVER.is_file() or RESOLVER.is_symlink():
        raise RuntimeError('неожиданный формат /etc/resolv.conf; DNS не изменён')
    if not BACKUP.exists():
        with BACKUP.open('xb') as output:
            output.write(RESOLVER.read_bytes())
        os.chmod(BACKUP, 0o600)
    print('[Откат] Состояние resolver до настройки: ' + str(BACKUP), flush=True)
    created = False
    try:
        if not CONFIG.exists():
            with CONFIG.open('x', encoding='utf-8') as output:
                output.write(CONTENT)
            os.chmod(CONFIG, 0o644)
            created = True
        reload_dns()
        names = command(['getent', 'ahostsv4', 'example.com'], timeout=20).stdout
        if not names.strip():
            raise RuntimeError('DNS не вернул адрес example.com')
        print('[DNS] Имена разрешаются: домашний роутер и резервный DNS настроены.', flush=True)
        check_board()
    except Exception:
        if created and CONFIG.exists() and CONFIG.read_text() == CONTENT:
            CONFIG.unlink()
            try:
                reload_dns()
                print('[ОТКАТ] Новый DNS-файл удалён, прежняя конфигурация возвращена.', flush=True)
            except Exception as error:
                print('[ОШИБКА ОТКАТА] ' + str(error), file=sys.stderr, flush=True)
        raise


def rollback():
    """Удаляет только созданную проектом настройку DNS и перечитывает прежнюю."""
    check_board()
    if not CONFIG.is_file() or CONFIG.read_text() != CONTENT:
        raise RuntimeError('наш файл DNS отсутствует или изменён; откат остановлен')
    CONFIG.unlink()
    reload_dns()
    print('[ОТКАТ] Убрана только настройка DNS проекта; NetworkManager перечитан.', flush=True)


if __name__ == '__main__':
    try:
        if os.geteuid() != 0:
            raise RuntimeError('запустите через sudo из ./run')
        if sys.argv[1:] == ['install']:
            install()
        elif sys.argv[1:] == ['rollback']:
            rollback()
        else:
            raise RuntimeError('неизвестное действие DNS')
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print('[ОШИБКА] ' + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
