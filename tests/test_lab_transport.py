"""实验站线路回归。两条线路都用临时 Unix 套接字，不访问学校或真实账号。"""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer
from types import SimpleNamespace
from unittest.mock import patch

import requests
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from services import config_service, lab_service as lab, urp_transport


class _Server(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True

    def close_request(self, request):
        super().close_request(request)
        self.closed.release()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        self.server.seen.append((self.command, self.path, self.headers, body))
        if self.server.response is None:  # 收到请求后断开，无法确认是否提交成功。
            self.close_connection = True
            return
        status, headers, content = self.server.response
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(content) + self.server.missing_bytes))
        self.end_headers()
        self.wfile.write(content)

    do_POST = do_GET


class LabTransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(urp_transport, '_RUNTIME', self.root))
        self.enterContext(patch.object(lab, 'COOKIE_ROOT', self.root / 'cookies'))
        self.enterContext(patch.dict(lab._states, {}, clear=True))
        self.settings = {
            'transport': 'auto',
            'direct_urls': [{'url': 'http://192.168.16.207:9001/', 'enabled': True}],
        }
        self.enterContext(config_service.use_config_snapshot({'urp_routing': self.settings}))
        self.direct = self.server('direct')
        self.vpn = self.server('lab')
        self.healthy = dict(authorized=True, online=True, checked_at=int(time.time()),
                            latency_ms=120, validation_level='strict_form', reason='')
        self.write_status()
        self.attempts = []
        self.direct_error = None

        def connect(conn):
            self.assertEqual((conn.host, conn.port), ('192.168.16.235', 80))
            self.attempts.append(conn.timeout)
            if self.direct_error:
                raise self.direct_error
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(conn.timeout)
            sock.connect(self.direct.server_address)
            return sock

        self.enterContext(patch('urllib3.connection.HTTPConnection._new_conn', new=connect))
        self.session = self.enterContext(lab._new_state()['session'])

    def server(self, name):
        server = self.enterContext(_Server(str(self.root / (name + '.sock')), _Handler))
        server.seen = []
        server.closed = threading.Semaphore(0)
        server.missing_bytes = 0
        server.response = (200, {'Connection': 'close'}, name.encode())
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def write_status(self, **changes):
        (self.root / 'lab.json').write_text(json.dumps(dict(self.healthy, **changes)))

    def test_auto_prefers_direct_with_short_connect_timeout(self):
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'direct')
        self.assertEqual(self.attempts, [0.8])
        self.assertFalse(self.vpn.seen)

    def test_auto_fails_over_before_sending_and_keeps_one_session(self):
        self.direct_error = ConnectTimeoutError('test')
        self.vpn.response = (200, {'Connection': 'close', 'Set-Cookie': 'sid=fixture; Path=/'}, b'lab')
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://ignored.invalid', 'NO_PROXY': ''}):
            for path in (lab.LOGIN, lab.CAPTCHA):
                self.assertEqual(lab._request(self.session, 'GET', path).text, 'lab')
        self.direct_error = None
        result = lab._request(self.session, 'POST', lab.LOGIN, data={'field': 'test'})
        self.assertEqual(result.url, lab.BASE + lab.LOGIN)
        self.assertEqual(self.attempts, [0.8])
        self.assertFalse(self.direct.seen)
        self.assertEqual(len(self.vpn.seen), 3)
        method, path, headers, body = self.vpn.seen[-1]
        self.assertEqual((method, path, body), ('POST', lab.LOGIN, b'field=test'))
        self.assertEqual(headers['Host'], '192.168.16.235')
        self.assertEqual(headers['Cookie'], 'sid=fixture')
        with lab._new_state()['session'] as next_session:
            self.assertEqual(lab._request(next_session, 'GET', lab.LOGIN).text, 'direct')
        self.assertIsNone(self.direct.seen[0][2].get('Cookie'))

    def test_lab_grant_is_independent_of_academic_health_and_isolation(self):
        (self.root / 'status.json').write_text('{"online":false,"ports":[]}')
        self.direct_error = NewConnectionError(None, 'direct unavailable')
        with urp_transport.use_allowed_transports(()), urp_transport.use_forced_transport('zerotier'):
            self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'lab')
        self.assertFalse(urp_transport.get_v5vpn_status()['online'])

    def test_no_stale_or_unverified_fallback_even_if_teaching_is_healthy(self):
        (self.root / 'status.json').write_text(json.dumps(
            dict(online=True, ports=[9001, 9002, 9003, 9004], checked_at=time.time())))
        self.direct_error = NewConnectionError(None, 'test')
        status = self.root / 'lab.json'
        for change in (None, 'invalid', '[]', {'online': False}, {'authorized': False}, {'authorized': 1},
                       {'validation_level': ''}, {'checked_at': time.time() - 150},
                       {'checked_at': time.time() + 60}, {'checked_at': 'invalid'}, {'checked_at': float('nan')}):
            with self.subTest(change=change):
                if change is None:
                    status.unlink()
                elif isinstance(change, str):
                    status.write_text(change)
                else:
                    self.write_status(**change)
                with self.assertRaises(lab.LabError):
                    lab._request(self.session, 'GET', lab.LOGIN)
                self.assertEqual(self.attempts[-1], 5)
        self.assertFalse(self.vpn.seen)

    def test_mode_change_and_revocation_close_old_pool_without_losing_cookies(self):
        self.settings['transport'] = 'v5vpn'
        self.vpn.response = (200, {'Set-Cookie': 'sid=fixture; Path=/'}, b'vpn')
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'vpn')
        self.assertFalse(self.attempts)
        self.write_status(authorized=False)
        with self.assertRaises(lab.LabError):
            lab._request(self.session, 'POST', lab.LOGIN, data={'field': 'test'})
        self.assertFalse(self.attempts)
        self.settings['transport'] = 'auto'
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'direct')
        self.assertEqual(self.direct.seen[0][2]['Cookie'], 'sid=fixture')
        self.settings['transport'] = 'zerotier'
        self.write_status()
        self.direct_error = NewConnectionError(None, 'test')
        with self.assertRaises(lab.LabError):
            lab._request(self.session, 'GET', lab.LOGIN)
        self.assertEqual(len(self.vpn.seen), 1)

    def test_auto_revocation_or_missing_socket_returns_to_direct(self):
        self.vpn.response = (200, {}, b'vpn')
        self.direct_error = NewConnectionError(None, 'test')
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'vpn')
        self.direct_error = None
        self.write_status(online=False)
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'direct')
        self.write_status()
        (self.root / 'lab.sock').unlink()
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'direct')
        self.assertEqual(self.attempts, [0.8, 5, 5])

    def test_idle_lab_sessions_do_not_hold_the_eight_tunnel_slots(self):
        self.vpn.response = (200, {'Connection': 'keep-alive'}, b'vpn')
        self.direct_error = NewConnectionError(None, 'test')
        for index in range(9):
            with self.subTest(index=index):
                # 保留所有会话，模拟站点允许 keep-alive 且有多个账号陆续查询。
                session = self.enterContext(lab._new_state()['session'])
                self.assertEqual(lab._request(session, 'GET', lab.LOGIN).text, 'vpn')
                self.assertTrue(self.vpn.closed.acquire(timeout=0.5))

    def test_selected_vpn_refuses_new_connection_before_post_can_use_direct(self):
        self.direct_error = NewConnectionError(None, 'test')
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'lab')
        self.vpn.shutdown()
        self.vpn.server_close()
        self.assertTrue((self.root / 'lab.sock').is_socket())
        self.direct_error = None
        result = lab._request(self.session, 'POST', lab.LOGIN, data='item=1')
        self.assertEqual(result.text, 'direct')
        self.assertEqual([r[0] for r in self.vpn.seen], ['GET'])
        self.assertEqual([r[3] for r in self.direct.seen], [b'item=1'])

    def test_partial_response_only_resets_the_next_independent_request(self):
        self.direct_error = NewConnectionError(None, 'test')
        self.vpn.missing_bytes = 20
        with self.assertRaises(lab.LabError):
            lab._request(self.session, 'POST', '/student/upload.aspx', data='item=1')
        self.assertEqual([row[3] for row in self.vpn.seen], [b'item=1'])
        self.assertFalse(self.direct.seen)
        self.direct_error = None
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'direct')
        self.assertEqual(len(self.vpn.seen), 1)

    def test_multipart_upload_uses_the_lab_socket_once_and_keeps_its_length(self):
        self.direct_error = NewConnectionError(None, 'test')
        payload = b'%PDF-1.7\n' + bytes(range(256)) * 512
        response = lab._request(
            self.session, 'POST', '/student/upload.aspx?form=1', data={'__VIEWSTATE': 'state'},
            files={'UpFile': ('report.pdf', payload, 'application/pdf')}, timeout=lab.UPLOAD_TIMEOUT,
        )
        self.assertEqual(response.text, 'lab')
        self.assertFalse(self.direct.seen)
        self.assertEqual(len(self.vpn.seen), 1)
        method, path, headers, body = self.vpn.seen[0]
        self.assertEqual((method, path), ('POST', '/student/upload.aspx?form=1'))
        self.assertEqual(len(body), int(headers['Content-Length']))
        self.assertNotIn('Transfer-Encoding', headers)
        self.assertIn(b'__VIEWSTATE', body)
        self.assertIn(payload, body)

    def test_report_and_attachment_are_not_sent_again_when_the_reply_is_lost(self):
        key = ('fixture', 'device')
        lab._put(key, {'session': self.session, 'items': {'0': {'report': 'report-control'}}})
        form = SimpleNamespace(url=lab.BASE + '/student/upload.aspx', text='''
            <form><input name="__VIEWSTATE" type="hidden" value="before">
            <input type="file" name="UpFile"><input type="file" name="UpFile2">
            <input type="submit" name="btnSubmit" value="提交"></form>''')
        self.direct_error = NewConnectionError(None, 'test')
        self.vpn.missing_bytes = 5
        with patch.object(lab, '_postback', return_value=form), self.assertRaises(lab.LabUploadUnverified):
            lab.upload(key, '0', 'report', 'report.pdf', b'%PDF-fixture',
                       attachment=('data.bin', b'fixture-data'), web=True)
        self.assertFalse(self.direct.seen)
        self.assertEqual(len(self.vpn.seen), 1)
        _, _, headers, body = self.vpn.seen[0]
        self.assertEqual(len(body), int(headers['Content-Length']))
        self.assertIn(b'%PDF-fixture', body)
        self.assertIn(b'fixture-data', body)

    def test_never_replays_a_post_after_disconnect_or_http_error(self):
        for reply in (None, (503, {'Connection': 'close'}, b'maintenance')):
            with self.subTest(reply=reply):
                self.direct.response = reply
                with self.assertRaises(lab.LabError):
                    lab._request(self.session, 'POST', '/student/upload.aspx',
                                 files={'UpFile': ('report.pdf', b'%PDF-test')})
                self.assertFalse(self.vpn.seen)
        self.assertEqual(len(self.direct.seen), 2)
        self.assertTrue(all(b'%PDF-test' in row[3] for row in self.direct.seen))

    def test_vpn_failure_after_write_never_resubmits_to_either_channel(self):
        self.vpn.response = None
        self.direct_error = NewConnectionError(None, 'test')
        with self.assertRaises(lab.LabError):
            lab._request(self.session, 'POST', '/student/upload.aspx', data='item=1')
        self.assertEqual(self.attempts, [0.8])
        self.assertEqual([row[3] for row in self.vpn.seen], [b'item=1'])
        self.direct_error = None
        self.assertEqual(lab._request(self.session, 'GET', lab.LOGIN).text, 'direct')

    def test_rejects_other_hosts_and_redirects_without_forwarding(self):
        self.settings['transport'] = 'v5vpn'
        for url in ('https://192.168.16.235/', 'http://192.168.16.235:9001/',
                    'http://192.168.16.207:9001/', 'http://outside.invalid/'):
            with self.assertRaises(requests.ConnectionError):
                self.session.get(url, timeout=1)
        with self.assertRaises(requests.ConnectionError):
            self.session.get(lab.BASE, headers={'Host': 'outside.invalid'}, timeout=1)
        self.vpn.response = (307, {'Location': 'http://outside.invalid/'}, b'')
        with self.assertRaises(lab.LabError):
            lab._request(self.session, 'POST', lab.LOGIN, data='item=1')
        self.assertEqual(len(self.vpn.seen), 1)
        self.assertFalse(self.attempts)
