"""中性收入预测只使用管理员可见的去重汇总，测试数据全部在内存中。"""
from datetime import datetime
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask

from routes import admin_routes as admin


URL = '/api/admin/revenue_forecast'


class RevenueForecastTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript('''
            CREATE TABLE users (username TEXT, bind_time TEXT);
            CREATE TABLE user_account (username TEXT, registered_at TEXT);
            CREATE TABLE user_account_archive (username TEXT, bind_time TEXT);
            CREATE TABLE memberships (username TEXT PRIMARY KEY, expire_time TEXT);
            CREATE TABLE orders (username TEXT, status TEXT, pay_time TEXT, amount TEXT, create_time TEXT);
        ''')
        self.enterContext(patch.object(admin, 'get_db', return_value=self.conn))
        self.enterContext(patch('auth.get_admin_key', return_value='forecast-test'))
        app = Flask(__name__)
        app.register_blueprint(admin.admin_bp)
        self.client = app.test_client()

    def snapshot(self, moment='2026-12-21T16:14:00+08:00'):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromisoformat(moment).astimezone(tz)

        with patch.object(admin, 'datetime', Clock):
            response = self.client.get(URL, headers={'X-Admin-Key': 'forecast-test'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['success'])
        self.assertIn('no-store', response.headers.get('Cache-Control', ''))
        self.assertNotIn(b'2315011001', response.data)
        return response.json['data']

    def test_admin_only_and_read_only(self):
        self.assertEqual(self.client.get(URL, headers={'X-Admin-Key': 'wrong'}).status_code, 403)
        self.conn.execute("INSERT INTO users VALUES ('2315011001', '2026-10-01')")
        self.conn.execute('PRAGMA query_only = ON')
        self.assertEqual(self.snapshot()['groups']['new']['base'], 1)

    def test_cohorts_deduplicate_buyers_but_price_counts_each_paid_order(self):
        self.conn.executescript('''
            INSERT INTO users VALUES ('2315011001', '2026-11-01'), ('2415011006', '2026-10-01'),
                                     ('2215011001', '2026-09-01'), ('26abcde', '2026-09-01');
            INSERT INTO user_account_archive VALUES ('2415011006', '2026-07-19');
            INSERT INTO orders (username, status, pay_time, amount) VALUES
                ('2315011001', 'paid', '2026-03-02', '3'),
                ('2315011002', 'paid', '2026-07-19', '3'),
                ('2315011003', 'paid', '2026-06-21', '3'),
                ('2315011004', 'paid', '2026-06-22', '3'),
                ('2315011001', 'paid', '2026-12-14T16:00:00Z', '5'),
                ('2315011001', 'paid', '2026-12-14T15:59:59Z', '5'),
                ('2315011001', 'paid', '2026-12-17T17:00:00', '3'),
                ('2615011001', 'paid', '2026-12-17T20:00:00', '3'),
                ('2315011002', 'failed', '2026-12-16', '5'),
                ('2315011003', 'pending', '2026-12-17', '5'),
                ('2215011001', 'paid', '2026-12-17', '5'),
                ('2415011001', 'paid', '2026-12-21T22:00:00', '5');
        ''')
        self.conn.executemany('INSERT INTO user_account VALUES (?, ?)', [
            (f'{grade}1501100{i}', day) for i in range(1, 6)
            for grade, day in [('24', '2026-07-19'), ('26', '2026-07-20')]
        ])
        data = self.snapshot()
        groups = data['groups']
        for key, expected in [('renewal', (4, 1, 1)), ('old_free', (6, 0, 1)), ('new', (5, 1, 0))]:
            group = groups[key]
            self.assertEqual((group['base'], group['paid'], group['remaining']), expected, key)
        self.assertEqual(data['price'], 3.67)
        self.assertEqual(data['price_orders'], 3)
        self.assertEqual(data['price_days'], 7)
        self.assertEqual(groups['future']['remaining'], 182)
        self.assertAlmostEqual(data['remaining'], (2 + groups['future']['remaining']) * 3.67)

    def test_no_double_count_for_long_memberships_and_forecast_stops_at_cutoff(self):
        self.conn.executescript('''
            INSERT INTO orders VALUES ('2315011001', 'paid', '2026-06-25', '3', NULL);
            INSERT INTO memberships VALUES ('2315011001', '2027-02-01T00:00:00');
        ''')
        self.assertEqual(self.snapshot()['groups']['renewal']['remaining'], 0)
        self.conn.execute("UPDATE memberships SET expire_time = '2027-01-31'")
        self.assertEqual(self.snapshot()['groups']['renewal']['remaining'], 1)
        self.assertEqual(self.snapshot('2027-02-01T00:00:00+08:00')['remaining'], 0)

    def test_growth_transfers_without_double_counting_and_decreases_with_time(self):
        self.assertEqual(self.snapshot()['status'], 'empty')
        self.conn.execute("INSERT INTO users VALUES ('2315011001', '2026-12-21T16:13:59')")
        self.assertEqual(self.snapshot()['groups']['future']['base'], 650)
        self.conn.executemany("INSERT INTO users VALUES (?, '2026-12-21T16:15:00')",
                              [(f'2615011{i:03}',) for i in range(30)])
        data = self.snapshot('2026-12-21T17:00:00+08:00')
        self.assertEqual(data['groups']['future']['base'], 620)
        self.assertEqual(data['groups']['new']['base'], 31)
        self.assertEqual(data['price'], 3.03)
        for moment, expected in [('2027-01-16T00:00:00+08:00', 300), ('2027-01-24T00:00:00+08:00', 150)]:
            self.assertEqual(self.snapshot(moment)['groups']['future']['base'], expected)
        last = self.snapshot('2027-01-31T23:59:00+08:00')
        self.assertEqual(last['groups']['future']['remaining'], 0)

    def test_paid_order_without_payment_timestamp_uses_creation_time(self):
        self.conn.executescript("""
            INSERT INTO users VALUES ('2315011001', '2026-06-25'), ('2315011002', '2026-02-02');
            INSERT INTO orders VALUES ('2315011001', 'paid', NULL, '5', '2026-12-17'),
                                      ('2315011002', 'paid', '2026-02-03', '3', NULL);
        """)
        data = self.snapshot()
        self.assertEqual(data['price'], 5)
        self.assertEqual(data['groups']['old_free']['base'], 1)
        self.assertEqual(data['groups']['old_free']['paid'], 1)
        self.assertEqual(data['groups']['old_free']['remaining'], 0)
