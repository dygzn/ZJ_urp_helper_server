"""支付结算离线回归：真实路由与临时 SQLite，不联系支付平台。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import sqlite3
from threading import Event
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask
import requests
from database import get_db, init_db
from routes.member_routes import member_bp


class PaymentSettlementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = {'database': {'type': 'sqlite', 'sqlite_path': str(Path(directory.name) / 'test.db')}}
        self.now = datetime(2027, 1, 1, 12)
        self.enterContext(patch('routes.member_routes.member_now', side_effect=lambda: self.now))
        self.enterContext(patch('routes.member_routes._get_server_url', return_value='https://example.test'))
        self.enterContext(patch('routes.member_routes.PAY_API_URL', 'https://payments.example.test/new'))
        self.enterContext(patch('routes.member_routes.DATA_DIR', directory.name))
        for target, value in (
            ('database.get_config', config),
            ('routes.member_routes.MERCHANT_NUM', 'test-merchant'),
            ('routes.member_routes.PAY_SECRET_KEY', 'test-payment-secret'),
            ('auth.get_user_by_device', {'username': 'student', 'device_id': 'device'}),
        ):
            mock = patch(target, value) if isinstance(value, str) else patch(target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        init_db(config)
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(member_bp)
        self.client = self.app.test_client()
        with get_db() as conn:
            conn.execute('''INSERT INTO invitations
                (inviter_username, invitee_username, create_time) VALUES (?, ?, ?)''',
                ('inviter', 'student', (self.now - timedelta(days=1)).isoformat()))

    def add_order(self, order_no='order', amount='3.00', status='pending', age=0):
        with get_db() as conn:
            conn.execute('''INSERT INTO orders
                (order_no, device_id, username, member_type, amount, pay_type, status, create_time, pay_url)
                VALUES (?, 'device', 'student', 'basic', ?, 'alipay', ?, ?, ?)''',
                (order_no, amount, status, (self.now - timedelta(seconds=age)).isoformat(),
                 'https://payments.example.test/order'))

    def notify(self, *, method='post', order_no='order', amount='3.00', state='1', sign=None):
        if sign is None:
            sign = hashlib.md5((state + 'test-merchant' + order_no + amount + 'test-payment-secret').encode()).hexdigest()
        params = {'orderNo': order_no, 'amount': amount, 'state': state, 'sign': sign}
        if method == 'get':
            return self.client.get('/api/member/pay_notify', query_string=params)
        return self.client.post('/api/member/pay_notify', data=params)

    def order(self, order_no='order'):
        with get_db() as conn:
            return dict(conn.execute('SELECT * FROM orders WHERE order_no = ?', (order_no,)).fetchone())

    def entitlement(self):
        with get_db() as conn:
            member = conn.execute('SELECT * FROM memberships WHERE username = ?', ('student',)).fetchone()
            earnings = conn.execute('SELECT COUNT(*) AS n FROM invitation_earnings').fetchone()['n']
        return (dict(member) if member else None), earnings

    def assert_unsettled(self, response, order_no='order'):
        self.assertEqual((response.status_code, response.text), (400, 'fail'))
        self.assertEqual(self.order(order_no)['status'], 'pending')
        self.assertEqual(self.entitlement(), (None, 0))

    def test_signed_non_success_states_never_grant_membership_or_commission(self):
        for method in ('get', 'post'):
            for state in ('', '0', '2', 'SUCCESS', '01', ' 1'):
                with self.subTest(method=method, state=state):
                    order_no = f'{method}-{state}'
                    self.add_order(order_no)
                    self.assert_unsettled(self.notify(method=method, order_no=order_no, state=state), order_no)

    def test_callback_amount_is_never_rounded_to_order_amount(self):
        for method in ('get', 'post'):
            for amount in ('2.999', '3.001', '3.004', '3.000'):
                with self.subTest(method=method, amount=amount):
                    order_no = f'{method}-{amount}'
                    self.add_order(order_no)
                    self.assert_unsettled(self.notify(method=method, order_no=order_no, amount=amount), order_no)

    def test_malformed_or_nonpositive_amounts_fail_without_server_errors(self):
        for amount in ('', 'NaN', 'sNaN', 'Infinity', '-3', '0', '3e0', ' 3.00', '+3', '3.', '３.００'):
            with self.subTest(amount=amount):
                self.add_order(amount or 'empty')
                self.assert_unsettled(self.notify(order_no=amount or 'empty', amount=amount), amount or 'empty')

    def test_invalid_stored_amount_cannot_match_invalid_callback_as_zero(self):
        self.add_order(amount='invalid')
        self.assert_unsettled(self.notify(amount='invalid'))

    def test_invalid_stored_amounts_reject_a_valid_callback(self):
        for stored_amount in ('invalid', '0', '3.001', 'NaN'):
            with self.subTest(stored_amount=stored_amount):
                self.add_order(stored_amount, amount=stored_amount)
                self.assert_unsettled(self.notify(order_no=stored_amount), stored_amount)

    def test_legitimate_amount_formats_and_duplicate_callbacks_remain_compatible(self):
        self.add_order()
        for method, amount in (('get', '3'), ('post', '3.0'), ('post', '3.00')):
            response = self.notify(method=method, amount=amount)
            self.assertEqual((response.status_code, response.text), (200, 'success'))
            if amount == '3':
                original = self.entitlement()
            self.assertEqual(self.entitlement(), original)
        self.assertEqual(self.order()['status'], 'paid')
        self.assertEqual(original[1], 1)

    def test_paid_order_still_rejects_invalid_state_or_amount(self):
        self.add_order()
        self.notify()
        original = self.entitlement()
        for state, amount in (('0', '3.00'), ('1', '3.001')):
            response = self.notify(state=state, amount=amount)
            self.assertEqual((response.status_code, response.text), (400, 'fail'))
            self.assertEqual(self.entitlement(), original)
            self.assertEqual(self.order()['status'], 'paid')

    def test_wrong_signature_unknown_order_and_mismatched_amount_do_not_settle(self):
        self.add_order()
        self.assert_unsettled(self.notify(sign='invalid'))
        self.assert_unsettled(self.notify(amount='2.99'))
        response = self.notify(order_no='missing')
        self.assertEqual((response.status_code, response.text), (400, 'fail'))
        self.assertEqual(self.entitlement(), (None, 0))

    def test_delayed_success_for_expired_order_can_still_settle_once(self):
        self.add_order(status='failed', age=600)
        self.assertEqual(self.notify().text, 'success')
        original = self.entitlement()
        self.assertEqual(self.notify().text, 'success')
        self.assertEqual(self.entitlement(), original)
        self.assertEqual(self.order()['status'], 'paid')
        self.assertEqual(original[1], 1)

    def create_order(self):
        response = SimpleNamespace(text='{}', json=lambda: {'success': True, 'data': {'payUrl': 'https://payments.example.test/new'}})
        with patch('requests.post', return_value=response):
            return self.client.post('/api/member/create_order', json={'member_type': 'basic'}, headers={'X-Device-ID': 'device'})

    def checkout(self, device='phone', tier='basic', **extra):
        return self.app.test_client().post('/api/member/create_order', json={'member_type': tier, **extra},
                                           headers={'X-Device-ID': device})

    def test_resuming_a_specific_order_can_never_create_a_new_charge(self):
        number = self.create_order().json['data']['order_no']
        with patch('requests.post') as gateway:
            active = self.checkout(order_no=number).json['data']
            self.assertTrue(active['existing'])
            self.assertEqual(active['order_no'], number)
            for bad in (None, '', 1, [], 'unknown', 'x' * 65):
                with self.subTest(number=bad):
                    self.assertFalse(self.checkout(order_no=bad).json['success'])
            with patch('auth.get_user_by_device', return_value={'username': 'other', 'device_id': 'phone'}):
                self.assertEqual(self.checkout(order_no=number).status_code, 409)
            self.assertEqual(self.checkout(tier='advanced', order_no=number).status_code, 409)
            self.assertEqual(self.notify(order_no=number).text, 'success')
            old_tab = self.checkout('laptop', order_no=number)
            self.assertEqual(old_tab.json['data'], {'order_no': number, 'paid': True})
            gateway.assert_not_called()
        # 只有主动续费会创建下一笔订单。旧链接不应偷换为这笔新订单。
        renewal = self.create_order().json['data']['order_no']
        self.assertNotEqual(renewal, number)
        with patch('requests.post') as gateway:
            self.assertTrue(self.checkout(order_no=number).json['data']['paid'])
            self.now += timedelta(seconds=300)
            self.assertEqual(self.checkout(order_no=renewal).status_code, 409)
            self.assertEqual(self.checkout(order_no=renewal).status_code, 409)
            gateway.assert_not_called()

    @staticmethod
    def gateway_reply(number):
        return SimpleNamespace(text='{}', json=lambda: {
            'success': True, 'data': {'payUrl': 'https://payments.example.test/' + number}})

    def test_same_account_cannot_order_twice_while_gateway_is_busy(self):
        entered, release = Event(), Event()

        def pay(_url, data, timeout):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(5), '网关等待期间不应持有数据库写锁')
            return self.gateway_reply(data['orderNo'])

        with patch('auth.get_user_by_device', side_effect=lambda d: {'username': 'student', 'device_id': d}), \
                patch('requests.post', side_effect=pay) as gateway, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.checkout)
            try:
                self.assertTrue(entered.wait(3))
                duplicate = pool.submit(self.checkout, 'laptop').result(timeout=3)
                self.assertEqual(duplicate.status_code, 409)
                self.assertFalse(duplicate.json['success'])
                self.assertEqual(gateway.call_count, 1)
                # 同账号另一个方案仍可在网关等待期间独立下单。
                self.assertTrue(pool.submit(self.checkout, 'laptop', 'advanced').result(timeout=3).json['success'])
            finally:
                release.set()
            result = first.result(timeout=3).json['data']
            retry = self.checkout('laptop').json['data']
            self.assertTrue(retry['existing'])
            self.assertEqual((retry['order_no'], retry['pay_url']), (result['order_no'], result['pay_url']))
            self.assertEqual(gateway.call_count, 2)
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM orders WHERE status='pending'").fetchone()[0], 2)

    def test_timeout_holds_order_until_expiry_then_late_callback_remains_idempotent(self):
        with patch('requests.post', side_effect=requests.Timeout('timeout')) as gateway:
            response = self.checkout()
            self.assertEqual(response.json['code'], 'ORDER_UNCONFIRMED')
            old = gateway.call_args.kwargs['data']['orderNo']
            self.assertEqual(self.order(old)['status'], 'pending')
            self.now += timedelta(seconds=299)
            self.assertEqual(self.checkout().status_code, 409)
            gateway.assert_called_once()
        def last_order():
            return self.client.get('/api/member/orders', headers={'X-Device-ID': 'phone'}).json['data'][0]
        self.assertTrue(last_order()['awaiting_link'])
        self.assertNotIn('active_pay_url', last_order())
        self.now += timedelta(seconds=1)
        self.assertFalse(last_order()['awaiting_link'])
        new = self.create_order().json['data']['order_no']
        self.assertNotEqual(new, old)
        self.assertEqual(last_order()['expire_seconds'], 300)
        self.assertIn('active_pay_url', last_order())
        self.assertEqual(self.order(old)['status'], 'failed')
        self.assertEqual(self.notify(order_no=old).text, 'success')
        original = self.entitlement()
        self.assertEqual(original[1], 1)
        self.assertEqual(self.notify(order_no=old).text, 'success')
        self.assertEqual(self.entitlement(), original)
        self.assertEqual(self.create_order().json['data']['order_no'], new)

    def test_gateway_rejection_releases_reservation_immediately(self):
        refused = SimpleNamespace(text='{}', json=lambda: {'success': False, 'msg': '模拟拒绝'})
        with patch('requests.post', return_value=refused) as gateway:
            self.assertFalse(self.checkout().json['success'])
            old = gateway.call_args.kwargs['data']['orderNo']
        self.assertEqual(self.order(old)['status'], 'failed')
        self.assertNotEqual(self.create_order().json['data']['order_no'], old)

    def test_incomplete_gateway_reply_keeps_reservation_and_never_returns_a_payment_link(self):
        for malformed in (None, [], {'success': True}, {'success': True, 'data': {'payUrl': ' '}},
                          {'success': 'false', 'data': {'payUrl': 'https://payments.example.test/bad'}}):
            with self.subTest(result=malformed), patch('requests.post', return_value=SimpleNamespace(
                    json=lambda: malformed)) as gateway:
                self.assertEqual(self.checkout().json['code'], 'ORDER_UNCONFIRMED')
                self.assertEqual(self.checkout().json['code'], 'ORDER_IN_PROGRESS')
                gateway.assert_called_once()
                self.now += timedelta(seconds=300)

    def test_late_gateway_response_cannot_offer_an_expired_link_or_clear_a_new_reservation(self):
        calls = []

        def pay(_url, data, timeout):
            calls.append(data['orderNo'])
            if len(calls) == 1:
                self.now += timedelta(seconds=300)
                self.assertTrue(self.checkout().json['success'])
            return self.gateway_reply(data['orderNo'])

        with patch('requests.post', side_effect=pay):
            result = self.checkout().json
            self.assertFalse(result['success'])
            self.assertNotIn('pay_url', result.get('data', {}))
            self.assertEqual(self.checkout().json['data']['order_no'], calls[1])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.order(calls[0])['status'], 'failed')
        self.assertFalse(self.order(calls[0])['pay_url'])

    def test_callback_can_settle_before_gateway_response_without_reopening_order(self):
        for outcome in ('success', 'timeout', 'reject'):
            with self.subTest(outcome=outcome):
                callbacks = []

                def pay(_url, data, timeout):
                    callbacks.append(self.notify(order_no=data['orderNo']).text)
                    if outcome == 'timeout':
                        raise requests.Timeout()
                    if outcome == 'reject':
                        return SimpleNamespace(text='{}', json=lambda: {'success': False})
                    return self.gateway_reply(data['orderNo'])

                with patch('requests.post', side_effect=pay) as gateway:
                    result = self.checkout().json
                self.assertEqual(callbacks, ['success'])
                self.assertTrue(result['success'] and result['data']['paid'])
                self.assertNotIn('pay_url', result.get('data', {}))
                row = self.order(gateway.call_args.kwargs['data']['orderNo'])
                self.assertEqual(row['status'], 'paid')
                self.assertFalse(row['pay_url'])
                self.assertEqual(self.entitlement()[1], 1)

    def test_legacy_worker_settlement_does_not_permanently_block_renewal(self):
        first = self.create_order().json['data']['order_no']
        with get_db() as conn:
            # 滚动升级期间旧回调只设置状态与付款时间，并不知道占用字段。
            conn.execute("UPDATE orders SET status='paid', pay_time=? WHERE order_no=?",
                         (self.now.isoformat(), first))
        self.now += timedelta(hours=1)
        next_order = self.create_order().json
        self.assertTrue(next_order['success'])
        self.assertNotEqual(next_order['data']['order_no'], first)
        self.assertEqual(self.order(first)['status'], 'paid')

    def test_duplicate_key_protects_even_without_the_sqlite_write_lock(self):
        self.create_order()
        with get_db() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("""INSERT INTO orders
                    (order_no, device_id, username, member_type, amount, pay_type, status, create_time, checkout_active)
                    VALUES ('racing', 'other', 'student', 'basic', '3.00', 'alipay', 'pending', ?, 1)""",
                    (self.now.isoformat(),))

    def test_mysql_concurrent_insert_conflict_never_calls_gateway_or_hides_unrelated_errors(self):
        class SimulatedConflict:
            def __init__(self, conn, code):
                self.db = conn
                self.code = code

            def execute(self, sql, params=()):
                if sql.startswith('INSERT INTO orders'):
                    raise RuntimeError(self.code, '模拟数据库错误')
                return self.db.execute(sql, params)

        @contextmanager
        def conflict():
            with get_db() as conn:
                yield SimulatedConflict(conn, code)

        with patch('routes.member_routes.get_db', conflict), patch('requests.post') as gateway:
            code = 1062
            self.assertEqual(self.checkout().status_code, 409)
            code = 1205
            with self.assertRaises(RuntimeError):
                self.checkout()
            gateway.assert_not_called()

    def test_legacy_orders_survive_migration_and_repeated_initialization(self):
        with get_db() as conn:
            conn.execute('DROP TABLE orders')
            conn.execute('''CREATE TABLE orders (order_no TEXT PRIMARY KEY, device_id TEXT, username TEXT,
                member_type TEXT, amount TEXT, pay_type TEXT, status TEXT, create_time TEXT, pay_time TEXT)''')
            for i, status in enumerate(('paid', 'paid', 'pending', 'pending')):
                conn.execute("""INSERT INTO orders VALUES (?, 'd', 'student', 'basic', '3.00',
                             'alipay', ?, '2025-01-02', NULL)""", (str(i), status))
        init_db()
        init_db()
        with get_db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM orders WHERE checkout_active IS NULL').fetchone()[0], 4)
        self.assertTrue(self.create_order().json['success'])

    def test_expiration_does_not_overwrite_callback_that_committed_after_pending_read(self):
        self.add_order(age=600)
        case = self
        settled = []

        class InterleavedConnection:
            # 普通 SELECT 后才发生并发写入，模拟 MySQL 的读快照和随后按条件更新。
            def __init__(self, db):
                self.db = db

            def execute(self, sql, params=()):
                if "SET status='failed'" in sql and not settled:
                    with patch('routes.member_routes.get_db', get_db):
                        case.assertEqual(case.notify().text, 'success')
                        settled.append(case.entitlement())
                return self.db.execute(sql, params)

        @contextmanager
        def interleaved_db():
            with get_db() as conn:
                yield InterleavedConnection(conn)

        with patch('routes.member_routes.get_db', interleaved_db), patch('requests.post') as gateway:
            self.assertEqual(self.checkout().status_code, 409)
            gateway.assert_not_called()
        self.assertEqual(self.order()['status'], 'paid')
        self.assertEqual(self.notify().text, 'success')
        self.assertEqual([self.entitlement()], settled)

    def test_expiration_still_marks_genuinely_pending_order_failed(self):
        self.add_order(age=600)
        self.assertTrue(self.create_order().get_json()['success'])
        self.assertEqual(self.order()['status'], 'failed')
        self.assertEqual(self.entitlement(), (None, 0))


if __name__ == '__main__':
    unittest.main()
