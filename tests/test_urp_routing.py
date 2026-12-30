"""线路配置兼容与会话分流的端到端回归。"""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from flask import Flask, g, jsonify

from auth import require_login
from routes.admin_routes import admin_bp
from services import config_service, urp_routing_store, urp_service
from urp.login import UpstreamUnavailableMessage
from urp.query import URP_query
from urp.session_store import load_user_cookies


DIRECT = [f'http://192.168.16.207:{port}/' for port in range(9001, 9005)]
GATEWAY = 'https://223.112.21.198:6443/7b68f983/'


class RoutingConfigurationTests(unittest.TestCase):
    def test_legacy_campus_routes_expand_and_exclude_gateway(self):
        legacy = {'urp_urls': [DIRECT[0], GATEWAY], 'current_url_index': 1}

        settings = config_service.get_urp_routing(legacy)

        self.assertEqual([row['url'] for row in settings['direct_urls']], DIRECT)
        self.assertEqual(settings['transport'], 'zerotier')

    def test_gateway_cannot_also_be_configured_as_a_direct_origin(self):
        with self.assertRaises(ValueError):
            config_service.validate_urp_routing({
                'transport': 'zerotier',
                'direct_urls': [{'url': 'https://223.112.21.198:6443/', 'enabled': True}],
            })


class URPRoutingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'URP_ROUTING_DB_PATH': str(self.root / 'routing.db')}))
        self.enterContext(patch('urp.session_store.USER_DATA_DIR', self.root / 'users'))
        self.config = {'urp_routing': {
            'transport': 'zerotier', 'direct_urls': [{'url': url, 'enabled': True} for url in DIRECT],
        }}
        self.enterContext(patch('services.config_service.get_config', return_value=self.config))
        # 登录线程通过 urp_service 已导入的 get_config 取快照，也应使用本用例的模式。
        self.enterContext(patch.object(urp_service, 'get_config', return_value=self.config))
        self.app = Flask(__name__)
        self.addCleanup(urp_service.invalidate_login_cache, 'student')

    def test_gateway_error_on_data_query_quarantines_the_route_immediately(self):
        url = DIRECT[0]
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(url), success=True)
        query = URP_query(url, 'student')
        self.addCleanup(query.x.close)
        response = requests.Response()
        response.url = url + 'cjSearchAction.do'
        response.status_code = 503
        with patch.object(query.x, 'request', return_value=response), self.assertRaises(requests.HTTPError):
            query.get_exam_sessions()

        rows = urp_routing_store.get_login_metrics(self.config['urp_routing'])
        self.assertEqual(rows[0]['status'], 'quarantined')
        self.assertIsNone(urp_routing_store.reserve_login(DIRECT[:1], source='web', require_verified=True))

    def test_missing_semester_list_is_a_query_error_only(self):
        url = DIRECT[0]
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(url), success=True)
        query = URP_query(url, 'student')
        self.addCleanup(query.x.close)
        response = requests.Response()
        response.url = url + 'cjSearchAction.do'
        response.status_code = 200
        response._content = b'<html><p>temporary page</p></html>'
        with patch.object(query.x, 'request', return_value=response), self.assertRaises(RuntimeError):
            query.get_exam_sessions()

        self.assertEqual(urp_routing_store.get_login_metrics(self.config['urp_routing'])[0]['status'], 'verified')

    def test_successful_login_and_protected_query_use_the_same_selected_origin(self):
        def login(url, username, password, **kwargs):
            class Gateway:
                def login(self):
                    return True, '登录成功', {'JSESSIONID': url}

                def is_logined(self):
                    cookies, _ = load_user_cookies(username, url)
                    return cookies.get('JSESSIONID') == url

                class x:
                    @staticmethod
                    def close():
                        pass

                    class cookies:
                        @staticmethod
                        def get_dict():
                            return {'JSESSIONID': url}

            return Gateway()

        @self.app.get('/query')
        @require_login
        def query(user):
            return jsonify(url=config_service.get_current_urp_url())

        # Balance between routes already verified by the monitor.
        for offset, url in enumerate(DIRECT):
            probe = urp_routing_store.claim_route_probe(url, now=100 + 60 * offset)
            urp_routing_store.finish_route_probe(probe, success=True)

        with patch('urp.URP_login', side_effect=login) as gateway, \
                patch('auth.get_user_by_device', return_value={'username': 'student', 'password': 'pw'}):
            with self.app.test_request_context():
                self.assertTrue(urp_service.urp_login('another-account', 'pw')[0])
            with self.app.test_request_context():
                self.assertTrue(urp_service.urp_login('student', 'pw')[0])
            actual_url = gateway.call_args.args[0]
            self.assertNotEqual(actual_url, gateway.call_args_list[0].args[0])
            response = self.app.test_client().get('/query', headers={'X-Device-ID': 'device'})

        self.assertEqual(response.json['url'], actual_url)

    def test_retired_mode_cannot_be_saved(self):
        self.app.register_blueprint(admin_bp)
        with patch.dict(os.environ, {'ADMIN_KEY': 'test-only'}):
            client = self.app.test_client()
            r = client.post('/api/admin/urp-routing', headers={'X-Admin-Key': 'test-only'},
                            json={'mode': 'vpn', 'direct_urls': [], 'vpn_url': GATEWAY})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(client.get('/api/admin/vpn-credentials').status_code, 404)

    def test_automatic_login_selects_another_line_and_exposes_it_to_the_query(self):
        occupied = urp_routing_store.reserve_login(DIRECT, source='web')
        with self.app.test_request_context(), patch('urp.URP_login') as gateway:
            gateway.return_value.is_logined.return_value = False
            gateway.return_value.login_check_uncertain = False
            gateway.return_value.login.return_value = (True, '登录成功', {'JSESSIONID': 'upstream'})
            success, details = urp_service.check_login_status('student', 'pw')
            self.assertTrue(success)
            self.assertNotEqual(details.url, occupied.url)
            self.assertEqual(config_service.get_current_urp_url(), details.url)
            self.assertEqual(urp_routing_store.get_affinity('student'), details.url)
        rows = urp_routing_store.get_login_metrics(self.config['urp_routing'])
        self.assertEqual(sum(row['success_15m'] for row in rows), 1)

    def test_temporary_status_reuses_the_origin_of_its_cookie(self):
        session_id = 'a' * 32
        directory = self.root / session_id
        directory.mkdir()
        (directory / 'cookie.json').write_text(json.dumps({
            'url_fingerprint': config_service.urp_url_fingerprint(DIRECT[2]),
        }))
        with self.app.test_request_context(), patch('urp.URP_login') as gateway, \
                patch('services.temporary_session_service.TEMPORARY_DATA_ROOT', str(self.root)):
            g.temporary_session = {'session_id': session_id, 'username': 'student'}
            gateway.return_value.is_logined.return_value = True
            self.assertTrue(urp_service.check_login_status('student', None)[0])
            self.assertEqual(gateway.call_args.args[0], DIRECT[2])

    def test_all_disabled_lines_report_outage_without_contacting_the_school(self):
        for line in self.config['urp_routing']['direct_urls']:
            line['enabled'] = False
        with self.app.test_request_context(), patch('urp.URP_login') as gateway:
            success, message, cookies = urp_service.urp_login('student', 'pw')
        self.assertFalse(success)
        self.assertIsInstance(message, UpstreamUnavailableMessage)
        self.assertIsNone(cookies)
        gateway.assert_not_called()

    def test_timeout_records_once_and_keeps_route_occupied_until_worker_finishes(self):
        allow_finish, released = threading.Event(), threading.Event()
        release_login = urp_routing_store.release_login

        def delayed_login(**kwargs):
            allow_finish.wait(1)
            return True, '登录成功', {'JSESSIONID': 'late'}

        def release_and_signal(lease):
            release_login(lease)
            released.set()

        with self.app.test_request_context('/api/wechat/bind'), patch('urp.URP_login') as gateway, \
                patch.object(urp_service, 'INTERACTIVE_LOGIN_TIMEOUT', 0.1), \
                patch.object(urp_routing_store, 'release_login', side_effect=release_and_signal):
            gateway.return_value.waiting_for_upstream = True
            gateway.return_value.login.side_effect = delayed_login
            try:
                self.assertFalse(urp_service.urp_login('student', 'pw')[0])
                rows = urp_routing_store.get_login_metrics(self.config['urp_routing'])
                self.assertEqual(sum(row['in_flight'] for row in rows), 1)
                self.assertEqual(sum(row['timeouts_15m'] for row in rows), 1)
            finally:
                allow_finish.set()
                self.assertTrue(released.wait(2))
        rows = urp_routing_store.get_login_metrics(self.config['urp_routing'])
        self.assertEqual(sum(row['in_flight'] for row in rows), 0)
        self.assertEqual(sum(row['success_15m'] for row in rows), 0)
        self.assertIsNone(urp_routing_store.get_affinity('student'))

    def test_partial_login_body_timeout_is_distinct_from_an_unavailable_connection(self):
        from urllib3.exceptions import ReadTimeoutError
        from urp.login import URP_login, _LoginBudgetExhausted

        helper = URP_login(DIRECT[0], 'student', 'pw', persist_cookies=False)
        self.addCleanup(helper.x.close)
        wrapped = requests.ConnectionError(ReadTimeoutError(None, '/', 'read timed out'))
        for error, expected, upstream in (
            (wrapped, requests.ReadTimeout, True),
            (requests.ConnectionError('closed'), requests.ConnectionError, False),
            (_LoginBudgetExhausted('local'), _LoginBudgetExhausted, False),
        ):
            with self.subTest(error=type(error).__name__), patch.object(helper.x, 'get', side_effect=error):
                with self.assertRaises(expected):
                    helper._get_login_page()
                self.assertEqual(helper.upstream_timed_out, upstream)
                self.assertFalse(helper.waiting_for_upstream)

    def test_upstream_timeout_is_preserved_while_login_thread_closes_session(self):
        # 可控地让读取先超时、总时限后到期，复现两者之间登录线程仍在清理的情形。
        self.config['urp_routing']['direct_urls'] = [{'url': DIRECT[0], 'enabled': True}]
        closing, finish, released = threading.Event(), threading.Event(), threading.Event()
        close = requests.Session.close

        def hold_session_close(session):
            close(session)
            closing.set()
            finish.wait(3)

        def expire_during_cleanup(futures, timeout):
            self.assertTrue(closing.wait(2))
            return set(), set(futures)

        def on_release(lease):
            urp_routing_store.release_login(lease)
            released.set()

        with self.app.test_request_context(), \
                patch.object(requests.Session, 'get', side_effect=requests.ReadTimeout), \
                patch.object(requests.Session, 'close', hold_session_close), \
                patch.object(urp_service, 'wait', side_effect=expire_during_cleanup), \
                patch.object(urp_service, '_release_login_route', side_effect=on_release):
            try:
                ok, message, _ = urp_service.urp_login('student', 'pw', persist_cookies=False)
            finally:
                finish.set()
                self.assertTrue(released.wait(2))
        self.assertFalse(ok)
        self.assertIsInstance(message, UpstreamUnavailableMessage)
        self.assertEqual(message.reason, 'timeout')
        row, = urp_routing_store.get_login_metrics(self.config['urp_routing'])
        self.assertEqual((row['timeouts_15m'], row['in_flight'], row['status']), (1, 0, 'quarantined'))

    def test_admin_saves_and_reads_transport_and_lines(self):
        self.app.register_blueprint(admin_bp)
        client = self.app.test_client()
        self.assertEqual(client.get('/api/admin/urp-routing').status_code, 403)
        headers = {'X-Admin-Key': 'test-operations-key'}
        settings = self.config['urp_routing']
        settings['direct_urls'][0]['enabled'] = False
        with patch.dict(os.environ, {'ADMIN_KEY': headers['X-Admin-Key']}), \
                patch('services.config_service.CONFIG_FILE', str(self.root / 'config.json')):
            result = client.post('/api/admin/urp-routing', json=settings, headers=headers)
            snapshot = client.get('/api/admin/urp-routing', headers=headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(snapshot.json['settings'], settings)
        self.assertEqual(snapshot.json['routes'][0]['status'], 'disabled')
        self.assertEqual(len(snapshot.json['routes']), len(DIRECT))
        self.assertEqual(json.loads((self.root / 'config.json').read_text())['urp_routing'], settings)

    def recovery_client(self, *, configured=False):
        self.enterContext(patch.dict(os.environ, {
            'ADMIN_KEY': 'test-operations-key', 'URP_PROBE_ALLOW_HTTP': '1' if configured else '',
            'URP_PROBE_USERNAME': 'monitor' if configured else '',
            'URP_PROBE_PASSWORD': 'monitor-password' if configured else '',
        }))
        self.app.register_blueprint(admin_bp)
        self.headers = {'X-Admin-Key': 'test-operations-key'}
        self.endpoint = '/api/admin/urp-routing/recover'
        self.sign_in = self.enterContext(patch('services.urp_route_probe._sign_in', return_value=True))
        urp_routing_store.mark_route_unavailable(DIRECT[0], 100)
        return self.app.test_client()

    def test_admin_recovers_only_after_new_dedicated_probe(self):
        client = self.recovery_client(configured=True)
        data = {'url': DIRECT[0]}
        self.assertEqual(client.post(self.endpoint, json=data).status_code, 403)
        row = client.get('/api/admin/urp-routing', headers=self.headers).json['routes'][0]
        self.assertEqual(row['recovery'], 'server')
        self.assertIsNone(urp_routing_store.reserve_login(DIRECT[:1], source='web'))
        result = client.post(self.endpoint, headers=self.headers, json=data)
        self.assertTrue(result.json['success'])
        self.sign_in.assert_called_once_with(DIRECT[0], 'monitor', 'monitor-password')
        self.assertIsNotNone(urp_routing_store.reserve_login(DIRECT[:1], source='web'))
        self.assertNotIn('monitor-password', result.get_data(as_text=True))

    def test_manual_probe_needs_explicit_http_consent_and_never_persists_credentials(self):
        client = self.recovery_client()
        row = client.get('/api/admin/urp-routing', headers=self.headers).json['routes'][0]
        self.assertEqual(row['recovery'], 'manual')
        data = {'url': DIRECT[0], 'account': {'username': 'operator', 'password': 'one-time-password'}}
        for consent in (False, 'true'):
            data['account']['allow_http'] = consent
            self.assertFalse(client.post(self.endpoint, headers=self.headers, json=data).json['success'])
        self.sign_in.assert_not_called()
        data['account']['allow_http'] = True
        result = client.post(self.endpoint, headers=self.headers, json=data)
        self.assertTrue(result.json['success'])
        self.sign_in.assert_called_once_with(DIRECT[0], 'operator', 'one-time-password')
        self.assertNotIn('one-time-password', result.get_data(as_text=True))
        self.assertNotIn(b'one-time-password', (self.root / 'routing.db').read_bytes())
        self.assertEqual(urp_routing_store.get_login_metrics(self.config['urp_routing'])[0]['status'], 'verified')

    def test_recovery_rejects_ineligible_routes_and_credentials(self):
        client = self.recovery_client(configured=True)
        settings = self.config['urp_routing']
        for data in ([], {}, {'url': GATEWAY}, {'url': DIRECT[1]}, {'url': 'https://unknown.example/'},
                     {'url': DIRECT[0], 'account': {}}):
            self.assertFalse(client.post(self.endpoint, headers=self.headers, json=data).json['success'])
        data = {'url': DIRECT[0]}
        settings['direct_urls'][0]['enabled'] = False
        self.assertFalse(client.post(self.endpoint, headers=self.headers, json=data).json['success'])
        self.sign_in.assert_not_called()

    def test_admin_retries_immediately_after_failure_uncertainty_and_rejection(self):
        client = self.recovery_client(configured=True)
        data = {'url': DIRECT[0]}
        self.sign_in.side_effect = [False, None, 'account_rejected', True]
        for now in (200, 201, 202):
            with patch('services.urp_routing_store.time.time', return_value=now):
                result = client.post(self.endpoint, headers=self.headers, json=data)
                self.assertFalse(result.json['success'])
                self.assertTrue(urp_routing_store.all_routes_in_cooldown(DIRECT[:1]))
        self.assertEqual(self.sign_in.call_count, 3)
        with patch('services.urp_routing_store.time.time', return_value=203):
            self.assertTrue(client.post(self.endpoint, headers=self.headers, json=data).json['success'])
        self.assertEqual(self.sign_in.call_count, 4)
        self.assertIsNone(urp_routing_store.claim_due_probe(DIRECT, now=300))
        self.assertIsNone(urp_routing_store.claim_route_probe(DIRECT[1], now=300))

    def test_manual_rejection_does_not_pause_another_server_account(self):
        client = self.recovery_client(configured=True)
        data = {'url': DIRECT[0], 'account': {'username': 'other', 'password': 'fake', 'allow_http': True}}
        self.sign_in.return_value = 'account_rejected'
        with patch.dict(os.environ, {'URP_PROBE_ALLOW_HTTP': '0'}), \
                patch('services.urp_routing_store.time.time', return_value=200):
            result = client.post(self.endpoint, headers=self.headers, json=data)
            self.assertFalse(result.json['success'])
        self.sign_in.assert_called_once_with(DIRECT[0], 'other', 'fake')
        self.sign_in.return_value = True
        with patch.dict(os.environ, {'URP_PROBE_ALLOW_HTTP': '0'}), \
                patch('services.urp_routing_store.time.time', return_value=201):
            self.assertTrue(client.post(self.endpoint, headers=self.headers, json=data).json['success'])
        self.assertIsNone(urp_routing_store.claim_due_probe(DIRECT, now=260))
        self.assertIsNotNone(urp_routing_store.claim_due_probe(DIRECT, now=261))

    def test_admin_waits_only_for_active_probe_and_can_retry_after_it_finishes(self):
        client = self.recovery_client(configured=True)
        data = {'url': DIRECT[0]}
        probe = urp_routing_store.claim_due_probe(DIRECT, now=200)
        with patch('services.urp_routing_store.time.time', return_value=201):
            self.assertEqual(client.post(self.endpoint, headers=self.headers, json=data).status_code, 409)
            self.sign_in.assert_not_called()
            self.assertTrue(urp_routing_store.finish_route_probe(probe, success=False))
            self.assertTrue(client.post(self.endpoint, headers=self.headers, json=data).json['success'])
            self.assertFalse(urp_routing_store.finish_route_probe(probe, success=False))

    def test_new_failure_during_admin_probe_invalidates_its_success(self):
        client = self.recovery_client(configured=True)

        def sign_in(url, *_):
            with patch('services.urp_routing_store.time.time', return_value=202):
                urp_routing_store.mark_route_unavailable(url, 201)
            return True

        self.sign_in.side_effect = sign_in
        with patch('services.urp_routing_store.time.time', return_value=200):
            result = client.post(self.endpoint, headers=self.headers, json={'url': DIRECT[0]})
        self.assertIn('状态已变化', result.json['message'])
        self.assertFalse(result.json['success'])
        self.assertTrue(urp_routing_store.all_routes_in_cooldown(DIRECT[:1]))

    def test_recover_supports_explicit_transport_channel(self):
        client = self.recovery_client(configured=True)
        # 同时隔离 v5vpn 通道的 DIRECT[0]
        urp_routing_store.mark_route_unavailable(DIRECT[0], 110, transport='v5vpn')
        with patch('services.urp_routing_store.time.time', return_value=200):
            res_v5 = client.post(self.endpoint, headers=self.headers, json={'url': DIRECT[0], 'transport': 'v5vpn'})
        self.assertEqual(res_v5.status_code, 200)
        self.assertTrue(res_v5.json['success'])
        # v5vpn 已恢复为 verified，zerotier 仍保持 quarantined
        states = urp_routing_store.get_route_channel_states(self.config['urp_routing'], now=205)
        self.assertEqual(states[DIRECT[0]]['channels']['v5vpn']['status'], 'verified')
        self.assertEqual(states[DIRECT[0]]['channels']['zerotier']['status'], 'quarantined')

    def test_patch_requires_non_empty_config_version_while_post_remains_compatible(self):
        self.app.register_blueprint(admin_bp)
        client = self.app.test_client()
        headers = {'X-Admin-Key': 'test-operations-key'}
        with patch.dict(os.environ, {'ADMIN_KEY': headers['X-Admin-Key']}), \
                patch('services.config_service.CONFIG_FILE', str(self.root / 'config.json')):
            config_service.save_config(self.config)
            for bad_payload in (
                {'direct_urls': []},
                {'direct_urls': [], 'config_version': ''},
                {'direct_urls': [], 'config_version': '   '},
                {'transport': 'auto'},
            ):
                res = client.patch('/api/admin/urp-routing', headers=headers, json=bad_payload)
                self.assertEqual(res.status_code, 400)
                self.assertFalse(res.json['success'])
            # 确认全站直连线路未被清空
            saved = config_service.get_urp_routing(fresh=True)
            self.assertEqual(len(saved['direct_urls']), len(DIRECT))
            # 旧版 POST 无 config_version 保持兼容
            post_res = client.post('/api/admin/urp-routing', headers=headers, json=saved)
            self.assertEqual(post_res.status_code, 200)

    def test_auto_relogin_same_url_and_query_honor_v5vpn_lease_without_touching_quarantined_zerotier(self):
        import socket
        from services import urp_transport
        from urp.session_store import save_user_cookies

        runtime_dir = self.root / 'v5vpn'
        runtime_dir.mkdir()
        (runtime_dir / 'status.json').write_text(json.dumps({
            'online': True, 'ports': [9001], 'latency_ms': 15, 'checked_at': int(time.time()),
        }), encoding='utf-8')
        self.config['urp_routing'] = {
            'transport': 'auto',
            'direct_urls': [{'url': DIRECT[0], 'enabled': True}],
        }
        # 9001: ZeroTier 隔离，V5VPN 已验证
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=100, transport='zerotier'), success=False)
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=161, transport='v5vpn'), success=True)
        save_user_cookies('student', DIRECT[0], {'JSESSIONID': 'expired'})

        observed = []

        class SpyLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.x = requests.Session()
                urp_transport.configure_urp_transport(self.x, self.url)
                self.login_check_uncertain = False
                observed.append((url, urp_transport.get_session_transport(self.x)))

            def is_logined(self):
                return False

            def login(self):
                self.x.cookies.set('JSESSIONID', 'fresh-v5')
                return True, '登录成功', {'JSESSIONID': 'fresh-v5'}

        with patch.object(urp_transport, '_RUNTIME', runtime_dir), \
                self.app.test_request_context(), \
                patch('urp.URP_login', SpyLogin):
            ok, details = urp_service.check_login_status('student', 'pw')
            self.assertTrue(ok)
            self.assertEqual(details.url, DIRECT[0])
            # 探测与自动重登均严格走 v5vpn，绝不走已隔离的 zerotier
            self.assertTrue(observed)
            self.assertTrue(all(ch == 'v5vpn' for _, ch in observed), msg=f'observed={observed}')

            # 后续独立新建的 URP_query 也直接选用 v5vpn，不重试已隔离直连
            query = URP_query(DIRECT[0], 'student')
            self.addCleanup(query.x.close)
            self.assertEqual(urp_transport.get_session_transport(query.x), 'v5vpn')
            # 模拟直连抛出断言异常，证明 V5VPN 查询绝不触碰直连 TCP
            listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            listener.bind(str(runtime_dir / '9001.sock'))
            listener.listen(2)
            listener.settimeout(2)

            def serve_once():
                with listener.accept()[0] as conn:
                    conn.settimeout(2)
                    conn.recv(4096)
                    conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')

            worker = threading.Thread(target=serve_once, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 2)
            with patch('urllib3.connection.HTTPConnection._new_conn', side_effect=AssertionError('不应尝试已隔离的 ZeroTier')):
                resp = query.x.get(DIRECT[0], timeout=2)
            self.assertEqual(resp.text, 'ok')

    def test_auto_relogin_cross_url_switch_and_query_use_target_v5vpn_channel(self):
        from services import urp_transport
        from urp.session_store import save_user_cookies

        runtime_dir = self.root / 'v5vpn-cross'
        runtime_dir.mkdir()
        (runtime_dir / 'status.json').write_text(json.dumps({
            'online': True, 'ports': [9001, 9002], 'latency_ms': 15, 'checked_at': int(time.time()),
        }), encoding='utf-8')
        self.config['urp_routing'] = {
            'transport': 'auto',
            'direct_urls': [
                {'url': DIRECT[0], 'enabled': True},
                {'url': DIRECT[1], 'enabled': True},
            ],
        }
        # 9001 原来已验证，9002 的 ZeroTier 已隔离而 V5VPN 已验证
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=100, transport='zerotier'), success=True)
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[1], now=161, transport='zerotier'), success=False)
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[1], now=222, transport='v5vpn'), success=True)
        urp_routing_store.remember_affinity('student', DIRECT[0], 230)
        save_user_cookies('student', DIRECT[0], {'JSESSIONID': 'old-9001'})

        relogin_seen = []

        class CrossUrlLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.x = requests.Session()
                urp_transport.configure_urp_transport(self.x, self.url)
                relogin_seen.append((url, urp_transport.get_session_transport(self.x)))

            def login(self):
                self.x.cookies.set('JSESSIONID', 'fresh-9002-v5')
                return True, '登录成功', {'JSESSIONID': 'fresh-9002-v5'}

        with patch.object(urp_transport, '_RUNTIME', runtime_dir), \
                self.app.test_request_context(), \
                patch('urp.URP_login', CrossUrlLogin):
            ok, details = urp_service.check_login_status('student', 'pw', failed_route=DIRECT[0])
            self.assertTrue(ok)
            self.assertEqual(details.url, DIRECT[1])
            self.assertEqual(relogin_seen, [(DIRECT[1], 'v5vpn')])

            query_9002 = URP_query(DIRECT[1], 'student')
            self.addCleanup(query_9002.x.close)
            self.assertEqual(urp_transport.get_session_transport(query_9002.x), 'v5vpn')

    def test_interactive_login_never_falls_back_to_quarantined_v5vpn(self):
        from urllib3.exceptions import NewConnectionError
        from services import urp_transport

        runtime_dir = self.root / 'v5vpn-q'
        runtime_dir.mkdir()
        (runtime_dir / 'status.json').write_text(json.dumps({
            'online': True, 'ports': [9001], 'latency_ms': 12, 'checked_at': int(time.time()),
        }), encoding='utf-8')
        self.config['urp_routing'] = {
            'transport': 'auto',
            'direct_urls': [{'url': DIRECT[0], 'enabled': True}],
        }
        # ZeroTier 已验证，V5VPN 已隔离（但守护进程仍在线）
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=100, transport='zerotier'), success=True)
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=161, transport='v5vpn'), success=False)

        with patch.object(urp_transport, '_RUNTIME', runtime_dir), \
                self.app.test_request_context(), \
                patch('urllib3.connection.HTTPConnection._new_conn', side_effect=NewConnectionError(None, 'zt down')), \
                patch.object(urp_transport._V5Connection, '_new_conn', side_effect=AssertionError('禁止回退已隔离的 V5VPN')):
            ok, msg, cookies = urp_service.urp_login('student', 'pw', persist_cookies=False)

        self.assertFalse(ok)
        self.assertIsNone(cookies)
        self.assertIsInstance(msg, UpstreamUnavailableMessage)
        states = urp_routing_store.get_route_channel_states(self.config['urp_routing'])
        self.assertEqual(states[DIRECT[0]]['channels']['zerotier']['status'], 'quarantined')
        self.assertEqual(states[DIRECT[0]]['channels']['v5vpn']['status'], 'quarantined')

    def test_interactive_login_timeout_after_v5vpn_fallback_quarantines_v5vpn_not_zerotier(self):
        import socket
        from urllib3.exceptions import NewConnectionError
        from services import urp_transport

        runtime_dir = self.root / 'v5vpn-timeout'
        runtime_dir.mkdir()
        (runtime_dir / 'status.json').write_text(json.dumps({
            'online': True, 'ports': [9001], 'latency_ms': 12, 'checked_at': int(time.time()),
        }), encoding='utf-8')
        self.config['urp_routing'] = {
            'transport': 'auto',
            'direct_urls': [{'url': DIRECT[0], 'enabled': True}],
        }
        # ZeroTier 与 V5VPN 均已验证，允许直连建连失败后回退 V5VPN
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=100, transport='zerotier'), success=True)
        urp_routing_store.finish_route_probe(urp_routing_store.claim_route_probe(DIRECT[0], now=161, transport='v5vpn'), success=True)

        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(runtime_dir / '9001.sock'))
        listener.listen(2)
        listener.settimeout(3)
        release_socket = threading.Event()

        def hang_upstream():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                release_socket.wait(3)

        worker = threading.Thread(target=hang_upstream, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(release_socket.set)

        existing_threads = set(threading.enumerate())
        try:
            with patch.object(urp_transport, '_RUNTIME', runtime_dir), \
                    self.app.test_request_context(), \
                    patch.object(urp_service, 'INTERACTIVE_LOGIN_TIMEOUT', 0.25), \
                    patch('urllib3.connection.HTTPConnection._new_conn', side_effect=NewConnectionError(None, 'zt connect refused')):
                ok, msg, cookies = urp_service.urp_login('student', 'pw', persist_cookies=False)
        finally:
            release_socket.set()
            # 超时通知可能先于后台释放租约，等本次登录退出后再清理临时库。
            for thread in set(threading.enumerate()) - existing_threads:
                if thread.name == 'urp-interactive-login':
                    thread.join(3)

        self.assertFalse(ok)
        self.assertIsNone(cookies)
        self.assertIsInstance(msg, UpstreamUnavailableMessage)
        self.assertEqual(msg.reason, 'timeout')
        # 切入 V5VPN 后等待上游超时：必须隔离 v5vpn，不得把 zerotier 记反隔离！
        states = urp_routing_store.get_route_channel_states(self.config['urp_routing'])
        self.assertEqual(states[DIRECT[0]]['channels']['v5vpn']['status'], 'quarantined')
        self.assertEqual(states[DIRECT[0]]['channels']['zerotier']['status'], 'verified')

    def test_v6_db_get_and_vpn_health_post_never_migrate_or_clear_route_verification(self):
        import sqlite3
        from contextlib import closing
        from services import urp_vpn_health

        db_path = self.root / 'v6_routing.db'
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.executescript('''
                CREATE TABLE login_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, source TEXT NOT NULL,
                    started_at REAL NOT NULL, released INTEGER NOT NULL DEFAULT 0, outcome TEXT, latency_ms INTEGER
                );
                CREATE TABLE route_health (url TEXT PRIMARY KEY, consecutive_failures INTEGER NOT NULL, cooldown_until REAL, probe_id INTEGER);
                CREATE TABLE login_affinity (digest BLOB PRIMARY KEY, url TEXT NOT NULL, started_at REAL NOT NULL);
                CREATE TABLE route_verification (url TEXT PRIMARY KEY, state TEXT NOT NULL, checked_at REAL NOT NULL);
                CREATE TABLE route_probe_lock (id INTEGER PRIMARY KEY CHECK (id = 1), url TEXT NOT NULL, started_at REAL NOT NULL);
                CREATE TABLE route_probe_history (url TEXT PRIMARY KEY, attempted_at REAL NOT NULL);
                CREATE TABLE route_probe_pause (id INTEGER PRIMARY KEY CHECK (id = 1), until_at REAL NOT NULL);
                CREATE TABLE manual_probe_pause (id INTEGER PRIMARY KEY CHECK (id = 1), until_at REAL NOT NULL);
                CREATE TABLE vpn_line_health (transport TEXT NOT NULL, url TEXT NOT NULL, status TEXT NOT NULL, checked_at REAL NOT NULL, latency_ms INTEGER, reason TEXT NOT NULL DEFAULT '', PRIMARY KEY (transport, url));
                CREATE TABLE vpn_line_invalidations (transport TEXT NOT NULL, url TEXT NOT NULL, invalidated_at REAL NOT NULL, PRIMARY KEY (transport, url));
                PRAGMA user_version = 6;
            ''')
            conn.execute('INSERT INTO route_verification VALUES (?, ?, ?)', (DIRECT[0], 'verified', 1700000000.0))

        self.app.register_blueprint(admin_bp)
        client = self.app.test_client()
        headers = {'X-Admin-Key': 'test-operations-key'}
        with patch.dict(os.environ, {'ADMIN_KEY': 'test-operations-key', 'URP_ROUTING_DB_PATH': str(db_path)}), \
                patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 10, 'reason': ''}):
            get_resp = client.get('/api/admin/urp-routing', headers=headers)
            self.assertEqual(get_resp.status_code, 200)
            self.assertTrue(get_resp.json.get('store_migration_required'))
            health_get = client.get('/api/admin/urp-routing/vpn-health', headers=headers)
            self.assertEqual(health_get.status_code, 200)
            health_post = client.post('/api/admin/urp-routing/vpn-health', headers=headers)
            self.assertEqual(health_post.status_code, 200)

        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 6)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM route_verification').fetchone()[0], 1)

        # 空路径下 GET 绝不创建文件
        missing_db = self.root / 'missing_routing.db'
        with patch.dict(os.environ, {'ADMIN_KEY': 'test-operations-key', 'URP_ROUTING_DB_PATH': str(missing_db)}):
            resp = client.get('/api/admin/urp-routing', headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(missing_db.exists())

    def test_auto_empty_allowed_transports_makes_zero_direct_requests_for_query_and_cookie_check(self):
        from services import urp_transport
        from urp.session_store import save_user_cookies

        runtime_dir = self.root / 'v5vpn-offline'
        runtime_dir.mkdir()
        # V5VPN 离线
        (runtime_dir / 'status.json').write_text(json.dumps({
            'online': False, 'ports': [], 'latency_ms': 0, 'checked_at': int(time.time()),
        }), encoding='utf-8')
        self.config['urp_routing'] = {
            'transport': 'auto',
            'direct_urls': [{'url': DIRECT[0], 'enabled': True}],
        }
        # ZeroTier 隔离 + V5VPN 离线 => available=()、all_routes_in_cooldown=True
        urp_routing_store.finish_route_probe(
            urp_routing_store.claim_route_probe(DIRECT[0], now=100, transport='zerotier'),
            success=False,
        )
        save_user_cookies('student', DIRECT[0], {'JSESSIONID': 'stale-cookie'})

        with patch.object(urp_transport, '_RUNTIME', runtime_dir), \
                self.app.test_request_context():
            self.assertEqual(urp_routing_store.get_available_transports(DIRECT[0], mode='auto'), ())
            self.assertTrue(urp_routing_store.all_routes_in_cooldown([DIRECT[0]], require_verified=True))

            with patch('urllib3.connection.HTTPConnection._new_conn', side_effect=AssertionError('不应发起直连请求')) as direct_conn, \
                    patch.object(urp_transport._V5Connection, '_new_conn', side_effect=AssertionError('不应发起 V5VPN 请求')) as v5_conn:
                # 1. 查询 Session 收到空可用通道集合，在建连前直接失败，发 0 次直连请求
                query = URP_query(DIRECT[0], 'student')
                self.addCleanup(query.x.close)
                with self.assertRaises(requests.ConnectionError):
                    query.get_exam_sessions()

                # 2. Cookie 检查与自动重登在无可用通道时同样发 0 次直连请求
                ok, details = urp_service.check_login_status('student', 'pw')
                self.assertFalse(ok)
                self.assertTrue(details.get('retryable'))

                # 3. 显式传入 allowed_transports=() 同样拦截，不会回退直连
                blocked_session = requests.Session()
                self.addCleanup(blocked_session.close)
                urp_transport.configure_urp_transport(blocked_session, DIRECT[0], allowed_transports=())
                with self.assertRaises(requests.ConnectionError):
                    blocked_session.get(DIRECT[0], timeout=1)

            direct_conn.assert_not_called()
            v5_conn.assert_not_called()

    def test_auto_cookie_check_skips_blocked_target_url_and_switches_to_healthy_url(self):
        from services import urp_transport
        from urp.session_store import save_user_cookies

        runtime_dir = self.root / 'v5vpn-offline-multi'
        runtime_dir.mkdir()
        (runtime_dir / 'status.json').write_text(json.dumps({
            'online': False, 'ports': [], 'latency_ms': 0, 'checked_at': int(time.time()),
        }), encoding='utf-8')
        self.config['urp_routing'] = {
            'transport': 'auto',
            'direct_urls': [
                {'url': DIRECT[0], 'enabled': True},
                {'url': DIRECT[1], 'enabled': True},
            ],
        }
        # 9001 无任何可用通道（ZeroTier 隔离 + V5VPN 离线），9002 的 ZeroTier 健康已验证
        urp_routing_store.finish_route_probe(
            urp_routing_store.claim_route_probe(DIRECT[0], now=100, transport='zerotier'),
            success=False,
        )
        urp_routing_store.finish_route_probe(
            urp_routing_store.claim_route_probe(DIRECT[1], now=161, transport='zerotier'),
            success=True,
        )
        urp_routing_store.remember_affinity('student', DIRECT[0], 200)
        save_user_cookies('student', DIRECT[0], {'JSESSIONID': 'cookie-9001'})

        called_urls = []

        class SwitchHealthyLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.x = requests.Session()
                urp_transport.configure_urp_transport(self.x, self.url)
                called_urls.append(url)

            def is_logined(self):
                raise AssertionError('已阻塞的 9001 不应发起 Cookie 探测')

            def login(self):
                self.x.cookies.set('JSESSIONID', 'fresh-9002')
                return True, '登录成功', {'JSESSIONID': 'fresh-9002'}

        with patch.object(urp_transport, '_RUNTIME', runtime_dir), \
                self.app.test_request_context(), \
                patch('urp.URP_login', SwitchHealthyLogin):
            ok, details = urp_service.check_login_status('student', 'pw')

        self.assertTrue(ok)
        self.assertEqual(details.url, DIRECT[1])
        self.assertEqual(called_urls, [DIRECT[1]])


if __name__ == '__main__':
    unittest.main()
