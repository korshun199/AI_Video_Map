"""Проверки изменения и восстановления boot-файла без доступа к оборудованию."""

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import uart_boot


BASE = (b'verbosity=1\noverlay_prefix=rk3588\n'
        b'fdtfile=rockchip/rk3588s-orangepi-5.dtb\n'
        b'overlays=uart0-m2\nrootfstype=ext4\n')
UUID = '01234567-89ab-cdef-0123-456789abcdef'


class UartBootTest(unittest.TestCase):
    """Проверить сохранение работающего UART0 и границы восстановления."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(uart_boot.ROOT) / 'tmp')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = self.root / 'orangepiEnv.txt'
        self.env.write_bytes(BASE)
        self.env.chmod(0o664)
        self.store = self.root / 'backup'

    def install(self):
        """Выполнить операцию на обычном тестовом файле."""
        return uart_boot.install_file(self.env, self.store, uart_boot.digest(BASE), UUID)

    def test_only_uart4_is_added_and_restored_exactly(self):
        """Добавить UART4, сохранить другие байты и восстановить их побайтно."""
        state = self.install()
        expected = BASE.replace(b'overlays=uart0-m2\n', b'overlays=uart0-m2 uart4-m0\n')
        self.assertEqual(self.env.read_bytes(), expected)
        self.assertEqual((self.store / uart_boot.BACKUP).read_bytes(), BASE)
        self.assertEqual(state['after'], uart_boot.digest(expected))
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o664)
        self.assertTrue(uart_boot.restore_file(self.env, self.store))
        self.assertEqual(self.env.read_bytes(), BASE)
        self.assertFalse(uart_boot.restore_file(self.env, self.store))

    def test_original_comments_and_windows_newlines_are_preserved(self):
        """Не менять пробелы, комментарии и другие строки конфигурации."""
        data = BASE.replace(b'overlays=uart0-m2\n', b' overlays = uart0-m2  # existing\r\n')
        expected = data.replace(b' overlays = uart0-m2  #', b' overlays = uart0-m2 uart4-m0  #')
        self.assertEqual(uart_boot.transform(data), expected)

    def test_conflicting_overlay_is_rejected(self):
        """Не занимать контакты UART4, если включён другой overlay."""
        self.env.write_bytes(BASE.replace(b'overlays=uart0-m2', b'overlays=uart0-m2 i2c1-m4'))
        before = self.env.read_bytes()
        with self.assertRaises(RuntimeError):
            uart_boot.install_file(self.env, self.store, uart_boot.digest(before), UUID)
        self.assertEqual(self.env.read_bytes(), before)
        self.assertFalse(self.store.exists())

    def test_missing_or_duplicate_overlay_is_rejected(self):
        """Отказаться, если невозможно однозначно сохранить UART0."""
        for data in (BASE.replace(b'overlays=uart0-m2\n', b''),
                     BASE + b'overlays=uart0-m2\n',
                     BASE.replace(b'overlays=uart0-m2', b'overlays=uart4-m0')):
            with self.subTest(data=data), self.assertRaises(RuntimeError):
                uart_boot.transform(data)

    def test_other_board_or_overlay_prefix_is_rejected(self):
        """Не применять настройки к другой плате или другому дереву устройств."""
        for data in (BASE.replace(b'rk3588\n', b'rk3399\n'),
                     BASE.replace(b'rk3588s-orangepi-5.dtb', b'rk3588s-orangepi-5b.dtb')):
            with self.subTest(data=data), self.assertRaises(RuntimeError):
                uart_boot.transform(data)

    def test_mismatched_hash_stops_before_backup_or_write(self):
        """Не менять файл, если после подготовки он был изменён."""
        with self.assertRaises(RuntimeError):
            uart_boot.install_file(self.env, self.store, '0' * 64, UUID)
        self.assertEqual(self.env.read_bytes(), BASE)
        self.assertFalse(self.store.exists())

    def test_rollback_refuses_later_owner_changes(self):
        """Не затирать настройки, изменённые после включения UART4."""
        self.install()
        changed = self.env.read_bytes() + b'owner-setting=1\n'
        self.env.write_bytes(changed)
        with self.assertRaises(RuntimeError):
            uart_boot.restore_file(self.env, self.store)
        self.assertEqual(self.env.read_bytes(), changed)

    def test_damaged_backup_is_rejected(self):
        """Не восстанавливать изменённую или повреждённую копию."""
        self.install()
        new = self.env.read_bytes()
        (self.store / uart_boot.BACKUP).write_bytes(b'damaged')
        with self.assertRaises(RuntimeError):
            uart_boot.restore_file(self.env, self.store)
        self.assertEqual(self.env.read_bytes(), new)

    def test_existing_different_backup_is_not_overwritten(self):
        """Существующая чужая копия не перезаписывается."""
        self.store.mkdir()
        (self.store / uart_boot.BACKUP).write_bytes(b'old')
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual((self.store / uart_boot.BACKUP).read_bytes(), b'old')
        self.assertEqual(self.env.read_bytes(), BASE)

    def test_symlink_boot_file_is_rejected(self):
        """Не записывать настройки через символическую ссылку."""
        link = self.root / 'link'
        link.symlink_to(self.env)
        with self.assertRaises(RuntimeError):
            uart_boot.install_file(link, self.store, uart_boot.digest(BASE), UUID)
        self.assertEqual(self.env.read_bytes(), BASE)

    def test_recovery_refuses_running_system_root(self):
        """Откат SD не может быть направлен в корень работающей системы."""
        uart_boot.store_before(self.store, BASE, UUID)
        result = json.dumps({'filesystems': [{'target': '/', 'uuid': UUID}]}).encode()
        with patch.object(uart_boot, 'STORE', self.store), patch.object(uart_boot, 'command', return_value=result):
            with self.assertRaisesRegex(RuntimeError, 'системный диск'):
                uart_boot.card_restore()
        self.assertEqual(self.env.read_bytes(), BASE)

    def test_overlay_transform_is_idempotent(self):
        """Повторное вычисление не дублирует UART4."""
        changed = uart_boot.transform(BASE)
        self.assertEqual(uart_boot.transform(changed), changed)

    def test_complete_install_and_restore_with_reboot_stub(self):
        """Выполнить запись и откат с проверкой обеих команд перезапуска."""
        calls = []

        def fake_command(args, timeout=15):
            """Подменить только внешние системные команды тестовой машины."""
            calls.append(args)
            return (UUID + '\n').encode() if args[0] == 'findmnt' else b''

        install = SimpleNamespace(action='install', value=uart_boot.digest(BASE), uuid=UUID)
        restore = SimpleNamespace(action='restore', value=None, uuid=None)
        with patch.object(uart_boot, 'CONFIG', self.env), patch.object(uart_boot, 'STORE', self.store), \
             patch.object(uart_boot, 'check_board'), patch.object(uart_boot, 'verify_overlays'), \
             patch.object(uart_boot, 'command', side_effect=fake_command):
            uart_boot.perform_root(install)
            self.assertIn(b'overlays=uart0-m2 uart4-m0', self.env.read_bytes())
            uart_boot.perform_root(restore)
        self.assertEqual(self.env.read_bytes(), BASE)
        self.assertEqual(calls.count(['systemctl', 'reboot']), 2)

    def test_failed_overlay_validation_never_writes_or_reboots(self):
        """Ошибка модели устройства не должна изменять файл или запускать reboot."""
        args = SimpleNamespace(action='install', value=uart_boot.digest(BASE), uuid=UUID)
        with patch.object(uart_boot, 'CONFIG', self.env), patch.object(uart_boot, 'STORE', self.store), \
             patch.object(uart_boot, 'check_board'), \
             patch.object(uart_boot, 'verify_overlays', side_effect=RuntimeError('conflict')), \
             patch.object(uart_boot, 'command', return_value=(UUID + '\n').encode()) as command:
            with self.assertRaises(RuntimeError):
                uart_boot.perform_root(args)
        self.assertEqual(self.env.read_bytes(), BASE)
        self.assertFalse(self.store.exists())
        self.assertNotIn(['systemctl', 'reboot'], [call.args[0] for call in command.call_args_list])


if __name__ == '__main__':
    unittest.main()
