"""使用真实临时 SQLite 检查概览的快照、增量、换日与失效边界。"""
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

import database
from routes import admin_routes as admin
from services import admin_overview as overview, stats_rollup


NOW = datetime.fromisoformat('2027-01-03T12:30:00+08:00')


class StatsRollupTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dbfile = self.directory / 'stats.db'
        database.init_db({'database': {'type': 'sqlite', 'sqlite_path': str(self.dbfile)}})
        self.writer = self.connect()
        self.reader = self.connect()
        self.reader.execute('PRAGMA query_only=ON')
        self.enterContext(patch.object(overview, '_routing', return_value=None))
        self.addCleanup(stats_rollup._reader.close)
        self.addCleanup(overview._order_block.cache_clear)
        self.addCleanup(overview._cost_block.cache_clear)

    def connect(self):
        db = self.enterContext(closing(sqlite3.connect(self.dbfile)))
        db.row_factory = sqlite3.Row
        return db

    def order(self, name, at=NOW, amount='3.00', owner='student'):
        self.writer.execute("""INSERT INTO orders(order_no,device_id,username,member_type,amount,
                             status,create_time,pay_time) VALUES (?, 'dev', ?, 'basic', ?, 'paid', '', ?)""",
                            (name, owner, amount, at.isoformat() if at else None))

    def snapshot(self, now=NOW):
        return overview.admin_overview(self.reader, now)

    def test_reuse_and_update_delete_and_invalid_date_on_a_second_connection(self):
        with self.writer:
            self.order('a')
        statements = []
        self.reader.set_trace_callback(statements.append)
        first = self.snapshot()
        self.assertFalse(self.reader.in_transaction)
        statements.clear()
        self.assertEqual(self.snapshot(), first)
        self.assertFalse(any('FROM orders' in sql or 'FROM feedbacks' in sql for sql in statements))
        self.assertFalse(any(sql.startswith(('INSERT', 'UPDATE', 'DELETE')) for sql in statements))
        with self.writer:
            self.writer.execute("UPDATE orders SET amount='2.50'")
            self.writer.execute("INSERT INTO feedbacks VALUES (1,'dev','user','post','self','2026-01-01')")
        second = self.snapshot()
        self.assertEqual(second['payments']['today']['amount'], '2.50')
        self.assertEqual(second['tasks']['feedback'], 1)
        with self.writer:
            self.writer.execute("DELETE FROM orders")
            self.order('b', at=None)
            self.writer.execute("INSERT INTO feedback_replies VALUES (1,1,'admin','管理员','reply','2026-01-02')")
        third = self.snapshot()
        self.assertEqual(third['payments']['undated_orders'], 1)
        self.assertIsNone(third['payments']['today']['amount'])
        self.assertEqual(third['tasks']['feedback'], 0)

    def test_only_modified_blocks_recomputed_and_prior_cohorts_preserved(self):
        with self.writer:
            for i in range(512):
                self.order(str(i), at=NOW - timedelta(days=100), owner=f'user{i}')
            self.order('payment', owner='user5')
            self.order('unknown', at=None)
            self.order('another')
        overview._order_block.cache_clear()
        first = self.snapshot()['payments']['today']
        self.assertEqual((first['repeat_payers'], first['unknown_payers']), (1, 1))
        before = overview._order_block.cache_info()
        with self.writer:
            self.writer.execute("UPDATE orders SET amount='bad' WHERE order_no='payment'")
        second = self.snapshot()['payments']['today']
        after = overview._order_block.cache_info()
        self.assertEqual(after.hits - before.hits, 2)
        self.assertEqual(after.misses - before.misses, 1)
        self.assertIsNone(second['amount'])
        self.assertIsNone(second['average'])

    def test_time_boundaries_without_writes(self):
        later = NOW + timedelta(microseconds=1)
        with self.writer:
            self.order('a', at=later)
            self.writer.execute("INSERT INTO invitation_milestone_rewards VALUES (1,'a','first','1.00',?)",
                                ((later + timedelta(seconds=1)).isoformat(),))
        self.assertEqual(self.snapshot()['payments']['today']['amount'], '0.00')
        self.assertEqual(self.snapshot(later)['payments']['today']['after_rewards'], '3.00')
        self.assertEqual(self.snapshot(later + timedelta(seconds=1))['payments']['today']['after_rewards'], '2.00')
        self.assertEqual(self.snapshot()['payments']['today']['amount'], '0.00')
        tomorrow = self.snapshot(NOW + timedelta(days=1))['payments']
        self.assertEqual(tomorrow['today']['amount'], '0.00')
        self.assertEqual(tomorrow['closed_week']['after_rewards'], '2.00')

    def test_caller_owned_transaction_and_rollback(self):
        self.snapshot()
        self.reader.execute('PRAGMA query_only=OFF')
        self.reader.execute('BEGIN')
        self.reader.execute("INSERT INTO feedbacks VALUES (1,'dev','user','post','self','2026-01-01')")
        self.assertEqual(self.snapshot()['tasks']['feedback'], 1)
        self.assertTrue(self.reader.in_transaction)
        self.reader.rollback()
        self.assertEqual(self.snapshot()['tasks']['feedback'], 0)
        with patch.object(stats_rollup._reader, 'unchanged', side_effect=sqlite3.OperationalError()):
            self.assertEqual(self.snapshot()['tasks']['feedback'], 0)
        self.assertFalse(self.reader.in_transaction)

    def test_wal_commit_during_hot_read_does_not_mix_amount_and_commission(self):
        self.writer.execute('PRAGMA journal_mode=WAL')
        self.snapshot()
        changes = []

        def during(sql):
            if 'FROM withdrawals' in sql and not changes:
                with self.writer:
                    self.order('b')
                    self.writer.execute("INSERT INTO invitation_earnings VALUES (1,'a','b','student','0.50','0.1',?)",
                                        (NOW.isoformat(),))
                changes.append(True)

        self.reader.set_trace_callback(during)
        old = self.snapshot()['payments']['today']
        self.assertTrue(changes)
        self.assertEqual((old['amount'], old['after_rewards']), ('0.00', '0.00'))
        new = self.snapshot()['payments']['today']
        self.assertEqual((new['amount'], new['after_rewards']), ('3.00', '2.50'))

    def test_user_counts_expiry_membership_and_earlier_registration(self):
        with self.writer:
            self.writer.execute("INSERT INTO user_account VALUES ('2415001001','','2027-01-03','','')")
            self.writer.execute("INSERT INTO memberships VALUES ('2415001001','basic',?,'2026-01-01')",
                                (NOW.isoformat(),))
        app = Flask(__name__)
        app.register_blueprint(admin.admin_bp)
        client = app.test_client()
        self.enterContext(patch.object(admin, 'get_db', return_value=nullcontext(self.reader)))
        self.enterContext(patch('auth.get_admin_key', return_value='test-a'))
        self.enterContext(patch('auth.has_admin_login', return_value=False))
        clock = self.enterContext(patch.object(admin, 'datetime', wraps=datetime))

        def read(at):
            clock.now.return_value = at
            return client.get('/api/admin/users', headers={'X-Admin-Key': 'test-a'}).json

        self.assertEqual(read(NOW)['membership_rates']['total']['members'], 1)
        with patch.object(admin, '_user_totals', side_effect=AssertionError):
            self.assertEqual(read(NOW)['membership_rates']['total']['members'], 1)
        later = NOW + timedelta(microseconds=1)
        self.assertEqual(read(later)['membership_rates']['total']['members'], 0)
        self.assertEqual(read(NOW)['membership_rates']['total']['members'], 1)
        with self.writer:
            self.writer.execute("INSERT INTO users (device_id,username,password,bind_time) "
                                "VALUES ('d','2415001001','','2027-01-01T17:00:00Z')")
        self.assertEqual(read(NOW)['daily'], [{'date':'2027-01-02', 'count':1, 'total':1}])
