"""教务不可用时，只用已保存凭据建立助手自己的登录会话。"""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from cryptography.fernet import Fernet
from flask import Flask, jsonify

from auth import require_login
from database import get_db, init_db
from routes.auth_routes import auth_bp
from routes.wechat_routes import wechat_bp
from services import urp_routing_store
from services.credential_service import CredentialCipher
from services.login_rate_limit_service import init_login_rate_limiting
from services.urp_service import start_daily_exam_update
from services.wechat_auth_service import create_session
from urp.login import LOGIN_CREDENTIALS_ERROR


DIRECT_LINES = [f'http://urp.example:{port}/' for port in range(9001, 9005)]


class OfflineLoginTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'URP_CREDENTIAL_KEY': Fernet.generate_key().decode()}))
        config = {'database': {'type': 'sqlite', 'sqlite_path': str(root / 'accounts.db')}}
        self.enterContext(patch('database.get_config', return_value=config))
        self.enterContext(patch('services.temporary_session_service.TEMPORARY_DATA_ROOT', str(root / 'temporary')))
        self.enterContext(patch('urp.session_store.USER_DATA_DIR', root / 'users'))
        self.current_url = self.enterContext(patch('services.urp_service.get_current_urp_url', return_value='http://urp.example/'))
        self.daily_exams = self.enterContext(patch('routes.auth_routes.start_daily_exam_update'))
        self.enterContext(patch('routes.auth_routes.record_daily_activity'))
        self.enterContext(patch('ddddocr.DdddOcr'))
        self.enterContext(patch('urp.login.URP_login._read_captcha', return_value='1234'))
        self.enterContext(patch('urp.login.MAX_CAPTCHA_ATTEMPTS', 1))
        form = '<form name="loginForm" action="/loginAction.do"></form>'
        self.get = self.enterContext(patch('requests.Session.get', return_value=self.response(form)))
        self.submit = self.enterContext(patch('requests.Session.post', side_effect=requests.ReadTimeout))
        init_db(config)
        self.app = Flask(__name__)
        self.app.config.update(LOGIN_RATE_LIMIT_PATH=str(root / 'limits.db'), LOGIN_RATE_LIMIT_FAILURES=2)
        init_login_rate_limiting(self.app)
        self.app.register_blueprint(auth_bp)
        self.app.register_blueprint(wechat_bp)

        @self.app.get('/live-query')
        @require_login
        def live_query(user):
            return jsonify(success=True)

        self.client = self.app.test_client()
        self.headers = {'X-Device-ID': 'offline-device'}
        self.temporary_root = root / 'temporary'
        self.ciphertext = CredentialCipher().encrypt('教务密码')
        now = '2026-12-01T00:00:00'
        with get_db() as conn:
            conn.execute('''INSERT INTO user_account
                (username, password, registered_at, last_bind_time, archived_at) VALUES (?, ?, ?, ?, ?)''',
                ('student', self.ciphertext, now, now, now))

    @staticmethod
    def response(html, status=200):
        result = requests.Response()
        result.status_code = status
        result.url = 'http://urp.example/loginAction.do'
        result._content = html.encode('gbk')
        result.encoding = 'gbk'
        return result

    def login(self, *, username='student', password='教务密码', bind=True):
        return self.client.post('/api/login', headers=self.headers, json={
            'username': username, 'password': password, 'bind_account': bind,
        })

    def configure_pool(self, *, enabled=True):
        self.current_url.return_value = DIRECT_LINES[0] if enabled else ''
        self.get.return_value.url = DIRECT_LINES[0]
        config = {'urp_routing': {
            'transport': 'zerotier',
            'direct_urls': [{'url': url, 'enabled': enabled} for url in DIRECT_LINES],
        }}
        self.enterContext(patch('services.config_service.get_config', return_value=config))
        self.enterContext(patch.dict(os.environ, {'URP_ROUTING_DB_PATH': str(self.temporary_root.parent / 'routing.db')}))

    def test_single_submit_timeout_does_not_try_saved_credentials_with_other_routes_available(self):
        self.configure_pool()
        with patch('services.user_service.require_saved_account_password') as stored_password:
            result = self.login().json
        self.assertFalse(result['success'])
        stored_password.assert_not_called()
        self.submit.assert_called_once()

    def test_connection_failure_before_submit_uses_the_next_route(self):
        self.configure_pool()

        def fetch_form(url, **kwargs):
            if url == DIRECT_LINES[0]:
                raise requests.ConnectionError
            html = '<form name="loginForm" action="/loginAction.do"></form>'
            result = self.response(html)
            result.url = url
            return result

        self.get.side_effect = fetch_form
        self.submit.side_effect = None
        self.submit.return_value = self.response('<html>menu/top.jsp menu/mainFrame.jsp</html>')
        result = self.login().json
        self.assertTrue(result['success'])
        self.assertFalse(result.get('offline'))
        self.assertEqual([call.args[0] for call in self.get.call_args_list], DIRECT_LINES[:2])
        self.submit.assert_called_once()

    def test_probe_restores_9004_on_login_without_exam_request(self):
        from services.urp_route_probe import recover_direct

        self.configure_pool()
        url = DIRECT_LINES[3]
        urp_routing_store.mark_route_unavailable(url, time.time())
        self.get.return_value.url = url
        self.submit.side_effect = None
        self.submit.return_value = self.response('<html>menu/top.jsp menu/mainFrame.jsp</html>')
        self.submit.return_value.url = url + 'loginAction.do'
        with patch.dict(os.environ, {'URP_PROBE_USERNAME': 'monitor', 'URP_PROBE_PASSWORD': 'fake',
                                     'URP_PROBE_ALLOW_HTTP': '1'}):
            self.assertTrue(recover_direct(url))
        self.assertEqual([call.args[0] for call in self.get.call_args_list], [url])
        self.submit.assert_called_once()
        self.assertIsNotNone(urp_routing_store.reserve_login([url], source='web', require_verified=True))
        self.assertFalse(list(self.temporary_root.parent.glob('users/*/cookies/*.json')))

    def test_saved_credentials_are_used_after_all_four_lines_fail(self):
        self.configure_pool()
        self.get.side_effect = requests.ConnectionError
        self.assertTrue(self.login().json['offline'])
        self.assertEqual([call.args[0] for call in self.get.call_args_list], DIRECT_LINES)
        self.submit.assert_not_called()

    def test_all_four_lines_quarantined_permit_saved_credentials(self):
        self.configure_pool()
        for url in DIRECT_LINES:
            lease = urp_routing_store.reserve_login([url], source='web')
            urp_routing_store.settle_login(lease, 'unavailable')
        self.assertTrue(self.login().json['offline'])
        self.get.assert_not_called()

    def test_waiting_for_first_probe_does_not_permit_saved_credentials(self):
        self.configure_pool()
        for url in DIRECT_LINES[:-1]:
            lease = urp_routing_store.reserve_login([url], source='web')
            urp_routing_store.settle_login(lease, 'unavailable')
        with patch.object(urp_routing_store, 'can_probe_url', return_value=True), \
                patch('services.user_service.require_saved_account_password') as stored_password:
            self.assertFalse(self.login().json['success'])
        stored_password.assert_not_called()
        self.get.assert_not_called()

    def test_routing_store_error_does_not_permit_saved_credentials(self):
        self.configure_pool()
        with patch.object(urp_routing_store, 'reserve_login', side_effect=OSError), \
                patch('services.user_service.require_saved_account_password') as stored_password:
            self.assertFalse(self.login().json['success'])
        stored_password.assert_not_called()
        self.get.assert_not_called()

    def test_disabling_all_lines_does_not_permit_saved_credentials(self):
        self.configure_pool(enabled=False)
        with patch('services.user_service.require_saved_account_password') as stored_password:
            self.assertFalse(self.login().json['success'])
        stored_password.assert_not_called()

    def test_wechat_does_not_use_saved_credentials_when_other_routes_are_available(self):
        self.configure_pool()
        token = create_session('offline-wechat')
        with patch('services.wechat_account_service.require_saved_account_password') as stored_password:
            result = self.client.post('/api/wechat/bind', headers={'Authorization': f'Bearer {token}'}, json={
                'username': 'student', 'password': '教务密码',
            })
        self.assertEqual(result.status_code, 400)
        stored_password.assert_not_called()

    def test_timeout_uses_saved_password_without_rewriting_it(self):
        result = self.login().json
        self.assertTrue(result['success'])
        self.assertTrue(result['offline'])
        self.daily_exams.assert_not_called()
        with get_db() as conn:
            self.assertEqual(conn.execute('SELECT password FROM user_account').fetchone()['password'], self.ciphertext)
            self.assertEqual(conn.execute('SELECT username FROM users').fetchone()['username'], 'student')
        self.assertTrue(self.client.get('/api/check_bind', headers=self.headers).json['bound'])
        self.assertFalse(self.client.get('/live-query', headers=self.headers).json['success'])

    def test_total_deadline_falls_back_without_waiting_for_a_late_upstream_success(self):
        release = threading.Event()
        finished = threading.Event()

        def slow_submit(*args, **kwargs):
            release.wait(0.8)
            finished.set()
            return self.response('<html>menu/top.jsp menu/mainFrame.jsp</html>')

        self.submit.side_effect = slow_submit
        try:
            with patch('services.urp_service.INTERACTIVE_LOGIN_TIMEOUT', 0.08, create=True):
                started = time.monotonic()
                result = self.login().json
                elapsed = time.monotonic() - started
            self.assertTrue(result.get('offline'))
            self.assertLess(elapsed, 0.6)
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            finished.wait(1)
        self.assertEqual(list(self.temporary_root.parent.glob('users/*/cookies/*.json')), [])

    def test_later_school_requests_only_get_the_remaining_login_budget(self):
        def slow_form(*args, **kwargs):
            time.sleep(0.07)
            return self.response('<form name="loginForm" action="/loginAction.do"></form>')

        self.get.side_effect = slow_form
        self.submit.side_effect = None
        self.submit.return_value = self.response('<html>menu/top.jsp menu/mainFrame.jsp</html>')
        with patch('services.urp_service.INTERACTIVE_LOGIN_TIMEOUT', 0.25, create=True):
            self.assertTrue(self.login().json['success'])
        self.assertLess(self.submit.call_args.kwargs['timeout'], 0.22)

    def test_login_response_does_not_wait_for_the_exam_update(self):
        release = threading.Event()
        finished = threading.Event()

        def slow_exam_update(user):
            release.wait(0.8)
            finished.set()

        self.submit.side_effect = None
        self.submit.return_value = self.response('<html>menu/top.jsp menu/mainFrame.jsp</html>')
        self.daily_exams.side_effect = start_daily_exam_update
        try:
            with patch('services.urp_service.update_daily_exams', side_effect=slow_exam_update):
                self.assertTrue(self.login().json['success'])
                self.assertFalse(finished.is_set())
                release.set()
                self.assertTrue(finished.wait(1))
        finally:
            release.set()

    def test_temporary_fallback_does_not_create_an_upstream_cookie_or_device_binding(self):
        result = self.login(bind=False).json
        self.assertTrue(result['success'])
        self.assertTrue(result['temporary'])
        self.assertFalse(result['bound'])
        status = self.client.get('/api/check_bind', headers=self.headers).json
        self.assertTrue(status['bound'])
        self.assertTrue(status['temporary'])
        self.assertEqual(list(self.temporary_root.rglob('*.json')), [])
        with get_db() as conn:
            self.assertIsNone(conn.execute('SELECT * FROM users').fetchone())

    def test_missing_or_wrong_saved_password_is_rejected_and_mismatch_counts_toward_limit(self):
        missing = self.login(username='unknown').json
        wrong = self.login(password='wrong').json
        self.assertFalse(missing['success'])
        self.assertFalse(wrong['success'])
        self.assertEqual(missing['message'], wrong['message'])
        self.assertEqual(wrong['message'], LOGIN_CREDENTIALS_ERROR)
        self.assertFalse(self.login(password='wrong').json['success'])
        self.assertEqual(self.login().status_code, 429)
        with get_db() as conn:
            self.assertIsNone(conn.execute('SELECT * FROM users').fetchone())

    def test_online_rejections_do_not_use_a_matching_saved_password(self):
        for reason in ('验证码不正确', '用户名或密码不正确', '账号已锁定'):
            with self.subTest(reason=reason):
                self.submit.side_effect = None
                self.submit.return_value = self.response(f'<p role="alert">{reason}</p>')
                self.assertFalse(self.login().json['success'])
        with get_db() as conn:
            self.assertIsNone(conn.execute('SELECT * FROM users').fetchone())

    def test_gateway_unavailable_can_fall_back_but_other_http_errors_cannot(self):
        self.get.return_value = self.response('', status=403)
        self.assertFalse(self.login().json['success'])
        self.get.return_value = self.response('', status=503)
        self.assertTrue(self.login().json['success'])

    def test_saved_plaintext_from_an_older_database_can_still_be_checked(self):
        with get_db() as conn:
            conn.execute('UPDATE user_account SET password = ? WHERE username = ?', ('教务密码', 'student'))
        self.assertTrue(self.login().json['offline'])

    def test_encrypted_password_with_the_wrong_key_fails_closed(self):
        with patch.dict(os.environ, {'URP_CREDENTIAL_KEY': Fernet.generate_key().decode()}):
            self.assertFalse(self.login(bind=False).json['success'])
        self.assertEqual(list(self.temporary_root.glob('*')), [])

    def test_wechat_bind_uses_the_same_saved_credentials(self):
        token = create_session('offline-wechat')
        headers = {'Authorization': f'Bearer {token}'}
        response = self.client.post('/api/wechat/bind', headers=headers, json={
            'username': 'student', 'password': '教务密码',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['bound'])
        with get_db() as conn:
            self.assertEqual(conn.execute('SELECT password FROM user_account').fetchone()['password'], self.ciphertext)


if __name__ == '__main__':
    unittest.main()
