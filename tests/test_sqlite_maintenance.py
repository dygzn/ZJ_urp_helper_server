"""在临时文件上验证 WAL、连接复用与索引迁移。"""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

import database
from services.sqlite_maintenance import inspect_database, set_journal_mode


class SQLiteMaintenanceTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / '测试 #1' / 'local?.db'
        self.config = {'database': {'type':'sqlite', 'sqlite_path':str(self.path)}}
        self.enterContext(patch('database.get_config', return_value=self.config))
        database.init_db()

    def test_explicit_switch_checkpoint_backup_and_restore(self):
        with database.get_db() as db:
            db.execute("INSERT INTO announcements (title,content,create_time) VALUES ('a','test','now')")
        self.assertEqual(inspect_database(self.path)['journal_mode'], 'delete')
        self.assertEqual(set_journal_mode(self.path, 'wal')['journal_mode'], 'wal')
        database.init_db()
        with database.get_db() as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            db.execute("UPDATE announcements SET title='b'")
            db.commit()
            observed = inspect_database(self.path, checkpoint=True)
            self.assertEqual(observed['busy'], 0)
            self.assertEqual(observed['wal_frames'], observed['checkpointed_frames'])
            with closing(sqlite3.connect(':memory:')) as copy:
                db.backup(copy)
                self.assertEqual(copy.execute('SELECT title FROM announcements').fetchone()[0], 'b')
        self.assertEqual(set_journal_mode(self.path, 'delete')['journal_mode'], 'delete')
        with database.get_db() as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('SELECT title FROM announcements').fetchone()[0], 'b')

    def test_no_silent_creation_or_unsafe_modes(self):
        missing = self.path.with_name('missing.db')
        for action in (inspect_database, lambda path: set_journal_mode(path, 'wal')):
            with self.assertRaises(sqlite3.OperationalError):
                action(missing)
        self.assertFalse(missing.exists())
        with self.assertRaises(ValueError):
            set_journal_mode(self.path, 'off')

    def test_bootstrap_and_admin_setup_pin_a_single_config_snapshot(self):
        other = self.path.with_name('not-selected.db')
        changed = {'database': {'type':'sqlite', 'sqlite_path':str(other)}}
        with patch.object(database, 'get_config', side_effect=[self.config, changed]) as config:
            database.init_db(admin_username='synthetic')
            config.assert_called_once_with()
        self.assertFalse(other.exists())
        with database.get_db(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM admin_login_upgrades').fetchone()[0], 1)

    def test_index_migrations_repeat_and_use_partial_indexes(self):
        database.init_db()
        with database.get_db() as db:
            cases = [
                ("UPDATE grade_alert_baselines SET score='' WHERE updated_at<? AND score<>''",
                 ('now',), 'idx_grade_alert_baselines_cleanup'),
                ("DELETE FROM lab_upload_tasks WHERE status NOT IN ('queued', 'uploading') AND updated_at < ?",
                 (1,), 'idx_lab_upload_history_cleanup'),
                ("SELECT * FROM lab_upload_tasks WHERE status='queued' AND worker_host=? "
                 "AND (is_temporary=0 OR worker_pid=?) ORDER BY created_at LIMIT 5",
                 ('test',1), 'idx_lab_upload_claim'),
            ]
            for sql, params, index in cases:
                plan = db.execute('EXPLAIN QUERY PLAN ' + sql, params).fetchall()
                self.assertTrue(any(index in row[3] for row in plan), [tuple(r) for r in plan])

    def test_snapshot_reuses_only_matching_idle_connection_and_rolls_back_one_block(self):
        app = Flask(__name__)
        database.init_database_connections(app)
        other = {'database':{'sqlite_path': str(self.path.with_name('other.db'))}}
        with app.test_request_context('/api/urgent_event'):
            with database.get_db() as first:
                first.execute("INSERT INTO announcements(title,content,create_time) VALUES ('a','ok','now')")
            with database.get_db(other) as unrelated:
                self.assertIsNot(first, unrelated)
                self.assertIsNone(unrelated.execute("SELECT 1 FROM sqlite_master WHERE name='announcements'").fetchone())
            with self.assertRaisesRegex(ValueError, 'cancel'):
                with database.get_db(self.config) as second:
                    self.assertIs(second, first)
                    with database.get_db(self.config) as nested:
                        self.assertIsNot(nested, second)
                    second.execute("UPDATE announcements SET title='wrong'")
                    raise ValueError('cancel')
            with database.get_db() as last:
                self.assertIsNot(last, second)
                self.assertEqual(last.execute('SELECT title FROM announcements').fetchone()[0], 'a')
        with self.assertRaises(sqlite3.ProgrammingError):
            last.execute('SELECT 1')
