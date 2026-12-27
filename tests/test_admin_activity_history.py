"""仅在临时统计库验证后台活跃趋势，不读取业务数据。"""
from contextlib import closing
from datetime import date
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from services.weekly_activity import WeeklyActivity


class AdminActivityHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'weekly.db'
        self.tracker = WeeklyActivity(self.path)
        self.day = date(2026, 12, 31).toordinal()

    def test_previous_14_calendar_days_distinguish_unknown_from_observed_zero(self):
        self.tracker.snapshot(self.day - 2)
        self.tracker.record('a', self.day)
        self.tracker.record('b', self.day)
        self.tracker.record('a', self.day + 1)
        result = self.tracker.admin_snapshot(self.day + 1)
        self.assertEqual(result['weekly'], {'active_users': 2, 'active_days': 4})
        self.assertEqual(len(result['daily']), 14)
        self.assertEqual(result['daily'][0], {'date': '2026-12-18', 'count': None})
        self.assertEqual(result['daily'][-3:], [
            {'date': '2026-12-29', 'count': 0},
            {'date': '2026-12-30', 'count': None},
            {'date': '2026-12-31', 'count': 2},
        ])
        self.assertEqual(self.tracker.snapshot(self.day + 1), result['weekly'])

    def test_independent_workers_and_restarts_count_each_account_once_per_day(self):
        script = """
import sys
from services.weekly_activity import WeeklyActivity
tracker = WeeklyActivity(sys.argv[1])
for username in ['shared', 'worker-' + sys.argv[3], 'shared']:
    tracker.record(username, int(sys.argv[2]))
"""
        for day in (self.day, self.day + 1):
            workers = [subprocess.Popen(
                [sys.executable, '-B', '-c', script, str(self.path), str(day), str(worker)],
                cwd=self.path.parent, stderr=subprocess.PIPE, text=True,
                env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])},
            ) for worker in range(4)]
            for worker in workers:
                _, error = worker.communicate(timeout=20)
                self.assertEqual(worker.returncode, 0, error)
            WeeklyActivity(self.path).record('shared', day)
        result = WeeklyActivity(self.path).admin_snapshot(self.day + 2)
        self.assertEqual(result['weekly']['active_users'], 5)
        self.assertEqual([row['count'] for row in result['daily'][-2:]], [5, 5])

    def test_legacy_database_only_seeds_today_and_keeps_weekly_coverage(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE activity (digest BLOB PRIMARY KEY, day INTEGER NOT NULL)')
            db.execute('CREATE TABLE coverage (id INTEGER PRIMARY KEY, start INTEGER NOT NULL)')
            db.execute('INSERT INTO coverage VALUES (1, ?)', (self.day - 20,))
            for username, day in [('a', self.day - 1), ('b', self.day)]:
                db.execute('INSERT INTO activity VALUES (?, ?)',
                           (hashlib.sha256(username.encode()).digest(), day))
        self.tracker.record('b', self.day)
        self.tracker.record('c', self.day)
        result = self.tracker.admin_snapshot(self.day + 1)
        self.assertEqual(result['weekly'], {'active_users': 3, 'active_days': 7})
        self.assertTrue(all(row['count'] is None for row in result['daily'][:-1]))
        self.assertEqual(result['daily'][-1]['count'], 2)

    def test_legacy_worker_during_upgrade_can_insert_and_advance_accounts(self):
        self.tracker.record('a', self.day)
        self.tracker.snapshot(self.day + 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            for username in ('a', 'b', 'b'):
                db.execute('INSERT INTO activity VALUES (?, ?) ON CONFLICT(digest) DO UPDATE '
                           'SET day = excluded.day WHERE excluded.day > activity.day',
                           (hashlib.sha256(username.encode()).digest(), self.day + 1))
        self.tracker.record('a', self.day + 1)
        result = self.tracker.admin_snapshot(self.day + 2)
        self.assertEqual([row['count'] for row in result['daily'][-2:]], [1, 2])

    def test_legacy_worker_can_reach_tomorrow_before_a_delayed_initialization(self):
        self.tracker.snapshot(self.day)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO activity VALUES (?, ?)',
                       (hashlib.sha256(b'newer').digest(), self.day + 2))
        self.tracker.record('late', self.day + 1)
        result = self.tracker.admin_snapshot(self.day + 3)
        self.assertEqual([row['count'] for row in result['daily'][-3:]], [0, None, 1])

    def test_late_requests_do_not_move_accounts_back_or_create_missing_days(self):
        self.tracker.record('a', self.day)
        self.tracker.record('a', self.day + 2)
        other = WeeklyActivity(self.path)
        other.record('a', self.day)
        other.record('a', self.day + 1)
        other.record('b', self.day)
        result = self.tracker.admin_snapshot(self.day + 3)
        self.assertEqual([row['count'] for row in result['daily'][-3:]], [2, None, 1])
        self.assertEqual(self.tracker.snapshot(self.day + 7)['active_users'], 1)

    def test_retention_never_extends_digest_lifetime_or_recreates_expired_history(self):
        for offset in range(16):
            self.tracker.record(f'private-name-{offset}', self.day + offset)
        self.tracker.record('very-late', self.day)
        result = self.tracker.admin_snapshot(self.day + 15)
        self.assertEqual([row['count'] for row in result['daily']], [1] * 14)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM activity').fetchone()[0], 7)
            self.assertEqual(db.execute('SELECT min(day), count(*) FROM daily').fetchone(),
                             (self.day + 1, 15))
            self.assertEqual([row[1] for row in db.execute('PRAGMA table_info(daily)')], ['day', 'count'])
        self.assertNotIn(b'private-name-', self.path.read_bytes())

    def test_failure_rolls_back_both_counts_and_retries_without_duplicate_io(self):
        self.tracker.snapshot(self.day)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER simulate_failure BEFORE UPDATE ON daily
                          BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                self.tracker.record('a', self.day)
            self.assertEqual(self.tracker.snapshot(self.day)['active_users'], 0)
            db.execute('DROP TRIGGER simulate_failure')
        self.tracker.record('a', self.day)
        with patch.object(self.tracker, '_connect', side_effect=AssertionError('重复访问不应读写统计库')):
            self.tracker.record('a', self.day)
        self.assertEqual(self.tracker.admin_snapshot(self.day + 1)['daily'][-1]['count'], 1)
