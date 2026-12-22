"""使用临时 Unix 套接字验证教务线路，不连接校园网。"""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from flask import Flask
from urllib3.exceptions import NewConnectionError

from routes.admin_routes import admin_bp
from services import config_service, urp_transport
from urp.login import URP_login
from urp.query import URP_query


BASE = 'http://192.168.16.207:9001/'


class CampusTransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(urp_transport, '_RUNTIME', self.root))
        self.enterContext(patch.object(config_service, 'CONFIG_FILE', str(self.root / 'config.json')))
        self.enterContext(patch.dict(os.environ, {
            'ADMIN_KEY': 'test-operations-key',
            'URP_ROUTING_DB_PATH': str(self.root / 'routing.db'),
        }))
        self.settings = {
            'transport': 'v5vpn',
            'direct_urls': [{'url': BASE, 'enabled': True}],
        }
        self.status = {'online': True, 'ports': [9001], 'latency_ms': 12, 'checked_at': int(time.time())}
        self.write_status()

    def write_status(self):
        (self.root / 'status.json').write_text(json.dumps(self.status))

    def test_admin_validation_and_stale_status(self):
        app = Flask(__name__)
        app.register_blueprint(admin_bp)
        client = app.test_client()
        endpoint = '/api/admin/urp-routing'
        headers = {'X-Admin-Key': 'test-operations-key'}

        def save():
            return client.post(endpoint, headers=headers, json=self.settings)

        self.assertEqual(save().json['v5vpn'], self.status)
        self.assertEqual(client.get(endpoint, headers=headers).json['settings'], self.settings)
        for invalid in ('https://192.168.16.207:9001/', BASE + 'sub/', BASE.replace('9001', '9005'),
                        'http://other.invalid:9001/', BASE.replace('9001', '9002')):
            self.settings['direct_urls'][0]['url'] = invalid
            self.assertEqual(save().status_code, 400)
        self.settings['direct_urls'][0]['url'] = BASE
        self.settings['direct_urls'][0]['enabled'] = False
        self.assertEqual(save().status_code, 400)
        self.settings['direct_urls'][0]['enabled'] = True
        self.status['checked_at'] -= 151
        self.write_status()
        self.assertEqual(save().status_code, 400)
        self.assertFalse(client.get(endpoint, headers=headers).json['v5vpn']['online'])
        self.settings['transport'] = 'auto'
        self.assertEqual(save().status_code, 200)
        self.settings['transport'] = 'unknown'
        self.assertEqual(save().status_code, 400)

    def serve(self, response):
        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(self.root / '9001.sock'))
        listener.listen()
        listener.settimeout(2)
        self.received = b''

        def handle():
            with listener.accept()[0] as conn:
                conn.settimeout(2)
                while not self.received.endswith(b'item=1'):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    self.received += chunk
                conn.sendall(response)

        worker = threading.Thread(target=handle)
        worker.start()
        self.addCleanup(worker.join, 3)

    def session(self, transport):
        with config_service.use_config_snapshot({'urp_routing': dict(self.settings, transport=transport)}):
            if transport == 'auto':
                with patch('urp.query.load_user_cookies', return_value=({}, None)):
                    session = URP_query(BASE, 'test').x
            else:
                session = URP_login(BASE, 'test', 'dummy', persist_cookies=False).x
        self.addCleanup(session.close)
        session.cookies.set('TEST', 'ok')
        return session

    def test_forced_socket_preserves_http_and_rejects_redirect(self):
        self.serve(b'HTTP/1.1 307 Redirect\r\nLocation: https://example.invalid/\r\nContent-Length: 0\r\n\r\n')
        session = self.session('v5vpn')
        with patch('urllib3.connection.HTTPConnection._new_conn', side_effect=AssertionError), \
                self.assertRaisesRegex(requests.ConnectionError, '超出'):
            session.post(BASE + 'submit?a=b', data='item=1', timeout=2,
                         proxies={'http': 'http://proxy.invalid'})
        self.assertIn(b'POST /submit?a=b HTTP/1.1', self.received)
        self.assertIn(b'Host: 192.168.16.207:9001', self.received)
        self.assertIn(b'Cookie: TEST=ok', self.received)

    def test_auto_falls_back_on_connect_failure(self):
        self.serve(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
        with patch('urllib3.connection.HTTPConnection._new_conn', side_effect=NewConnectionError(None, 'test')) as direct:
            response = self.session('auto').post(BASE, data='item=1', timeout=2)
        direct.assert_called_once()
        self.assertEqual(response.text, 'ok')
        self.assertEqual(response.url, BASE)

    def test_auto_keeps_fallback_for_one_login_only(self):
        session = self.session('auto')
        with patch('urllib3.connection.HTTPConnection._new_conn', side_effect=NewConnectionError(None, 'test')) as direct:
            for step in ('form', 'captcha', 'submit'):
                self.serve(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
                self.assertEqual(session.post(BASE + step, data='item=1', timeout=2).text, 'ok')
                (self.root / '9001.sock').unlink()
            direct.assert_called_once()
            self.serve(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
            self.assertEqual(self.session('auto').post(BASE, data='item=1', timeout=2).text, 'ok')
            self.assertEqual(direct.call_count, 2)

    def test_auto_never_replays_after_write(self):
        local, remote = (self.enterContext(sock) for sock in socket.socketpair())
        remote.shutdown(socket.SHUT_WR)
        with patch('urllib3.connection.HTTPConnection._new_conn', return_value=local), \
                patch.object(urp_transport._V5Connection, '_new_conn', side_effect=AssertionError), \
                self.assertRaises(requests.ConnectionError):
            self.session('auto').post(BASE, data='item=1', timeout=2)
        self.assertIn(b'item=1', remote.recv(4096))

    def test_forced_offline_never_uses_direct(self):
        (self.root / 'status.json').write_text('malformed')
        with patch('urllib3.connection.HTTPConnection._new_conn', side_effect=AssertionError), \
                self.assertRaises(requests.ConnectionError):
            self.session('v5vpn').get(BASE, timeout=2)
