"""Проверки аварийного процесса в отдельном изолированном процессе."""

import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parent
WORKER = r'''
import os, sys, time
from bench_guard import BenchGuard

class Message:
    base_mode = 0
    def get_srcSystem(self): return 1
    def get_srcComponent(self): return 1

class Mav:
    def rc_channels_override_send(self, *args):
        print('CONTROL', args[4], args[5], flush=True)
    def command_long_send(self, *args):
        print('DISARM', args[4], args[5], flush=True)

class Link:
    mav = Mav()
    def recv_match(self, **kwargs):
        time.sleep(.05)
        return Message()

guard = BenchGuard(Link(), (1, 1), [1500,1500,1000,1500,65535,65535,65535,65535], timeout=1.2)
guard.start()
print('READY', flush=True)
if sys.argv[1] == 'ok':
    guard.beat()
    guard.finish()
    print('NORMAL', flush=True)
elif sys.argv[1] == 'abort':
    guard.abort()
    time.sleep(8)
else:
    time.sleep(8)
'''


class GuardTest(unittest.TestCase):
    """Защита не действует при успешном DISARM и действует при отказе цикла."""

    def run_worker(self, mode):
        """Запустить отдельный контроллер и дождаться его защитника."""
        env = os.environ.copy()
        env['PYTHONPATH'] = str(ROOT)
        return subprocess.run([sys.executable, '-u', '-c', WORKER, mode], env=env,
                              capture_output=True, text=True, timeout=16)

    def test_normal_finish_does_not_send_motor_commands(self):
        """Штатное завершение не выдаёт аварийных команд."""
        result = self.run_worker('ok')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('NORMAL', result.stdout)
        self.assertNotIn('DISARM', result.stdout)

    def test_stalled_loop_forces_disarm(self):
        """Зависший цикл останавливается, защита передаёт нейтраль и DISARM."""
        result = self.run_worker('stall')
        self.assertEqual(result.returncode, -9, result.stdout + result.stderr)
        self.assertIn('CONTROL 1000 1500', result.stdout)
        self.assertIn('DISARM 0 21196', result.stdout)
        self.assertIn('Полётник подтвердил DISARM', result.stdout)

    def test_explicit_error_invokes_guard(self):
        """Ошибка основного процесса передаёт управление защитнику."""
        result = self.run_worker('abort')
        self.assertEqual(result.returncode, -9, result.stdout + result.stderr)
        self.assertIn('DISARM 0 21196', result.stdout)


if __name__ == '__main__':
    unittest.main()
