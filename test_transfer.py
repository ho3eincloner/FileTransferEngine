import csv
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import main


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src, self.dst, self.reports = [self.root / p for p in ('in', 'out', 'reports')]
        self.src.mkdir()
        self.reports.mkdir()
        self.db = self.reports / 'transferred_manifest.sqlite3'
        self.base = self.reports / 'transfer_log'
        patches = patch.multiple(main, create=True, CSV_BASE_NAME=self.base, LOG_FILE=self.reports / 'log',
                                 MANIFEST_DB_FILE=self.db, REPORT_RETRY_ATTEMPTS=1, CSV_ROTATE_LIMIT=2)
        patches.start()
        self.addCleanup(patches.stop)

    def put(self, name='test.pdf', data=b'sample'):
        path = self.src / name
        path.write_bytes(data)
        old = time.time() - 120
        os.utime(path, (old, old))
        return path

    def engine(self):
        return main.TransferEngine(self.src, self.dst, dry_run=False)

    def csv_rows(self):
        return [row for part in sorted(self.reports.glob('*_v2_part*.csv'))
                for row in self.read(part)]

    @staticmethod
    def read(path):
        with path.open(encoding='utf-8-sig', newline='') as stream:
            return list(csv.DictReader(stream))

    def test_cli_preview_then_explicit_execute(self):
        payload = self.put()
        args = [sys.executable, str(Path(main.__file__).resolve())]
        stdin = f'{self.src}\n{self.dst}\n{self.reports}\n'
        subprocess.run(args, input=stdin, text=True, capture_output=True, check=True, timeout=10)
        self.assertTrue(payload.exists())
        self.assertFalse(self.dst.exists())
        self.assertFalse(self.db.exists())
        subprocess.run(args + ['--execute'], input=stdin, text=True, capture_output=True,
                       check=True, timeout=10)
        self.assertFalse(payload.exists())
        self.assertEqual(len(self.csv_rows()), 1)
        self.assertEqual(next(self.dst.rglob('*.pdf')).read_bytes(), b'sample')

    def test_resume_after_rename_before_sqlite_commit(self):
        source = self.put()
        engine = self.engine()
        real_rename = main._move_no_clobber

        def rename_then_interrupt(path, dest):
            # A second connection can see the intent before the rename.
            with sqlite3.connect(self.db) as conn:
                self.assertEqual(conn.execute(
                    "SELECT src,dst,state FROM transfer_journal").fetchone(),
                    (str(path), str(dest), 'pending'))
            real_rename(path, dest)
            raise KeyboardInterrupt

        with patch.object(main, '_move_no_clobber', rename_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.transfer_file(source)
        engine.manifest.close()
        self.assertFalse(source.exists())
        self.engine().run()
        self.engine().run()
        self.assertEqual(len(self.csv_rows()), 1)
        self.assertEqual(len(list(self.dst.rglob('*.pdf'))), 1)

    def test_resume_before_rename(self):
        source = self.put()
        engine = self.engine()
        with patch.object(main, '_move_no_clobber', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.transfer_file(source)
        engine.manifest.close()
        self.assertTrue(source.exists())
        self.engine().run()
        self.assertEqual(len(self.csv_rows()), 1)
        self.assertFalse(source.exists())

    def test_reports_recover_after_export_failure_and_rotate(self):
        for i in range(3):
            self.put(f'{i}.pdf')
        with patch.object(Path, 'replace', side_effect=OSError('simulated export failure')):
            self.engine().run()
        self.assertFalse(self.csv_rows())
        self.engine().run()
        self.engine().run()
        self.assertEqual(len(self.csv_rows()), 3)
        self.assertEqual(len(list(self.reports.glob('*_v2_part*.csv'))), 2)
        self.assertEqual(len({r['first_guid'] for r in self.csv_rows()}), 3)

    def test_report_regenerated_after_replace_before_sqlite_commit(self):
        self.put()
        real_replace = Path.replace

        def replace_then_interrupt(path, dest):
            real_replace(path, dest)
            raise KeyboardInterrupt

        with patch.object(Path, 'replace', replace_then_interrupt):
            self.engine().run()
        self.assertEqual(len(self.csv_rows()), 1)
        self.engine().run()
        self.assertEqual(len(self.csv_rows()), 1)

    @unittest.skipIf(os.name == "nt", "POSIX hard-link recovery")
    def test_resume_between_link_and_unlink(self):
        source = self.put()
        engine = self.engine()

        def link_then_interrupt(path, dest):
            os.link(path, dest)
            raise KeyboardInterrupt

        with patch.object(main, '_move_no_clobber', link_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.transfer_file(source)
        engine.manifest.close()
        preview = main.TransferEngine(self.src, self.dst, dry_run=True)
        preview.run()
        self.assertTrue(source.exists())
        self.assertFalse(self.csv_rows())
        self.engine().run()
        self.assertFalse(source.exists())
        self.assertEqual(len(self.csv_rows()), 1)

    def test_destination_created_after_existence_check_not_overwritten(self):
        source = self.put()
        engine = self.engine()
        real_move = main._move_no_clobber
        def race(path, dest):
            dest.write_bytes(b'other file')
            return real_move(path, dest)
        with patch.object(main, '_move_no_clobber', race):
            with self.assertRaises(FileExistsError):
                engine.transfer_file(source)
        engine.manifest.close()
        self.assertEqual(source.read_bytes(), b'sample')
        self.assertEqual(next(self.dst.rglob('*.pdf')).read_bytes(), b'other file')

    def test_legacy_manifest_and_csv_remain_untouched(self):
        already_done = self.put('legacy.pdf')
        legacy_path = self.reports / 'transfer_log_old_part000.csv'
        legacy_content = b'datetime,source_fullpath\r\nold,legacy.pdf\r\n'
        legacy_path.write_bytes(legacy_content)
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE done_files (rel_path TEXT PRIMARY KEY)')
            conn.execute("INSERT INTO done_files VALUES ('legacy.pdf')")
        self.put('new.pdf')
        self.engine().run()
        self.assertTrue(already_done.exists())
        self.assertEqual(legacy_path.read_bytes(), legacy_content)
        self.assertEqual(len(self.csv_rows()), 1)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT rel_path FROM done_files').fetchall(),
                             [('legacy.pdf',)])

    def test_ambiguous_destination_not_overwritten(self):
        source = self.put()
        engine = self.engine()
        with patch.object(main, '_move_no_clobber', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.transfer_file(source)
        dest = Path(engine.manifest.conn.execute('SELECT dst FROM transfer_journal').fetchone()[0])
        dest.write_bytes(b'other file')
        engine.manifest.close()
        self.engine().run()
        self.assertEqual(source.read_bytes(), b'sample')
        self.assertEqual(dest.read_bytes(), b'other file')
        self.assertFalse(self.csv_rows())


if __name__ == '__main__':
    unittest.main()
