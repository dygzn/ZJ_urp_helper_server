"""会员充值运营期限确认；使用内存数据库，不访问支付平台。"""
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask
from database import init_db
from routes import member_routes


class MemberPaymentWarningTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = str(Path(folder) / 'payment.db')
        config = {'database': {'type': 'sqlite', 'sqlite_path': path}}
        self.enterContext(patch('database.get_config', return_value=config))
        init_db(config)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.now = datetime(2027, 1, 1, 12)
        for target, value in [('member_now', lambda: self.now),
                              ('MERCHANT_NUM', 'mock'), ('PAY_SECRET_KEY', 'mock'),
                              ('_get_server_url', lambda: 'https://urp.test')]:
            mocked = patch.object(member_routes, target, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.gateway = patch('requests.post', return_value=Mock(
            text='{}', json=lambda: {'success': True, 'data': {'payUrl': 'https://pay.test/new'}}))
        self.payment = self.gateway.start()
        self.addCleanup(self.gateway.stop)
        app = Flask(__name__)
        app.add_url_rule('/order', view_func=lambda: member_routes.member_create_order.__wrapped__(
            {'username': 'student', 'device_id': 'device'}), methods=['POST'])
        self.client = app.test_client()

    def membership(self, expiry):
        self.conn.execute('INSERT INTO memberships VALUES (?, ?, ?, ?)',
                          ('student', 'basic', expiry, self.now.isoformat()))

    def order(self, **data):
        return self.client.post('/order', json={'member_type': 'basic', **data}).get_json()

    def test_renewal_beyond_june_requires_confirmation_before_creating_order(self):
        self.membership('2028-01-03T00:00:00')
        for member_type in ('basic', 'advanced'):
            with self.subTest(member_type=member_type):
                result = self.order(member_type=member_type)
                self.assertFalse(result['success'])
                self.assertTrue(result['requires_confirmation'])
                self.assertEqual(result['data']['expire_time'], '2028-07-01T00:00:00')
                self.assertIn('2028', result['message'])
                self.assertNotIn('pay_url', result['data'])
        self.payment.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)

    def test_expiry_on_last_second_of_june_does_not_warn(self):
        self.membership('2028-01-02T23:59:59')
        self.assertTrue(self.order()['success'])
        self.assertEqual(self.payment.call_count, 1)

    def test_new_and_expired_members_start_from_current_time(self):
        self.now = datetime(2028, 1, 3)
        self.assertTrue(self.order()['requires_confirmation'])
        self.membership('2026-01-01T00:00:00')
        result = self.order()
        self.assertTrue(result['requires_confirmation'])
        self.assertEqual(result['data']['expire_time'], '2028-07-01T00:00:00')
        self.payment.assert_not_called()

    def test_ordinary_new_purchase_does_not_warn(self):
        self.assertTrue(self.order()['success'])
        self.assertEqual(self.payment.call_count, 1)

    def test_explicit_confirmation_allows_purchase(self):
        self.membership('2028-01-03T00:00:00')
        result = self.order(operation_warning_confirmed=True)
        self.assertTrue(result['success'])
        self.assertEqual(result['data']['pay_url'], 'https://pay.test/new')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 1)

    def test_truthy_string_is_not_confirmation(self):
        self.membership('2028-01-03T00:00:00')
        self.assertTrue(self.order(operation_warning_confirmed='false')['requires_confirmation'])
        self.payment.assert_not_called()

    def test_reusing_pending_order_still_requires_confirmation(self):
        self.membership('2028-01-03T00:00:00')
        self.conn.execute('''INSERT INTO orders
            (order_no, device_id, username, member_type, amount, status, create_time, pay_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            ('pending', 'device', 'student', 'basic', '3.00', 'pending', self.now.isoformat(), 'https://pay.test/pending'))
        self.assertTrue(self.order()['requires_confirmation'])
        self.assertTrue(self.order(order_no='pending')['requires_confirmation'])
        result = self.order(order_no='pending', operation_warning_confirmed=True)
        self.assertTrue(result['success'])
        self.assertTrue(result['data']['existing'])
        self.assertEqual(result['data']['pay_url'], 'https://pay.test/pending')
        self.payment.assert_not_called()


if __name__ == '__main__':
    unittest.main()
