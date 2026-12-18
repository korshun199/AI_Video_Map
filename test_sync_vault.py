"""Проверка синхронизации в изолированных каталогах проекта."""

import os
from pathlib import Path
import tempfile
import unittest
from sync_vault import sync


class SyncTest(unittest.TestCase):
    """Проверить обновление и удаление файлов, которые есть только в копии."""
    def test_update_new_and_existing(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent / 'tmp') as tmp:
            base = Path(tmp)
            src, dst = base / 'source', base / 'dest'
            src.mkdir()
            dst.mkdir()
            (src / 'new').write_text('новый')
            (src / 'change').write_text('новая версия')
            (dst / 'change').write_text('старая версия')
            (dst / 'extra').write_text('только на копии')
            (src / 'logs').mkdir()
            (src / 'logs/latest.log').write_text('меняющийся журнал')
            (src / '.git').mkdir()
            (src / '.git/secret').write_text('git')
            self.assertEqual(sync(src, dst), 0)
            self.assertEqual((dst / 'new').read_text(), 'новый')
            self.assertEqual((dst / 'change').read_text(), 'новая версия')
            self.assertFalse((dst / '.git').exists())
            self.assertFalse((dst / 'extra').exists())
            self.assertFalse((dst / 'logs/latest.log').exists())

    def test_same_size_and_time_changed_content(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent / 'tmp') as tmp:
            base = Path(tmp)
            src, dst = base / 'source', base / 'dest'
            src.mkdir()
            dst.mkdir()
            (src / 'file').write_text('AAAA')
            (dst / 'file').write_text('BBBB')
            mtime = (src / 'file').stat().st_mtime_ns
            os.utime(dst / 'file', ns=(mtime, mtime))
            sync(src, dst)
            self.assertEqual((dst / 'file').read_text(), 'AAAA')


if __name__ == '__main__':
    unittest.main()
