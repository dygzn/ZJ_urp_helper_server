"""线路配置兼容与会话分流的端到端回归。"""

import json
import os
import tempfile
import threading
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


if __name__ == '__main__':
    unittest.main()
