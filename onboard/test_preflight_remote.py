"""Проверки удалённого просмотра бортового теста без реального запуска."""

import io
import hashlib
import json
from types import SimpleNamespace
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import preflight_remote as remote


class RemoteTest(unittest.TestCase):
    """Проверить передачу наблюдения и обработку аварийного результата."""

    def hashes(self):
        """Вычислить настоящие хеши файлов бортовой программы."""
        return {name: hashlib.sha256((remote.ROOT / 'onboard' / name).read_bytes()).hexdigest()
                for name in remote.FILES}

    def test_deploy_skips_copy_only_when_all_hashes_match(self):
        """Полное совпадение не запускает SCP, но проверяет блокировку и все файлы."""
        with patch.object(remote, 'ssh', return_value=json.dumps(self.hashes())) as ssh, \
             patch.object(remote.subprocess, 'run') as copy, redirect_stdout(io.StringIO()):
            remote.deploy('host')
        ssh.assert_called_once()
        copy.assert_not_called()
        self.assertIn('board.lock', ' '.join(ssh.call_args.args[1]))
        self.assertTrue(all(name in ssh.call_args.args[1] for name in remote.FILES))

    def test_changed_or_missing_files_are_copied_and_rechecked(self):
        """При отличии выполняется полное копирование и повторная сверка."""
        expected = self.hashes()
        changed = dict(expected)
        changed[remote.FILES[0]] = None
        result = SimpleNamespace(returncode=0, stderr='')
        with patch.object(remote, 'ssh', side_effect=[json.dumps(changed), json.dumps(expected)]) as ssh, \
             patch.object(remote.subprocess, 'run', return_value=result) as copy, \
             redirect_stdout(io.StringIO()):
            remote.deploy('host')
        self.assertEqual(ssh.call_count, 2)
        self.assertEqual(copy.call_args.args[0][0], 'scp')

    def test_copy_is_rejected_if_readback_differs(self):
        """Несовпадение после копирования не позволяет продолжить запуск."""
        changed = self.hashes()
        changed[remote.FILES[0]] = None
        result = SimpleNamespace(returncode=0, stderr='')
        with patch.object(remote, 'ssh', return_value=json.dumps(changed)), \
             patch.object(remote.subprocess, 'run', return_value=result), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                remote.deploy('host')

    def test_busy_or_unreadable_board_never_copies(self):
        """При занятой блокировке или ошибке чтения не запускать SCP."""
        with patch.object(remote, 'ssh', side_effect=RuntimeError('занято')), \
             patch.object(remote.subprocess, 'run') as copy:
            with self.assertRaises(RuntimeError):
                remote.deploy('host')
        copy.assert_not_called()

    def test_incomplete_remote_hash_list_never_copies(self):
        """Повреждённый или неполный ответ не считается основанием для запуска."""
        with patch.object(remote, 'ssh', return_value=json.dumps({remote.FILES[0]: None})), \
             patch.object(remote.subprocess, 'run') as copy:
            with self.assertRaises(RuntimeError):
                remote.deploy('host')
        copy.assert_not_called()

    def test_skip_motor_tests_is_sent_to_board(self):
        """Параметр пропуска доходит до бортового процесса через SSH."""
        result = SimpleNamespace(returncode=0, stdout='123\n', stderr='')
        with patch.object(remote.subprocess, 'run', return_value=result) as process, \
             redirect_stdout(io.StringIO()):
            remote.launch('host', 'a' * 32, after_motors=True)
        self.assertIn('--after-motors', process.call_args.args[0][-1])

    def test_watch_passes_current_observation_to_board(self):
        """Один ответ передаётся только для текущего токена этапа."""
        run = 'a' * 32
        waiting = {'run_id': run, 'phase': 'waiting', 'token': 'token', 'prompt': 'Какой мотор?'}
        complete = {'run_id': run, 'phase': 'complete'}
        outputs = [{'offset': 0, 'text': '', 'state': waiting, 'rc': None},
                   {'offset': 0, 'text': '', 'state': complete, 'rc': 0}]
        with patch.object(remote, 'poll', side_effect=outputs), patch.object(remote.time, 'sleep'), \
             patch('builtins.input', return_value='правый передний'), \
             patch.object(remote, 'ssh', return_value='') as ssh, redirect_stdout(io.StringIO()):
            self.assertEqual(remote.watch('host', run), 0)
        self.assertIn('--confirm', ssh.call_args.args[1])
        self.assertIn('token', ssh.call_args.args[1])
        self.assertIn('правый передний', ssh.call_args.args[1])

    def test_guard_output_is_not_lost_after_parent_ends(self):
        """Дождаться позднего подтверждения DISARM аварийным процессом."""
        run = 'b' * 32
        state = {'run_id': run, 'phase': 'arm_throttle_yaw'}
        outputs = [{'offset': 1, 'text': 'Ошибка\n', 'state': state, 'rc': 137},
                   {'offset': 2, 'text': '[ЗАЩИТА] Полётник подтвердил DISARM.\n', 'state': state, 'rc': 137}]
        output = io.StringIO()
        with patch.object(remote, 'poll', side_effect=outputs), patch.object(remote.time, 'sleep'), \
             redirect_stdout(output):
            self.assertEqual(remote.watch('host', run), 137)
        self.assertIn('Полётник подтвердил DISARM', output.getvalue())
        self.assertNotIn('DISARM не подтверждён: отключи аккумулятор', output.getvalue())


if __name__ == '__main__':
    unittest.main()
