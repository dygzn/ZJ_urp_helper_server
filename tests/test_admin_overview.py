"""管理概览只读接口。仅使用内存数据库和模拟的活跃计数。"""
from datetime import datetime
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

from routes import admin_routes as admin
from routes import misc_routes


URL = '/api/admin/overview'
ACTIVITY = '/api/admin/activity/today'
HEADERS = {'X-Admin-Key': 'overview-test'}
NOW = datetime.fromisoformat('2027-01-03T12:30:00+08:00')


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


class AdminOverviewTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE orders (username, status, member_type, amount, pay_time, create_time);
            CREATE TABLE invitation_earnings (amount, create_time);
            CREATE TABLE invitation_milestone_rewards (amount, create_time);
            CREATE TABLE invitation_reward_claims (amount, create_time);
            CREATE TABLE memberships (username PRIMARY KEY, create_time, expire_time);
            CREATE TABLE membership_events (
                id INTEGER PRIMARY KEY, username, action, before_expire_time, after_expire_time, created_at
            );
            CREATE TABLE feedbacks (id INTEGER PRIMARY KEY, username, create_time, visibility, device_id, content);
            CREATE TABLE feedback_replies (id INTEGER PRIMARY KEY, feedback_id, username, device_id, create_time, content);
            CREATE TABLE withdrawals (amount, status);
            CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, room_id);
            CREATE TABLE chat_reports (message_id, status);
            CREATE TABLE exam_papers (id INTEGER PRIMARY KEY, status);
            CREATE TABLE exam_paper_reports (paper_id, handled_at);
            INSERT INTO chat_messages VALUES (1,'general'), (2,'private-other-room');
        """)
        self.database = self.enterContext(patch.object(admin, 'get_db', return_value=self.conn))
        self.enterContext(patch.object(misc_routes, 'get_db', return_value=self.conn))
        self.enterContext(patch.object(admin, 'datetime', Clock))
        self.enterContext(patch('auth.get_admin_key', return_value='overview-test'))
        self.enterContext(patch('auth.has_admin_login', return_value=False))
        self.weekly = self.enterContext(patch.object(admin, 'weekly_activity'))
        self.routing = self.enterContext(patch('services.admin_overview.urp_routing_store'))
        self.routing.get_routing_store_schema_status.return_value = {'exists': False}
        self.routes = self.enterContext(patch('services.admin_overview.get_urp_routing', return_value={}))
        app = Flask(__name__)
        app.register_blueprint(admin.admin_bp)
        app.register_blueprint(misc_routes.misc_bp)
        self.client = app.test_client()

    def snapshot(self):
        response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertTrue(response.json['success'])
        self.assertNotIn(b'private-', response.data)
        return response.json['data']

    def test_read_only_authorized_uncached_snapshot(self):
        for url in (URL, ACTIVITY + '?history=1'):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.get(url, headers={'X-Admin-Key': 'wrong'}).status_code, 403)
        self.assertEqual(self.client.post(URL, headers=HEADERS).status_code, 405)
        self.database.assert_not_called()
        self.weekly.admin_snapshot.assert_not_called()
        self.conn.executescript("""
            INSERT INTO orders VALUES ('private-a','paid','basic','3.01','2027-01-03',NULL);
            INSERT INTO memberships VALUES ('private-a','2027-01-03','2027-06-01');
            INSERT INTO membership_events VALUES (1,'private-a','pay',NULL,'2027-06-01','2027-01-03');
        """)
        self.conn.execute('PRAGMA query_only = ON')
        statements = []
        self.conn.set_trace_callback(statements.append)
        data = self.snapshot()
        self.assertEqual(data['date'], '2027-01-03')
        self.assertEqual(data['generated_at'], NOW.isoformat())
        self.assertEqual(data['payments']['today']['amount'], '3.01')
        self.assertEqual(data['tasks'], {'feedback': 0, 'withdrawals': 0, 'withdrawal_amount': '0.00',
                                         'reports': 0, 'papers': 0, 'reported_papers': 0})
        selects = [sql for sql in statements if sql.strip().upper().startswith('SELECT')]
        self.assertLessEqual(len(selects), 8)
        self.assertEqual(sum('FROM orders' in sql for sql in selects), 1)
        self.assertEqual(sum('FROM invitation_earnings' in sql for sql in selects), 1)
        self.assertEqual(sum('FROM invitation_milestone_rewards' in sql for sql in selects), 1)
        self.assertFalse(any('invitation_reward_claims' in sql for sql in selects))
        self.assertFalse(any('SELECT *' in sql for sql in selects))
        self.assertFalse(any(sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for sql in statements))

    def test_payment_and_commission_share_a_read_snapshot_during_settlement(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(temp, 'snapshot.db')
        reader = self.enterContext(closing(sqlite3.connect(db)))
        reader.row_factory = sqlite3.Row
        self.conn.backup(reader)
        reader.execute('PRAGMA journal_mode = WAL')
        writer = self.enterContext(closing(sqlite3.connect(db)))
        self.database.return_value = reader
        commits = []

        def settle(sql):
            if 'FROM invitation_earnings' not in sql or commits:
                return
            with writer:
                writer.execute("INSERT INTO orders VALUES ('private-a','paid','basic','3','2027-01-03',NULL)")
                writer.execute("INSERT INTO invitation_earnings VALUES ('0.50','2027-01-03')")
            commits.append(True)

        reader.set_trace_callback(settle)
        first = self.snapshot()['payments']['today']
        self.assertEqual(commits, [True])
        self.assertEqual((first['amount'], first['after_rewards']), ('0.00', '0.00'))
        second = self.snapshot()['payments']['today']
        self.assertEqual((second['amount'], second['after_rewards']), ('3.00', '2.50'))

    def test_beijing_calendar_boundaries_and_payer_cohorts(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES
                ('private-a','paid','advanced','1','2026-12-27T15:59:59Z',NULL),
                ('private-a','paid','basic','0.10','2026-12-27T16:00:00Z',NULL),
                ('private-b','paid','basic','0.20','2026-12-31T16:00:00+00:00',NULL),
                ('private-b','paid','advanced','0.30','2027-01-02T16:00:00Z',NULL),
                ('private-c','paid','basic','1.01','2027-01-03T08:00:00',NULL),
                ('private-c','paid','advanced','2.01','2027-01-03T04:30:00+00:00',NULL),
                ('private-d','paid','other','0.50','2027-01-03T00:00:00',NULL),
                ('private-d','paid','basic','9',NULL,'2027-01-03'),
                ('private-e','paid','basic','8','invalid','2027-01-03'),
                ('private-e','paid','basic','7','2027-01-03T12:30:00.001',NULL),
                ('private-e','pending','basic','6','2027-01-03',NULL),
                ('private-e','failed','advanced','5','2027-01-03',NULL);
        """)
        payments = self.snapshot()['payments']
        self.assertEqual(payments['undated_orders'], 2)
        self.assertIsNone(payments['today']['after_rewards'])
        self.assertIsNone(payments['closed_week']['after_rewards'])
        for period, expected in (
            ('today', ('3.82', 4, 3, 1, 1, 1, '0.96')),
            ('week', ('4.12', 6, 4, 2, 1, 1, '0.69')),
            ('month', ('4.02', 5, 3, 2, 0, 1, '0.80')),
        ):
            self.assertEqual(tuple(payments[period][key] for key in (
                'amount', 'orders', 'payers', 'first_payers', 'repeat_payers', 'unknown_payers', 'average'
            )), expected, period)
        self.assertEqual(payments['week']['basic'], {'orders': 3, 'amount': '1.31'})
        self.assertEqual(payments['week']['advanced'], {'orders': 2, 'amount': '2.31'})
        self.assertEqual(payments['week']['other'], {'orders': 1, 'amount': '0.50'})

    def test_income_uses_booking_days_once_and_excludes_today_from_complete_weeks(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES
                ('private-a','paid','basic','8.00','2026-12-19T15:59:59Z',NULL),
                ('private-a','paid','basic','3.99','2026-12-19T16:00:00Z',NULL),
                ('private-b','paid','basic','2.01','2026-12-26T15:59:59Z',NULL),
                ('private-c','paid','basic','4.10','2026-12-26T16:00:00Z',NULL),
                ('private-c','paid','basic','1.00','2026-12-28',NULL),
                ('private-d','paid','basic','1.20','2026-12-31T16:00:00Z',NULL),
                ('private-d','paid','basic','3.30','2027-01-02T15:59:59Z',NULL),
                ('private-e','paid','basic','0.10','2027-01-02T16:00:00Z',NULL),
                ('private-e','paid','basic','0.20','2027-01-03T12:30:00',NULL),
                ('private-e','paid','basic','9.00','2027-01-03T12:30:00.01',NULL),
                ('private-e','pending','basic','9.00','2027-01-02',NULL);
            INSERT INTO invitation_earnings VALUES
                ('5','2026-12-19T15:59:59Z'), ('0.25','2026-12-19T16:00:00Z'),
                ('0.50','2026-12-26T15:59:59Z'), ('1.20','2026-12-26T16:00:00Z'),
                ('0.10','2026-12-28'), ('0.01','2027-01-01'), ('0.20','2027-01-02T15:59:59Z'),
                ('0.07','2027-01-02T16:00:00Z'), ('0.00','2027-01-03'), ('5','2027-01-03T12:31:00');
            INSERT INTO invitation_milestone_rewards VALUES
                ('0.05','2026-12-26'), ('2','2026-12-30'), ('0','2027-01-01'), ('0.30','2027-01-02'),
                ('0.50','2027-01-03T04:30:00Z'), ('5','2027-01-03T04:30:00.001Z');
            INSERT INTO invitation_reward_claims VALUES ('0.07','2027-01-03');
            INSERT INTO withdrawals VALUES ('1','approved'), ('2','pending');
        """)
        payments = self.snapshot()['payments']
        self.assertEqual((payments['undated_commissions'], payments['undated_rewards']), (0, 0))
        for period, expected in (
            ('previous_week', ('6.00', '0.75', '0.05', '5.20')),
            ('closed_week', ('9.60', '1.51', '2.30', '5.79')),
            ('today', ('0.30', '0.07', '0.50', '-0.27')),
            ('week', ('5.80', '0.38', '2.80', '2.62')),
            ('month', ('4.80', '0.28', '0.80', '3.72')),
        ):
            self.assertEqual(tuple(payments[period][name] for name in (
                'amount', 'commission', 'rewards', 'after_rewards'
            )), expected, period)
        daily = payments['daily']
        self.assertEqual(len(daily), 14)
        self.assertEqual((daily[0]['date'], daily[-1]['date']), ('2026-12-20', '2027-01-02'))
        self.assertEqual(daily[10], {'date': '2026-12-30', 'amount': '0.00', 'commission': '0.00',
                                     'rewards': '2.00', 'after_rewards': '-2.00'})
        self.assertEqual(daily[-1]['after_rewards'], '2.80')

    def test_full_month_can_start_before_both_complete_weeks(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES ('private-a','paid','basic','7.50','2026-12-31T16:00:00Z',NULL);
            INSERT INTO invitation_earnings VALUES ('0.50','2027-01-01');
            INSERT INTO invitation_milestone_rewards VALUES ('1.00','2027-01-04');
        """)
        with patch.object(Clock, 'now', return_value=datetime.fromisoformat('2027-01-31T00:00:00+08:00')):
            payments = self.snapshot()['payments']
        self.assertEqual(payments['month']['after_rewards'], '6.00')
        self.assertEqual(payments['closed_week']['after_rewards'], '0.00')
        self.assertEqual(payments['previous_week']['after_rewards'], '0.00')
        self.assertEqual(payments['daily'][-1]['date'], '2027-01-30')

    def test_only_undated_orders_do_not_look_like_zero_income(self):
        self.conn.execute("INSERT INTO orders VALUES ('private-a','paid','basic','4.00',NULL,'2027-01-03')")
        payments = self.snapshot()['payments']
        self.assertEqual(payments['undated_orders'], 1)
        self.assertIsNone(payments['today']['amount'])
        self.assertIsNone(payments['week']['after_rewards'])
        self.assertIsNone(payments['closed_week']['amount'])
        self.assertTrue(all(day['amount'] is None and day['after_rewards'] is None for day in payments['daily']))

    def test_bad_bookings_do_not_hide_unrelated_periods_or_exaggerate_income(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES
                ('private-a','paid','basic','3.20','2027-01-03',NULL),
                ('private-b','paid','basic','bad','2026-12-22',NULL);
            INSERT INTO invitation_earnings VALUES ('NaN','2027-01-02'), ('0.10','2027-01-03');
            INSERT INTO invitation_milestone_rewards VALUES ('0.20','2027-01-03');
        """)
        payments = self.snapshot()['payments']
        self.assertEqual(payments['today']['after_rewards'], '2.90')
        self.assertIsNone(payments['previous_week']['amount'])
        self.assertIsNone(payments['previous_week']['after_rewards'])
        self.assertIsNone(payments['closed_week']['commission'])
        self.assertIsNone(payments['week']['after_rewards'])
        self.assertIsNone(payments['daily'][-1]['after_rewards'])
        self.assertEqual(payments['daily'][-2]['after_rewards'], '0.00')
        self.conn.execute("INSERT INTO invitation_milestone_rewards VALUES ('0.01',NULL)")
        self.conn.execute("INSERT INTO invitation_earnings VALUES ('1','broken-date')")
        payments = self.snapshot()['payments']
        self.assertEqual((payments['undated_commissions'], payments['undated_rewards']), (1, 1))
        self.assertIsNone(payments['today']['commission'])
        self.assertIsNone(payments['today']['rewards'])
        self.assertIsNone(payments['today']['after_rewards'])
        self.assertTrue(all(day['after_rewards'] is None for day in payments['daily']))

    def test_missing_cost_tables_are_independent_from_receipts_and_each_other(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES ('private-a','paid','basic','3.20','2027-01-03',NULL);
            INSERT INTO invitation_milestone_rewards VALUES ('0.20','2027-01-03');
            DROP TABLE invitation_earnings;
        """)
        payments = self.snapshot()['payments']
        self.assertEqual(payments['today']['amount'], '3.20')
        self.assertEqual(payments['today']['rewards'], '0.20')
        self.assertIsNone(payments['today']['commission'])
        self.assertIsNone(payments['today']['after_rewards'])
        self.assertIsNone(payments['undated_commissions'])
        self.conn.execute('DROP TABLE invitation_milestone_rewards')
        payments = self.snapshot()['payments']
        self.assertIsNone(payments['closed_week']['rewards'])
        self.assertIsNone(payments['undated_rewards'])
        self.assertEqual(payments['today']['first_payers'], 1)

    def test_feedback_uses_only_thread_owner_and_admin_with_reply_id_breaking_ties(self):
        self.conn.executescript("""
            INSERT INTO feedbacks (id, username, create_time, visibility) VALUES
                (1,'private-a','2027-01-01','self'), (2,'private-b','2027-01-01','public'),
                (3,'private-c','2027-01-01','public'), (4,'private-d','2027-01-02','self'),
                (5,'private-e','2027-01-01','public');
            INSERT INTO feedback_replies (id, feedback_id, username, device_id, create_time) VALUES
                (1,2,'管理员','admin','2027-01-02'), (2,2,'private-other','other','2027-01-03'),
                (3,3,'管理员','admin','2027-01-02'), (4,3,'private-c','new-device','2027-01-02'),
                (5,4,'private-d','another-device','2027-01-02'), (6,4,'管理员','admin','2027-01-02'),
                (7,5,'private-e','device','2027-01-02T01:00:00+08:00'),
                (8,5,'管理员','admin','2027-01-01T17:30:00Z');
            INSERT INTO withdrawals VALUES ('0.10','pending'), ('0.20','pending'), ('4','approved'), ('9','rejected');
            INSERT INTO chat_reports VALUES (1,'pending'), (1,'resolved'), (1,'ignored'), (1,'pending'),
                (1,'pending'), (2,'pending'), (999,'pending');
        """)
        self.assertEqual(self.snapshot()['tasks'], {
            'feedback': 2, 'withdrawals': 2, 'withdrawal_amount': '0.30', 'reports': 3,
            'papers': 0, 'reported_papers': 0,
        })
        items = self.client.get('/api/admin/feedback', headers=HEADERS).json['feedbacks']
        self.assertEqual({item['id'] for item in items if item['needs_reply']}, {1, 3})
        self.conn.execute("INSERT INTO feedback_replies VALUES (9,3,'管理员','admin','2027-01-03','private-reply')")
        self.assertEqual(self.snapshot()['tasks']['feedback'], 1)
        items = self.client.get('/api/admin/feedback', headers=HEADERS).json['feedbacks']
        self.assertEqual({item['id'] for item in items if item['needs_reply']}, {1})
        self.conn.execute("UPDATE feedback_replies SET create_time='invalid' WHERE id=9")
        self.assertIsNone(self.snapshot()['tasks']['feedback'])
        items = self.client.get('/api/admin/feedback', headers=HEADERS).json['feedbacks']
        self.assertEqual({item['id'] for item in items if item['needs_reply'] is None}, {3})

    def test_paper_tasks_count_pending_and_distinct_reported_publications(self):
        self.conn.executescript("""
            INSERT INTO exam_papers VALUES (1,'pending'), (2,'published'), (3,'removed'), (4,'published');
            INSERT INTO exam_paper_reports VALUES (2,NULL), (2,NULL), (3,NULL), (4,1000);
        """)
        tasks = self.snapshot()['tasks']
        self.assertEqual((tasks['papers'], tasks['reported_papers']), (1, 1))
        self.conn.execute('DROP TABLE exam_papers')
        tasks = self.snapshot()['tasks']
        self.assertIsNone(tasks['papers'])
        self.assertEqual(tasks['reports'], 0)

    def test_reports_follow_the_moderation_room_and_missing_messages_are_unknown(self):
        self.conn.executescript("""
            INSERT INTO chat_reports VALUES (1,'pending'), (1,'pending'), (2,'pending'), (999,'pending');
        """)
        self.assertEqual(self.snapshot()['tasks']['reports'], 2)
        with patch('services.chat_service.ROOM', 'private-other-room'):
            self.assertEqual(self.snapshot()['tasks']['reports'], 1)
        self.conn.execute('DROP TABLE chat_messages')
        self.assertIsNone(self.snapshot()['tasks']['reports'])

    def test_old_order_with_no_timestamp_does_not_hide_known_repeat_purchase(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES
                ('private-a','paid','basic','3',NULL,NULL),
                ('private-a','paid','basic','3','2026-12-01',NULL),
                ('private-a','paid','basic','12345678901234567890123456789.10','2027-01-03',NULL),
                ('private-a','paid','basic','0.11','2027-01-03',NULL);
        """)
        data = self.snapshot()['payments']['today']
        self.assertEqual((data['first_payers'], data['repeat_payers'], data['unknown_payers']), (0, 1, 0))
        self.assertEqual(data['amount'], '12345678901234567890123456789.21')
        self.assertEqual(data['average'], '6172839450617283945061728394.61')

    def test_week_counts_state_transitions_not_renewals_or_inactive_revokes(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES
                ('private-a','paid','basic','3','2026-12-30',NULL),
                ('private-b','paid','basic','3','2027-01-02',NULL);
            INSERT INTO membership_events VALUES
                (1,'private-a','pay','2026-12-29','2027-05-01','2026-12-30'),
                (2,'private-b','pay','2027-04-01','2027-09-01','2027-01-02'),
                (3,'private-c','grant',NULL,'2027-05-01','2026-12-27T16:00:00Z'),
                (4,'private-c','revoke','2027-05-01',NULL,'2026-12-28'),
                (5,'private-d','revoke','2026-12-27',NULL,'2027-01-01'),
                (6,'private-e','grant','2027-03-01','2027-04-01','2027-01-01');
            INSERT INTO memberships VALUES
                ('private-a','2026-05-01','2027-05-01'), ('private-b','2026-06-01','2027-09-01'),
                ('private-e','2026-06-01','2027-04-01'), ('private-f','2026-06-01','2026-12-28'),
                ('private-g','2026-06-01','2027-01-03T12:30:00');
        """)
        self.assertEqual(self.snapshot()['membership_week'], {
            'expired': 2, 'grants': 2, 'revokes': 2, 'paid_activations': 1,
            'grant_activations': 1, 'active_revokes': 1, 'renewing_payers': 1, 'delta': -1,
        })
        self.conn.execute("UPDATE memberships SET expire_time='2028-01-01' WHERE username='private-a'")
        week = self.snapshot()['membership_week']
        self.assertIsNone(week['delta'])
        self.assertIsNone(week['expired'])
        self.assertEqual(week['grants'], 2)

    def test_same_week_repeated_renewals_are_one_renewing_account(self):
        self.conn.executescript("""
            INSERT INTO orders VALUES
                ('private-a','paid','basic','3.00','2027-01-01',NULL),
                ('private-a','paid','basic','3.00','2027-01-02',NULL),
                ('private-a','paid','basic','3.00','2027-01-03',NULL);
            INSERT INTO membership_events VALUES
                (1,'private-a','pay',NULL,'2027-06-01','2027-01-01'),
                (2,'private-a','pay','2027-06-01','2027-12-01','2027-01-02'),
                (3,'private-a','pay','2027-12-01','2028-06-01','2027-01-03');
            INSERT INTO memberships VALUES ('private-a','2027-01-01','2028-06-01');
        """)
        data = self.snapshot()
        self.assertEqual(data['payments']['week']['first_payers'], 1)
        self.assertEqual(data['payments']['week']['repeat_payers'], 0)
        self.assertEqual(data['membership_week']['renewing_payers'], 1)
        self.assertEqual(data['membership_week']['delta'], 1)

    def test_incomplete_membership_history_keeps_recorded_actions_only(self):
        self.conn.executescript("""
            INSERT INTO membership_events VALUES (1,'private-new','grant',NULL,'2027-02-01','2027-01-01');
            INSERT INTO memberships VALUES ('private-new','2027-01-01','2027-02-01');
        """)
        self.assertEqual(self.snapshot()['membership_week']['delta'], 1)
        self.conn.execute("UPDATE memberships SET create_time='2026-03-01'")
        self.assertIsNone(self.snapshot()['membership_week']['delta'])
        self.conn.execute('DROP TABLE memberships')
        week = self.snapshot()['membership_week']
        self.assertEqual(week['grants'], 1)
        self.assertIsNone(week['delta'])
        self.assertIsNone(week['expired'])

    def test_missing_sections_and_bad_money_do_not_return_false_zeroes(self):
        self.assertIsNone(self.snapshot()['payments']['week']['average'])
        self.conn.executescript("""
            INSERT INTO orders VALUES ('private-a','paid','basic','NaN','2027-01-03',NULL);
            INSERT INTO withdrawals VALUES ('bad-amount','pending');
            INSERT INTO chat_reports VALUES (1,'pending');
            DROP TABLE feedback_replies;
        """)
        data = self.snapshot()
        self.assertIsNone(data['tasks']['feedback'])
        self.assertIsNone(data['tasks']['withdrawal_amount'])
        self.assertEqual(data['tasks']['withdrawals'], 1)
        self.assertEqual(data['tasks']['reports'], 1)
        self.assertIsNone(data['payments']['today']['amount'])
        self.assertIsNone(data['payments']['today']['average'])
        self.assertEqual(data['payments']['today']['orders'], 1)
        self.assertIsNone(data['membership_week']['delta'])
        self.conn.executescript('DROP TABLE orders; DROP TABLE membership_events; DROP TABLE withdrawals;')
        data = self.snapshot()
        self.assertIsNone(data['payments'])
        self.assertIsNone(data['membership_week'])
        self.assertIsNone(data['tasks']['withdrawals'])
        self.assertEqual(data['tasks']['reports'], 1)

    def test_database_failure_does_not_expose_errors(self):
        self.database.side_effect = sqlite3.OperationalError('private-db')
        response = self.client.get(URL, headers=HEADERS)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json['success'])
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertNotIn(b'private-', response.data)

    def test_routing_excludes_disabled_lines_and_does_not_export_urls(self):
        self.assertIsNone(self.snapshot()['routing'])
        self.routing.get_login_metrics.assert_not_called()
        self.routing.get_routing_store_schema_status.return_value = {
            'exists': True, 'version': 7, 'needs_migration': False,
        }
        self.routing.get_login_metrics.return_value = [
            {'url': 'private-first', 'status': 'verified', 'success_15m': 8, 'timeouts_15m': 2, 'failures_15m': 0},
            {'url': 'private-second', 'status': 'quarantined', 'success_15m': 3, 'timeouts_15m': 1, 'failures_15m': 4},
            {'url': 'private-third', 'status': 'disabled', 'success_15m': 99, 'timeouts_15m': 9, 'failures_15m': 8},
        ]
        self.assertEqual(self.snapshot()['routing'], {'quarantined': 1, 'successes': 11, 'errors': 7})
        self.routing.get_login_metrics.assert_called_once_with(self.routes.return_value, now=NOW.timestamp())
        self.routing.get_login_metrics.side_effect = OSError('private-store')
        self.assertIsNone(self.snapshot()['routing'])

    def test_activity_history_is_optional_and_independent(self):
        today = {'date': '2027-01-03', 'active_users': 2, 'sources': {'web': 2}}
        history = {'weekly': {'active_users': 5, 'active_days': 7}, 'daily': [{'date': '2027-01-02', 'count': 3}]}
        with patch.object(admin, 'get_today_activity', return_value=today) as daily:
            self.assertEqual(self.client.get(ACTIVITY, headers=HEADERS).json['data'], today)
            self.weekly.admin_snapshot.assert_not_called()
            self.weekly.admin_snapshot.return_value = history
            response = self.client.get(ACTIVITY + '?history=1', headers=HEADERS)
            self.assertEqual(response.json['data'], {**today, **history})
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.weekly.admin_snapshot.assert_called_once_with(NOW.date().toordinal())
            self.weekly.admin_snapshot.side_effect = sqlite3.OperationalError('private-activity')
            response = self.client.get(ACTIVITY + '?history=1', headers=HEADERS)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['data'], today)
            daily.side_effect = OSError('private-activity')
            response = self.client.get(ACTIVITY + '?history=1', headers=HEADERS)
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json['success'])
            self.assertNotIn(b'private-', response.data)
        self.database.assert_not_called()
