"""离线验证管理员提现分页。所有收款信息和金额均为合成数据。"""
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from flask import Flask

import database
from routes import admin_routes as admin


URL = '/api/admin/withdrawals'
HEADERS = {'X-Admin-Key': 'offline'}


class WithdrawalPaginationTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE withdrawals(id INTEGER PRIMARY KEY, username TEXT COLLATE NOCASE,
                real_name TEXT, alipay_account TEXT, amount TEXT, status TEXT, create_time TEXT, review_time TEXT);
            CREATE TABLE invitation_earnings(username TEXT COLLATE NOCASE, amount TEXT);
            CREATE TABLE invitation_milestone_rewards(username TEXT COLLATE NOCASE, amount TEXT);
            INSERT INTO withdrawals VALUES
                (1,'same','同名','secret1','2.005','pending','2026-01-02',NULL),
                (2,'same','同名','secret2','0.305','approved','2026-01-03','2026-01-04'),
                (3,'SAME','同名','secret3','99','rejected','2026-01-03','legacy'),
                (4,'other','甲','secret4','3.00','pending','2026-01-01',NULL),
                (5,'same','同名','secret5','10','rejected','2026-01-02',''),
                (6,'SAME','同名','secret6','1.00','pending','2026-01-02',NULL),
                (7,'old','乙','secret7','0.01','legacy','2026-01-01',NULL),
                (8,'old','乙','secret8','1.00',NULL,'2025-12-31',NULL);
            INSERT INTO invitation_earnings VALUES ('same','1.005'),('same','1.005'),
                ('SAME','1.05'),('SAME','bad'),('unrelated','777');
            INSERT INTO invitation_milestone_rewards VALUES ('same','0.795'),('SAME','0.10'),('unrelated','888');
        """)
        self.db_source = self.enterContext(patch.object(admin, 'get_db', return_value=self.db))
        self.enterContext(patch('auth.get_admin_key', return_value=HEADERS['X-Admin-Key']))
        self.enterContext(patch('auth.has_admin_login', return_value=False))
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(admin.admin_bp)
        self.client = app.test_client()

    def get(self, **params):
        response = self.client.get(URL, headers=HEADERS, query_string=params)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json['success'], response.json)
        self.assertTrue(response.cache_control.no_store)
        return response.json

    def test_filters_ties_crossing_buckets_and_legacy_contract(self):
        legacy = self.get()
        self.assertEqual(set(legacy), {'success', 'data'})
        self.assertEqual([r['id'] for r in legacy['data']], [4, 1, 6, 3, 2, 5, 7, 8])
        for status in ('all', 'pending', 'approved', 'rejected'):
            expected = [row for row in legacy['data'] if status == 'all' or row['status'] == status]
            for limit in (1, 2, 3, 4, 50):
                with self.subTest(status=status, limit=limit):
                    cursor = None
                    for start in range(0, len(expected), limit):
                        result = self.get(status=status, page_size=limit, cursor=cursor)
                        self.assertEqual(result['total'], len(expected))
                        self.assertEqual(result['page_size'], limit)
                        self.assertEqual(result['data'], expected[start:start + limit])
                        cursor = result['next']
                        if start + limit < len(expected):
                            self.assertIsInstance(cursor, str)
                            self.assertLessEqual(len(cursor), 256)
                            for private in ('same', 'SAME', 'secret', '同名', 'other'):
                                self.assertNotIn(private, cursor)
                        else:
                            self.assertIsNone(cursor)

    def test_only_page_user_full_history_with_per_line_decimal_rounding(self):
        result = self.get(status='pending', page_size=1)
        self.assertEqual(result['data'][0]['available_after'], '0.00')
        second = self.get(status='pending', page_size=1, cursor=result['next'])
        self.assertEqual(second['data'], [{
            'id': 1, 'username': 'same', 'real_name': '同名', 'alipay_account': 'secret1',
            'amount': '2.005', 'status': 'pending', 'create_time': '2026-01-02', 'review_time': None,
            'earned': '2.80', 'withdrawn': '2.30', 'available_after': '0.50',
        }])
        third = self.get(status='pending', page_size=1, cursor=second['next'])
        row = third['data'][0]
        self.assertEqual((row['earned'], row['withdrawn'], row['available_after']), ('1.15', '1.00', '0.15'))

    def test_legacy_account_batches_never_double_count_case_insensitive_matches(self):
        self.db.execute("UPDATE withdrawals SET create_time='2026-02-01' WHERE id=6")
        self.db.executemany("""INSERT INTO withdrawals(username,real_name,alipay_account,amount,status,create_time)
                               VALUES (?,'同名','demo','1','pending','2026-01-03')""",
                            ((f'other-{i}',) for i in range(400)))
        result = {r['id']: r for r in self.get()['data']}
        self.assertEqual(len(result), 408)
        self.assertEqual(result[1]['available_after'], '0.50')
        self.assertEqual(result[6]['available_after'], '0.15')

    def test_new_applications_excluded_from_walk_but_counted_in_current_balance(self):
        first = self.get(page_size=1)
        self.db.execute("""INSERT INTO withdrawals VALUES
            (9,'same','同名','secret9','0.30','pending','2026-01-01',NULL)""")
        more = self.get(cursor=first['next'])
        self.assertEqual(more['total'], 8)
        self.assertEqual([row['id'] for row in more['data']], [1, 6, 3, 2, 5, 7, 8])
        self.assertEqual(more['data'][0]['available_after'], '0.20')
        previous = self.get(page_size=1, cursor=first['cursor'])
        self.assertEqual(previous, first)
        self.assertEqual(self.get(status='all')['total'], 9)

    def test_reviews_keep_all_order_but_leave_pending_queue_immediately(self):
        first = self.get(page_size=1)
        pending = self.get(status='pending', page_size=1)
        with patch.object(admin, 'member_now', return_value=admin.member_now()):
            for path in ('4/approve', '6/reject'):
                result = self.client.post(f'{URL}/{path}', headers=HEADERS)
                self.assertEqual(result.status_code, 200)
        queue = self.get(status='pending', cursor=pending['next'])
        self.assertEqual(queue['total'], 1)
        self.assertEqual([row['id'] for row in queue['data']], [1])
        more = self.get(cursor=first['next'])
        self.assertEqual([row['id'] for row in more['data']], [1, 6, 3, 2, 5, 7, 8])
        self.assertEqual(more['data'][1]['status'], 'rejected')
        self.assertEqual(more['data'][1]['withdrawn'], '0.00')
        self.assertEqual(self.get(status='approved')['total'], 2)
        self.assertEqual(self.get(status='rejected')['total'], 3)
        self.assertEqual(self.client.post(f'{URL}/6/approve', headers=HEADERS).status_code, 409)

    def test_review_in_history_keeps_seen_pending_out_of_later_pages(self):
        page = self.get(page_size=4)
        self.assertEqual([r['id'] for r in page['data']], [4, 1, 6, 3])
        self.assertEqual(self.client.post(f'{URL}/1/reject', headers=HEADERS).status_code, 200)
        previous = self.get(page_size=4, cursor=page['cursor'])
        self.assertEqual([r['id'] for r in previous['data']], [4, 1, 6, 3])
        self.assertEqual(previous['data'][1]['status'], 'rejected')
        self.assertEqual(previous['data'][1]['available_after'], '2.50')
        history = self.get(page_size=4, cursor=page['next'])
        self.assertEqual([r['id'] for r in history['data']], [2, 5, 7, 8])
        self.assertIsNone(history['next'])

    def test_mysql_empty_tuple_and_streamed_balances(self):
        # PyMySQL DictCursor 有数据时返回字典列表，没数据时可返回空元组。
        self.db.execute("DELETE FROM withdrawals WHERE status='pending'")
        db, statements = self.db, []

        class MySQLLike:
            streaming = False

            def execute(self, sql, params=()):
                if self.streaming:
                    raise AssertionError('上一笔流式读取尚未关闭')
                statements.append(sql)
                if sql.startswith(('SET TRANSACTION', 'START TRANSACTION')):
                    return
                rows = db.execute(sql, params).fetchall()
                result = Mock()
                result.fetchone.return_value = rows[0] if rows else None
                result.fetchall.return_value = list(map(dict, rows)) if rows else ()
                return result

            @contextmanager
            def stream(self, sql, params):
                self.streaming = True
                try:
                    yield db.execute(sql, params)
                finally:
                    self.streaming = False

        mysql = MySQLLike()
        self.db_source.return_value = nullcontext(mysql)
        first = self.get(page_size=2)
        self.assertEqual(statements[:2], ['SET TRANSACTION ISOLATION LEVEL REPEATABLE READ',
                                          'START TRANSACTION WITH CONSISTENT SNAPSHOT'])
        self.assertEqual([r['id'] for r in first['data']], [3, 2])
        self.assertEqual(first['data'][1]['available_after'], '2.50')
        self.assertFalse(mysql.streaming)
        self.assertEqual(len(self.get()['data']), 5)

    def wal_connections(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder, 'wallet.db')
        reader = self.enterContext(closing(sqlite3.connect(path)))
        reader.row_factory = sqlite3.Row
        self.db.backup(reader)
        reader.execute('PRAGMA journal_mode = WAL')
        writer = self.enterContext(closing(sqlite3.connect(path)))
        self.db_source.return_value = reader
        return reader, writer

    def test_review_started_before_first_read_cannot_cancel_out_already_committed_review(self):
        reader, writer = self.wal_connections()
        before = datetime(2026, 12, 29, 8)
        clock = self.enterContext(patch('services.admin_withdrawals.member_now'))
        clock.return_value = before + timedelta(seconds=1)
        commits = []

        def commit_before_snapshot(sql):
            if 'FROM withdrawals' in sql and not commits:
                with writer:
                    writer.execute("UPDATE withdrawals SET status='approved', review_time=? WHERE id=4",
                                   ((before + timedelta(seconds=2)).isoformat(),))
                clock.return_value = before + timedelta(seconds=3)
                commits.append(4)

        reader.set_trace_callback(commit_before_snapshot)
        first = self.get(page_size=1)
        self.assertEqual(commits, [4])
        self.assertEqual(first['data'][0]['id'], 1)
        # 1 先取审核时间，晚于第一页提交。4 已在第一页快照中审核，不能误认成刚审核的 1。
        with writer:
            writer.execute("UPDATE withdrawals SET status='approved', review_time=? WHERE id=1",
                           (before.isoformat(),))
        clock.return_value = before + timedelta(seconds=4)
        result = self.client.get(URL, headers=HEADERS, query_string={'cursor': first['next']})
        self.assertEqual(result.status_code, 400)
        self.assertTrue(result.cache_control.no_store)
        self.assertFalse(result.json['success'])

    def test_review_exactly_at_snapshot_boundary_requires_refresh(self):
        now = datetime(2026, 12, 29, 8)
        with patch('services.admin_withdrawals.member_now', return_value=now):
            first = self.get(page_size=1)
            self.db.execute("UPDATE withdrawals SET status='rejected', review_time=? WHERE id=4",
                            (now.isoformat(),))
            result = self.client.get(URL, headers=HEADERS, query_string={'cursor': first['next']})
        self.assertEqual(result.status_code, 400)

    def test_wal_review_and_new_earnings_during_read_do_not_mix_snapshots(self):
        reader, writer = self.wal_connections()
        changes = []

        def during_page(sql):
            if 'FROM invitation_earnings' in sql and not changes:
                with writer:
                    writer.execute("UPDATE withdrawals SET status='rejected' WHERE id=1")
                    writer.execute("INSERT INTO invitation_earnings VALUES('same','4')")
                changes.append(True)

        reader.set_trace_callback(during_page)
        result = self.get(status='pending')
        self.assertEqual(changes, [True])
        self.assertEqual(result['total'], 3)
        self.assertEqual(result['data'][1]['available_after'], '0.50')
        self.assertEqual(self.get(status='pending')['total'], 2)
        self.assertEqual(self.get(status='approved')['data'][0]['available_after'], '6.50')

    def test_defaults_empty_and_invalid_parameters(self):
        self.assertEqual(self.get(status='pending')['page_size'], 20)
        cursor = self.get(status='pending', page_size=1)['next']
        for query in ({'status': 'unknown'}, {'status': ''}, {'cursor': cursor, 'status': 'approved'},
                      {'cursor': ''}, {'cursor': 'x' * 513}, {'cursor': 'null'}, {'cursor': '[true]'},
                      {'page_size': '0'}, {'page_size': '51'}, {'page_size': '2.0'}, {'page_size': '１'},
                      {'page_size': ''}, {'page_size': '9' * 999}, {'status': ['approved', 'all']}):
            with self.subTest(query=query):
                response = self.client.get(URL, headers=HEADERS, query_string=query)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json['success'])
                self.assertTrue(response.cache_control.no_store)
        self.db.execute('DELETE FROM withdrawals')
        empty = self.get(status='all')
        self.assertIsInstance(empty.pop('cursor'), str)
        self.assertEqual(empty, {'success': True, 'data': [], 'total': 0, 'page_size': 20, 'next': None})

    def test_admin_required_even_for_invalid_requests(self):
        for headers in ({}, {'X-Admin-Key': 'wrong'}):
            response = self.client.get(URL + '?page_size=0', headers=headers)
            self.assertEqual(response.status_code, 403)
            self.assertTrue(response.cache_control.no_store)
        self.db_source.assert_not_called()

    def test_failure_does_not_expose_or_cache_database_details(self):
        self.db_source.side_effect = RuntimeError('private-account')
        with self.assertLogs(self.client.application.logger, level='ERROR') as logs:
            response = self.client.get(URL + '?page_size=20', headers=HEADERS)
        self.assertEqual(response.status_code, 500)
        self.assertTrue(response.cache_control.no_store)
        self.assertFalse(response.json['success'])
        self.assertNotIn('private-account', response.get_data(as_text=True))
        self.assertNotIn('private-account', str(logs.output))

    def test_first_page_bounded_sql_uses_indexes_and_no_mutations(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        config = {'database': {'type': 'sqlite', 'sqlite_path': str(Path(folder, 'fixture.db'))}}
        database.init_db(config)
        database.init_db(config)
        with database.get_db(config) as reader:
            self.db_source.return_value = reader
            reader.executemany("""INSERT INTO withdrawals
                (username,real_name,alipay_account,amount,status,create_time)
                VALUES (?,'甲','secret','1','pending',?)""",
                               ((f'u{i}', f'2026-01-{i % 28 + 1:02}') for i in range(1000)))
            reader.commit()
            reader.execute('PRAGMA query_only = ON')
            statements = []
            reader.set_trace_callback(statements.append)
            page = self.get(status='pending')
            reader.set_trace_callback(None)
            self.assertEqual(page['total'], 1000)
            self.assertEqual(len(page['data']), 20)
            selects = [' '.join(sql.split()) for sql in statements if sql.strip().upper().startswith('SELECT')]
            self.assertLessEqual(len(selects), 7)
            self.assertFalse(any('SELECT *' in sql or 'OFFSET' in sql or 'SUM(' in sql for sql in selects))
            detail_reads = [sql for sql in selects if 'real_name' in sql]
            self.assertEqual(len(detail_reads), 1)
            self.assertIn('LIMIT 21', detail_reads[0])
            plan = ' '.join(r['detail'] for r in reader.execute('EXPLAIN QUERY PLAN ' + detail_reads[0]))
            self.assertIn('INDEX', plan)
            self.assertNotIn('TEMP B-TREE', plan)
            histories = [sql for sql in selects if 'username, amount' in sql]
            self.assertEqual(len(histories), 1)
            sections = histories[0].split(' UNION ALL ')
            self.assertEqual(len(sections), 3)
            for sql in sections:
                self.assertIn('username IN', sql)
                self.assertNotIn("'u1'", sql)
                self.assertIn("'u0'", sql)
                self.assertNotIn("'u560'", sql)  # 为判断下一页额外取的第 21 笔不参与金额查询。
