"""双 VPN（ZeroTier 与 V5VPN）独立端口可用性检测与接口测试。"""
import json
import multiprocessing
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from flask import Flask
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from routes.admin_routes import admin_bp
from services import config_service, urp_routing_store, urp_transport, urp_vpn_health


PORTS = (9001, 9002, 9003, 9004)
CAMPUS_URLS = [f'http://192.168.16.207:{port}/' for port in PORTS]
def _http_response(status_line, body=b'', extra_headers=b''):
    return (
        status_line + b'\r\n'
        b'Content-Type: text/html; charset=utf-8\r\n'
        b'Connection: close\r\n'
        + extra_headers
        + f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii')
        + body
    )


LOGIN_HTML = _http_response(b'HTTP/1.1 200 OK', b'<form name="loginForm" action="loginAction.do"></form>')
NON_LOGIN_HTML = _http_response(b'HTTP/1.1 200 OK', b'<html><body>ok</body></html>')
REDIRECT_RESPONSE = _http_response(
    b'HTTP/1.1 302 Found',
    b'',
    b'Location: http://192.168.16.207:9001/other\r\n',
)


def _make_response(status_code, body=b'', headers=None):
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = body
    resp._content_consumed = True
    resp.headers.update(headers or {})
    return resp


def _mp_worker_refresh(db_path, runtime_dir, config_file, gate_file, done_file, now_val, slow_port):
    """独立子进程复现：9001 迅速成功、9002 阻塞等待 gate_file，验证不覆盖他进程更新的 9001 失败记录。"""
    os.environ['URP_ROUTING_DB_PATH'] = db_path
    with patch.object(urp_transport, '_RUNTIME', Path(runtime_dir)), \
            patch.object(config_service, 'CONFIG_FILE', config_file):
        def fake_probe(url, **kwargs):
            if url.endswith(f':{slow_port}/'):
                Path(done_file).write_text('9001-ready', encoding='utf-8')
                deadline = time.monotonic() + 5
                while not Path(gate_file).exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                return {'status': 'ok', 'latency_ms': 30, 'reason': ''}
            return {'status': 'ok', 'latency_ms': 10, 'reason': ''}

        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_probe):
            urp_vpn_health.refresh_vpn_port_comparison(now=now_val)


def _mp_worker_late_write(db_path, url, status, checked_at, write_now):
    os.environ['URP_ROUTING_DB_PATH'] = db_path
    urp_routing_store.record_vpn_line_health(
        'zerotier', url, status=status, checked_at=checked_at,
        latency_ms=10 if status == 'ok' else None,
        reason='' if status == 'ok' else '连接超时',
        now=write_now,
    )


def _mp_worker_real_clock_record_before_lock(db_path, url, ready_file, gate_file):
    """使用真实系统时间：先取 probe 时间，在进入写锁前暂停等待他进程提交更新失败，再尝试落库。"""
    os.environ['URP_ROUTING_DB_PATH'] = db_path
    probe_ts = time.time()
    Path(ready_file).write_text(str(probe_ts), encoding='utf-8')
    deadline = time.monotonic() + 5
    while not Path(gate_file).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    urp_routing_store.record_vpn_line_health(
        'zerotier', url, status='ok', checked_at=probe_ts, latency_ms=8, reason='',
    )


def _mp_worker_real_clock_clear_before_lock(db_path, url, ready_file, gate_file):
    """使用真实系统时间：先取清理截止时间，在进入写锁前暂停等待他进程写入更新记录，再执行清理。"""
    os.environ['URP_ROUTING_DB_PATH'] = db_path
    cutoff_ts = time.time()
    Path(ready_file).write_text(str(cutoff_ts), encoding='utf-8')
    deadline = time.monotonic() + 5
    while not Path(gate_file).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    urp_routing_store.clear_vpn_line_health('v5vpn', url, before_or_at=cutoff_ts)


def _mp_worker_real_clock_commit(db_path, transport, url, status):
    os.environ['URP_ROUTING_DB_PATH'] = db_path
    urp_routing_store.record_vpn_line_health(
        transport, url, status=status, checked_at=time.time(),
        latency_ms=11 if status == 'ok' else None,
        reason='' if status == 'ok' else '连接超时',
    )


class DualVpnPortHealthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(urp_transport, '_RUNTIME', self.root))
        self.enterContext(patch.object(config_service, 'CONFIG_FILE', str(self.root / 'config.json')))
        self.enterContext(patch.dict(os.environ, {
            'ADMIN_KEY': 'test-admin-secret',
            'URP_ROUTING_DB_PATH': str(self.root / 'routing.db'),
        }))
        self.settings = {
            'transport': 'auto',
            'direct_urls': [{'url': url, 'enabled': True} for url in CAMPUS_URLS],
        }
        config_service.save_config({'urp_routing': self.settings})
        self.app = Flask(__name__)
        self.app.register_blueprint(admin_bp)
        self.client = self.app.test_client()
        self.headers = {'X-Admin-Key': 'test-admin-secret'}

    def write_v5_status(self, *, online=True, ports=(9001, 9002, 9003, 9004), latency_ms=15, checked_at=None):
        payload = {
            'online': online,
            'ports': list(ports),
            'latency_ms': latency_ms,
            'checked_at': int(time.time()) if checked_at is None else checked_at,
        }
        (self.root / 'status.json').write_text(json.dumps(payload), encoding='utf-8')
        return payload

    def serve_unix_socket(self, port, response_bytes, *, count=1):
        sock_path = self.root / f'{port}.sock'
        if sock_path.exists():
            sock_path.unlink()
        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(sock_path))
        listener.listen(4)
        listener.settimeout(3)
        received = []

        def handle():
            for _ in range(count):
                try:
                    conn, _ = listener.accept()
                except OSError:
                    break
                with conn:
                    conn.settimeout(2)
                    data = b''
                    while b'\r\n\r\n' not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    received.append(data)
                    conn.sendall(response_bytes)

        worker = threading.Thread(target=handle, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        return received

    def serve_tcp_http(self, response_bytes, *, count=1):
        listener = self.enterContext(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        listener.listen(4)
        listener.settimeout(3)
        received = []

        def handle():
            for _ in range(count):
                try:
                    conn, _ = listener.accept()
                except OSError:
                    break
                with conn:
                    conn.settimeout(2)
                    data = b''
                    while b'\r\n\r\n' not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    received.append(data)
                    conn.sendall(response_bytes)

        worker = threading.Thread(target=handle, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        return port, received

    def test_both_lines_ok_and_credentials_not_sent(self):
        settings = {'transport': 'zerotier', 'direct_urls': [{'url': CAMPUS_URLS[0], 'enabled': True}]}
        config_service.save_config({'urp_routing': settings})
        self.write_v5_status(ports=[9001])
        v5_received = self.serve_unix_socket(9001, LOGIN_HTML)

        def fake_direct(url, **kwargs):
            return {'status': 'ok', 'latency_ms': 11, 'reason': ''}

        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_direct):
            data = urp_vpn_health.refresh_vpn_port_comparison(settings)

        self.assertEqual(data['lines']['zerotier']['available'], 1)
        self.assertEqual(data['lines']['zerotier']['total'], 1)
        self.assertEqual(data['lines']['v5vpn']['available'], 1)
        self.assertEqual(data['lines']['v5vpn']['total'], 1)
        row = data['rows'][0]
        self.assertEqual(row['zerotier']['status'], 'ok')
        self.assertEqual(row['v5vpn']['status'], 'ok')
        self.assertIsNotNone(row['v5vpn']['latency_ms'])
        self.assertEqual(len(v5_received), 1)
        self.assertNotIn(b'Cookie:', v5_received[0])
        self.assertNotIn(b'Authorization:', v5_received[0])

    def test_opposite_results_on_same_port_and_auto_mode_never_falls_back(self):
        # transport='auto' 下，9001 ZeroTier 失败但 V5VPN 成功，9002 ZeroTier 成功但 V5VPN 本地套接字失败。
        settings = {
            'transport': 'auto',
            'direct_urls': [
                {'url': CAMPUS_URLS[0], 'enabled': True},
                {'url': CAMPUS_URLS[1], 'enabled': True},
            ],
        }
        config_service.save_config({'urp_routing': settings})
        self.write_v5_status(ports=[9001, 9002])
        self.serve_unix_socket(9001, LOGIN_HTML)
        # 故意不创建 9002.sock，即使 status.json 宣称 9002 在线，本地套接字检测必须报失败。

        def direct_send(adapter_self, request, **kwargs):
            if request.url == CAMPUS_URLS[0]:
                raise requests.exceptions.ConnectTimeout('direct timeout')
            return _make_response(200, b'<form name="loginForm" action="loginAction.do"></form>')

        with patch.object(urp_vpn_health._DirectProbeAdapter, 'send', autospec=True, side_effect=direct_send):
            data = urp_vpn_health.refresh_vpn_port_comparison(settings)

        row_9001, row_9002 = data['rows']
        self.assertEqual(row_9001['zerotier']['status'], 'failed')
        self.assertEqual(row_9001['zerotier']['reason'], '连接超时')
        self.assertEqual(row_9001['v5vpn']['status'], 'ok')

        self.assertEqual(row_9002['zerotier']['status'], 'ok')
        self.assertEqual(row_9002['v5vpn']['status'], 'failed')
        self.assertIn('本地套接字', row_9002['v5vpn']['reason'])

        self.assertEqual(data['lines']['zerotier']['available'], 1)
        self.assertEqual(data['lines']['zerotier']['failed'], 1)
        self.assertEqual(data['lines']['v5vpn']['available'], 1)
        self.assertEqual(data['lines']['v5vpn']['failed'], 1)

    def test_partial_failure_both_failed_and_unauthorized_port_never_dialed(self):
        self.write_v5_status(ports=[9001, 9002])
        self.serve_unix_socket(9001, LOGIN_HTML)
        self.serve_unix_socket(9002, LOGIN_HTML)
        # 即使 9003.sock 存在，9003 不在 status.json 授权交集中，绝不允许拨号。
        v5_9003 = self.serve_unix_socket(9003, LOGIN_HTML)

        def fake_direct(url, **kwargs):
            if url in (CAMPUS_URLS[0], CAMPUS_URLS[2]):
                return {'status': 'ok', 'latency_ms': 14, 'reason': ''}
            return {'status': 'failed', 'latency_ms': None, 'reason': '无法建立直连连接'}

        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_direct):
            data = urp_vpn_health.refresh_vpn_port_comparison(self.settings)

        self.assertEqual(v5_9003, [])
        statuses = [(row['port'], row['zerotier']['status'], row['v5vpn']['status']) for row in data['rows']]
        self.assertEqual(statuses, [
            (9001, 'ok', 'ok'),
            (9002, 'failed', 'ok'),
            (9003, 'ok', 'failed'),
            (9004, 'failed', 'failed'),
        ])
        self.assertEqual(data['lines']['zerotier']['available'], 2)
        self.assertEqual(data['lines']['zerotier']['total'], 4)
        self.assertEqual(data['lines']['v5vpn']['available'], 2)
        self.assertEqual(data['lines']['v5vpn']['total'], 4)

    def test_never_infers_from_old_route_history_or_v5_summary_and_preserves_production_state(self):
        settings = {'transport': 'auto', 'direct_urls': [{'url': CAMPUS_URLS[0], 'enabled': True}]}
        config_service.save_config({'urp_routing': settings})
        # 预先写入历史成功与已验证记录，同时写在线 status.json，但未执行按线路独立检测。
        probe = urp_routing_store.claim_route_probe(CAMPUS_URLS[0], now=1000)
        urp_routing_store.finish_route_probe(probe, success=True)
        lease = urp_routing_store.reserve_login([CAMPUS_URLS[0]], source='web', now=1005)
        urp_routing_store.settle_login(lease, 'success', now=1006)
        self.write_v5_status(ports=[9001], checked_at=1010)

        snapshot = urp_vpn_health.get_vpn_port_comparison(settings, now=1015)
        self.assertEqual(snapshot['rows'][0]['zerotier']['status'], 'unknown')
        self.assertEqual(snapshot['rows'][0]['v5vpn']['status'], 'unknown')
        self.assertEqual(snapshot['lines']['zerotier']['available'], 0)
        self.assertEqual(snapshot['lines']['v5vpn']['available'], 0)

        # 将生产路由置为 zerotier 隔离（且关闭 V5VPN 兜底或在 zerotier 模式下），再执行双线路独立检测（均成功），
        # 无凭据探活绝不得清除或修改 route_verification 隔离态，且不增加 login_attempts。
        zt_settings = {'transport': 'zerotier', 'direct_urls': [{'url': CAMPUS_URLS[0], 'enabled': True}]}
        config_service.save_config({'urp_routing': zt_settings})
        urp_routing_store.mark_route_unavailable(CAMPUS_URLS[0], 1020, transport='zerotier')
        before_metrics = urp_routing_store.get_login_metrics(zt_settings, now=1025)
        self.assertEqual(before_metrics[0]['status'], 'quarantined')
        self.assertEqual(before_metrics[0]['attempts_15m'], 1)

        self.write_v5_status(ports=[9001], checked_at=1025)
        self.serve_unix_socket(9001, LOGIN_HTML)
        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 9, 'reason': ''}):
            refreshed = urp_vpn_health.refresh_vpn_port_comparison(zt_settings, now=1026)

        self.assertEqual(refreshed['rows'][0]['zerotier']['status'], 'ok')
        self.assertEqual(refreshed['rows'][0]['v5vpn']['status'], 'ok')
        after_metrics = urp_routing_store.get_login_metrics(zt_settings, now=1026)
        self.assertEqual(after_metrics[0]['status'], 'quarantined')
        self.assertEqual(after_metrics[0]['attempts_15m'], 1)

        # 聚合 lines 必须准确表达「可达但已隔离」语义
        states = urp_routing_store.get_route_channel_states(zt_settings, now=1026)
        unified = urp_vpn_health.build_unified_lines(zt_settings, after_metrics, refreshed, states)
        self.assertTrue(unified[0]['runtime']['quarantined'])
        self.assertTrue(unified[0]['runtime']['reachable_but_quarantined'])
        self.assertEqual(unified[0]['runtime']['status_label'], '可达但已隔离')
        self.assertTrue(unified[0]['runtime']['can_recover'])

    def test_missing_stale_unsupported_and_disabled_states(self):
        settings = {
            'transport': 'zerotier',
            'direct_urls': [
                {'url': CAMPUS_URLS[0], 'enabled': True},
                {'url': CAMPUS_URLS[1], 'enabled': False},
                {'url': 'https://urp-custom.example.edu/', 'enabled': True},
            ],
        }
        # 1. 缺失 status.json 且无探测记录
        snap_missing = urp_vpn_health.get_vpn_port_comparison(settings, now=2000)
        self.assertEqual(snap_missing['rows'][0]['zerotier']['status'], 'unknown')
        self.assertEqual(snap_missing['rows'][0]['v5vpn']['status'], 'unknown')
        self.assertIn('状态文件', snap_missing['rows'][0]['v5vpn']['reason'])
        self.assertEqual(snap_missing['rows'][1]['zerotier']['status'], 'disabled')
        self.assertEqual(snap_missing['rows'][1]['v5vpn']['status'], 'disabled')
        self.assertEqual(snap_missing['rows'][2]['zerotier']['status'], 'unknown')
        self.assertEqual(snap_missing['rows'][2]['v5vpn']['status'], 'unsupported')
        self.assertEqual(snap_missing['lines']['zerotier']['total'], 2)
        self.assertEqual(snap_missing['lines']['zerotier']['disabled'], 1)
        self.assertEqual(snap_missing['lines']['v5vpn']['total'], 1)
        self.assertEqual(snap_missing['lines']['v5vpn']['unsupported'], 1)
        self.assertEqual(snap_missing['lines']['v5vpn']['disabled'], 1)

        # 2. 过期：status.json 超过 150s，且已写入的 ZeroTier 记录超过 150s
        self.write_v5_status(ports=[9001], checked_at=2000)
        urp_routing_store.record_vpn_line_health(
            'zerotier', CAMPUS_URLS[0], status='failed', checked_at=2000, latency_ms=None, reason='连接超时',
        )
        urp_routing_store.record_vpn_line_health(
            'v5vpn', CAMPUS_URLS[0], status='ok', checked_at=2000, latency_ms=17, reason='',
        )
        snap_stale = urp_vpn_health.get_vpn_port_comparison(settings, now=2152)
        self.assertEqual(snap_stale['rows'][0]['zerotier']['status'], 'stale')
        self.assertEqual(snap_stale['rows'][0]['zerotier']['checked_at'], 2000)
        self.assertIn('连接超时', snap_stale['rows'][0]['zerotier']['reason'])
        self.assertEqual(snap_stale['rows'][0]['v5vpn']['status'], 'stale')
        self.assertEqual(snap_stale['rows'][0]['v5vpn']['checked_at'], 2000)
        self.assertEqual(snap_stale['rows'][0]['v5vpn']['runtime_checked_at'], 2000)
        self.assertEqual(snap_stale['rows'][0]['v5vpn']['latency_ms'], 17)

        # 过期时刷新不得拨号 V5VPN 套接字，也不得探测停用线路
        v5_9001 = self.serve_unix_socket(9001, LOGIN_HTML)
        probed_urls = []
        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=lambda u, **kw: (probed_urls.append(u), {'status': 'ok', 'latency_ms': 5, 'reason': ''})[1]):
            refreshed_stale = urp_vpn_health.refresh_vpn_port_comparison(settings, now=2160)
        self.assertEqual(v5_9001, [])
        self.assertNotIn(CAMPUS_URLS[1], probed_urls)
        self.assertEqual(refreshed_stale['rows'][0]['v5vpn']['status'], 'stale')

    def test_v5_runtime_timestamp_separation_recovery_invalidation_and_clock_rollback(self):
        # (3a) 空库仅 9004 不在就绪列表：首次 GET 不应把 runtime 时间冒充为独立检测时间。
        self.write_v5_status(ports=[9001, 9002, 9003], checked_at=1500)
        first = urp_vpn_health.get_vpn_port_comparison(self.settings, now=1510)
        self.assertIsNone(first['checked_at'])
        row_9004 = first['rows'][3]
        self.assertEqual(row_9004['v5vpn']['status'], 'failed')
        self.assertIsNone(row_9004['v5vpn']['checked_at'])
        self.assertEqual(row_9004['v5vpn']['runtime_checked_at'], 1500)

        # (3b) 端口记录 1400 / 21 ms，状态文件 1500，读时 1700：21 ms 必须仍配对 1400，不得错配到 1500。
        urp_routing_store.record_vpn_line_health(
            'v5vpn', CAMPUS_URLS[0], status='ok', checked_at=1400, latency_ms=21, reason='',
        )
        stale_mismatch = urp_vpn_health.get_vpn_port_comparison(self.settings, now=1700)
        cell_9001 = stale_mismatch['rows'][0]['v5vpn']
        self.assertEqual(cell_9001['status'], 'stale')
        self.assertEqual(cell_9001['latency_ms'], 21)
        self.assertEqual(cell_9001['checked_at'], 1400)
        self.assertEqual(cell_9001['runtime_checked_at'], 1500)

        # (3c) 检测开始时 V5 离线，完成前切回在线但无 9001.sock：不得复用 1400 的旧成功。
        self.write_v5_status(online=False, ports=[], checked_at=1510)

        def direct_and_flip_v5_online(url, **kwargs):
            self.write_v5_status(online=True, ports=[9001], checked_at=1511)
            return {'status': 'ok', 'latency_ms': 10, 'reason': ''}

        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=direct_and_flip_v5_online):
            recovered = urp_vpn_health.refresh_vpn_port_comparison(self.settings, now=1512)
        self.assertEqual(recovered['rows'][0]['v5vpn']['status'], 'unknown')
        self.assertIsNone(recovered['rows'][0]['v5vpn']['checked_at'])

        # (3d) 时钟回退导致库中存在未来时间戳（2000 > 当前 1900）：必须拒绝当成有效 ok，且新探测能覆盖修复。
        self.write_v5_status(online=True, ports=[9001], checked_at=1890)
        urp_routing_store.record_vpn_line_health(
            'zerotier', CAMPUS_URLS[0], status='ok', checked_at=2000, latency_ms=8, reason='',
        )
        urp_routing_store.record_vpn_line_health(
            'v5vpn', CAMPUS_URLS[0], status='ok', checked_at=2000, latency_ms=9, reason='',
        )
        rolled = urp_vpn_health.get_vpn_port_comparison(self.settings, now=1900)
        self.assertEqual(rolled['rows'][0]['zerotier']['status'], 'unknown')
        self.assertIsNone(rolled['rows'][0]['zerotier']['checked_at'])
        self.assertEqual(rolled['rows'][0]['v5vpn']['status'], 'unknown')
        self.assertIsNone(rolled['rows'][0]['v5vpn']['checked_at'])

        self.serve_unix_socket(9001, LOGIN_HTML)
        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 12, 'reason': ''}):
            repaired = urp_vpn_health.refresh_vpn_port_comparison(self.settings, now=1905)
        self.assertEqual(repaired['rows'][0]['zerotier']['status'], 'ok')
        self.assertEqual(repaired['rows'][0]['zerotier']['checked_at'], 1905)
        self.assertEqual(repaired['rows'][0]['v5vpn']['status'], 'ok')
        self.assertEqual(repaired['rows'][0]['v5vpn']['checked_at'], 1905)

    def test_strict_login_form_matching_rejects_commented_and_false_forms(self):
        cases = [
            (b'<html><!-- <form name="loginForm" action="loginAction.do"></form> --></html>', 'failed'),
            (b'<form name="loginformBackup" action="/maintenance"></form><!-- loginAction.do -->', 'failed'),
            (b'<form name="loginform" action="loginAction.do"></form>', 'failed'),
            (b'<form name=" loginForm " action="loginAction.do"></form>', 'failed'),
            (b'<form name="loginForm" action="/maintenance.do"></form><!-- loginAction.do -->', 'failed'),
            (b'<template><form name="loginForm" action="loginAction.do"></form></template>', 'failed'),
            (b'<noscript><form name="loginForm" action="loginAction.do"></form></noscript>', 'failed'),
            (b'<form name="loginForm" action="https://other.invalid/loginAction.do"></form>', 'failed'),
            (b'<form name="loginForm" action="/urp/loginAction.do?from=1"></form>', 'ok'),
        ]
        for body, expected in cases:
            port, _ = self.serve_tcp_http(_http_response(b'HTTP/1.1 200 OK', body))
            res = urp_vpn_health.probe_zerotier_url(f'http://127.0.0.1:{port}/')
            self.assertEqual(res['status'], expected, msg=f'body={body!r} got={res!r}')

    def test_unified_ttl_boundary_149_150_151_and_fractional_subsecond(self):
        settings = {'transport': 'zerotier', 'direct_urls': [{'url': CAMPUS_URLS[0], 'enabled': True}]}
        urp_routing_store.record_vpn_line_health(
            'zerotier', CAMPUS_URLS[0], status='ok', checked_at=1797956000.0, latency_ms=10, reason='', now=1797956000.0,
        )
        self.write_v5_status(ports=[9001], checked_at=1797956000)
        urp_routing_store.record_vpn_line_health(
            'v5vpn', CAMPUS_URLS[0], status='ok', checked_at=1797956000.0, latency_ms=15, reason='', now=1797956000.0,
        )

        # 149s -> 均有效
        at_149 = urp_vpn_health.get_vpn_port_comparison(settings, now=1797956149.0)
        self.assertEqual(at_149['rows'][0]['zerotier']['status'], 'ok')
        self.assertEqual(at_149['rows'][0]['v5vpn']['status'], 'ok')
        self.assertAlmostEqual(at_149['rows'][0]['zerotier']['expires_at'], 1797956150.0)

        # 恰好 150s -> 前后端统一过期
        at_150 = urp_vpn_health.get_vpn_port_comparison(settings, now=1797956150.0)
        self.assertEqual(at_150['rows'][0]['zerotier']['status'], 'stale')
        self.assertEqual(at_150['rows'][0]['v5vpn']['status'], 'stale')

        # 151s & 300s -> 持续过期
        for offset in (151.0, 300.0):
            snap = urp_vpn_health.get_vpn_port_comparison(settings, now=1797956000.0 + offset)
            self.assertEqual(snap['rows'][0]['zerotier']['status'], 'stale')
            self.assertEqual(snap['rows'][0]['v5vpn']['status'], 'stale')

        # 亚秒边界：1797956000.9 于 1797956150.1 读取（真实 149.2 秒），仍 ok 且携带精确 expires_at 与 snapshot_ts
        urp_routing_store.record_vpn_line_health(
            'zerotier', CAMPUS_URLS[0], status='ok', checked_at=1797956000.9, latency_ms=10, reason='', now=1797956001.0,
        )
        frac = urp_vpn_health.get_vpn_port_comparison(settings, now=1797956150.1)
        self.assertEqual(frac['rows'][0]['zerotier']['status'], 'ok')
        self.assertAlmostEqual(frac['rows'][0]['zerotier']['expires_at'], 1797956150.9)
        self.assertAlmostEqual(frac['snapshot_ts'], 1797956150.1)

    def test_get_endpoints_are_strictly_readonly_and_active_probe_records_invalidations(self):
        settings = {'transport': 'v5vpn', 'direct_urls': [{'url': CAMPUS_URLS[0], 'enabled': True}]}
        config_service.save_config({'urp_routing': settings})
        self.write_v5_status(online=True, ports=[9001], checked_at=1400)
        urp_routing_store.record_vpn_line_health(
            'v5vpn', CAMPUS_URLS[0], status='ok', checked_at=1400.0, latency_ms=21, reason='', now=1400.0,
        )
        # 1. V5VPN 离线时，纯只读 GET 绝不得写入 vpn_line_invalidations
        self.write_v5_status(online=False, ports=[], checked_at=1500)
        with patch.object(urp_routing_store, 'mark_vpn_line_invalidated', wraps=urp_routing_store.mark_vpn_line_invalidated) as mark_spy:
            offline_snap = urp_vpn_health.get_vpn_port_comparison(settings, now=1500)
            self.assertEqual(offline_snap['rows'][0]['v5vpn']['status'], 'failed')
            self.assertTrue(offline_snap['rows'][0]['v5vpn']['daemon_offline'])
            get_resp = self.client.get('/api/admin/urp-routing', headers=self.headers)
            health_resp = self.client.get('/api/admin/urp-routing/vpn-health', headers=self.headers)
            self.assertEqual(get_resp.status_code, 200)
            self.assertEqual(health_resp.status_code, 200)
            self.assertEqual(mark_spy.call_count, 0, '只读 GET 路径绝不得隐式写库')

        # 2. 写路径（主动探活 POST）观察到离线时写入失效边界并清除旧记录
        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 10, 'reason': ''}):
            urp_vpn_health.refresh_vpn_port_comparison(settings, now=1505)

        # 3. 状态文件于 1511 切回在线（无 port_details 旧版且无 9001.sock），不得复用 1400 旧成功
        self.write_v5_status(online=True, ports=[9001], checked_at=1511)
        recovered_get = urp_vpn_health.get_vpn_port_comparison(settings, now=1512)
        self.assertEqual(recovered_get['rows'][0]['v5vpn']['status'], 'unknown')
        self.assertIsNone(recovered_get['rows'][0]['v5vpn']['checked_at'])
        self.assertEqual(recovered_get['rows'][0]['v5vpn']['runtime_checked_at'], 1511)

        # 4. 冷却期结束后经本地套接字复测成功（1540 > 1505 + 30），恢复为 ok
        self.serve_unix_socket(9001, LOGIN_HTML)
        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 9, 'reason': ''}):
            reverified = urp_vpn_health.refresh_vpn_port_comparison(settings, now=1540)
        self.assertEqual(reverified['rows'][0]['v5vpn']['status'], 'ok')
        self.assertEqual(reverified['rows'][0]['v5vpn']['source'], 'socket_probe')
        self.assertEqual(reverified['rows'][0]['v5vpn']['checked_at'], 1540)

    def test_cross_process_stale_success_never_overwrites_newer_failure(self):
        settings = {
            'transport': 'zerotier',
            'direct_urls': [
                {'url': CAMPUS_URLS[0], 'enabled': True},
                {'url': CAMPUS_URLS[1], 'enabled': True},
            ],
        }
        config_file = str(self.root / 'config.json')
        config_service.save_config({'urp_routing': settings})
        db_path = str(self.root / 'routing.db')
        gate_file = str(self.root / 'gate')
        done_file = str(self.root / 'done')

        ctx = multiprocessing.get_context('spawn')
        proc_a = ctx.Process(
            target=_mp_worker_refresh,
            args=(db_path, str(self.root), config_file, gate_file, done_file, 1400.0, 9002),
        )
        proc_a.start()
        try:
            deadline = time.monotonic() + 5
            while not Path(done_file).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(Path(done_file).exists(), '进程 A 未按预期启动并写入 9001')

            # 等待 9001 在进程 A 侧落库（最多 2 秒），随后由进程 B 写入 1410 的 9001 失败
            deadline = time.monotonic() + 2
            while ('zerotier', CAMPUS_URLS[0]) not in urp_routing_store.load_vpn_line_health([CAMPUS_URLS[0]]):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)

            proc_b = ctx.Process(
                target=_mp_worker_late_write,
                args=(db_path, CAMPUS_URLS[0], 'failed', 1410.0, 1410.0),
            )
            proc_b.start()
            proc_b.join(5)
            self.assertEqual(proc_b.exitcode, 0)

            # 放行进程 A 完成剩余 9002，同时再验证独立迟到进程 C 试图以 1400 写库（当前时钟 1415）被拒绝
            Path(gate_file).write_text('go', encoding='utf-8')
            proc_a.join(5)
            self.assertEqual(proc_a.exitcode, 0)

            proc_c = ctx.Process(
                target=_mp_worker_late_write,
                args=(db_path, CAMPUS_URLS[0], 'ok', 1400.0, 1415.0),
            )
            proc_c.start()
            proc_c.join(5)
            self.assertEqual(proc_c.exitcode, 0)
        finally:
            if proc_a.is_alive():
                proc_a.terminate()
                proc_a.join(2)

        snap = urp_vpn_health.get_vpn_port_comparison(settings, now=1420.0)
        self.assertEqual(snap['rows'][0]['zerotier']['status'], 'failed')
        self.assertEqual(snap['rows'][0]['zerotier']['checked_at'], 1410)
        self.assertEqual(snap['rows'][1]['zerotier']['status'], 'ok')
        self.assertEqual(snap['rows'][1]['zerotier']['checked_at'], 1400)

    def test_real_clock_multiprocess_write_and_clear_lock_races(self):
        db_path = str(self.root / 'routing.db')
        ctx = multiprocessing.get_context('spawn')

        # 场景 A：进程 A 持较早真实时间在进入写锁前暂停，进程 B 写入更新失败，放行 A 后不得覆盖 B
        ready_a = str(self.root / 'ready_a')
        gate_a = str(self.root / 'gate_a')
        proc_a = ctx.Process(
            target=_mp_worker_real_clock_record_before_lock,
            args=(db_path, CAMPUS_URLS[0], ready_a, gate_a),
        )
        proc_a.start()
        try:
            deadline = time.monotonic() + 5
            while not Path(ready_a).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(Path(ready_a).exists())
            time.sleep(0.02)

            proc_b = ctx.Process(
                target=_mp_worker_real_clock_commit,
                args=(db_path, 'zerotier', CAMPUS_URLS[0], 'failed'),
            )
            proc_b.start()
            proc_b.join(5)
            self.assertEqual(proc_b.exitcode, 0)

            Path(gate_a).write_text('go', encoding='utf-8')
            proc_a.join(5)
            self.assertEqual(proc_a.exitcode, 0)
        finally:
            if proc_a.is_alive():
                proc_a.terminate()
                proc_a.join(2)

        recs = urp_routing_store.load_vpn_line_health([CAMPUS_URLS[0]])
        self.assertEqual(recs[('zerotier', CAMPUS_URLS[0])]['status'], 'failed')

        # 场景 B：进程 C 取清理截止时间后在写锁前暂停，进程 D 写入更新 V5 记录，放行 C 后不得误删 D
        ready_c = str(self.root / 'ready_c')
        gate_c = str(self.root / 'gate_c')
        proc_c = ctx.Process(
            target=_mp_worker_real_clock_clear_before_lock,
            args=(db_path, CAMPUS_URLS[0], ready_c, gate_c),
        )
        proc_c.start()
        try:
            deadline = time.monotonic() + 5
            while not Path(ready_c).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(Path(ready_c).exists())
            time.sleep(0.02)

            proc_d = ctx.Process(
                target=_mp_worker_real_clock_commit,
                args=(db_path, 'v5vpn', CAMPUS_URLS[0], 'ok'),
            )
            proc_d.start()
            proc_d.join(5)
            self.assertEqual(proc_d.exitcode, 0)

            Path(gate_c).write_text('go', encoding='utf-8')
            proc_c.join(5)
            self.assertEqual(proc_c.exitcode, 0)
        finally:
            if proc_c.is_alive():
                proc_c.terminate()
                proc_c.join(2)

        recs_after = urp_routing_store.load_vpn_line_health([CAMPUS_URLS[0]])
        self.assertIn(('v5vpn', CAMPUS_URLS[0]), recs_after)
        self.assertEqual(recs_after[('v5vpn', CAMPUS_URLS[0])]['status'], 'ok')

    def test_daemon_port_details_reused_without_duplicate_socket_probe_and_legacy_fallback(self):
        settings = {
            'transport': 'auto',
            'direct_urls': [
                {'url': CAMPUS_URLS[0], 'enabled': True},
                {'url': CAMPUS_URLS[1], 'enabled': True},
            ],
        }
        config_service.save_config({'urp_routing': settings})
        now_ts = int(time.time())
        # 新版 status.json 含新鲜逐端口明细（<=150s）：9001 ok，9002 failed
        payload = {
            'online': True,
            'ports': [9001],
            'latency_ms': 19,
            'checked_at': now_ts - 10,
            'port_details': {
                '9001': {'status': 'ok', 'latency_ms': 19, 'checked_at': now_ts - 10, 'reason': ''},
                '9002': {'status': 'failed', 'latency_ms': None, 'checked_at': now_ts - 10, 'reason': '上游返回 HTTP 503'},
            },
        }
        (self.root / 'status.json').write_text(json.dumps(payload), encoding='utf-8')

        # 1. GET 直接复用守护进程缓存，无“顶部在线、表格未知”矛盾
        snap = urp_vpn_health.get_vpn_port_comparison(settings, now=now_ts)
        self.assertEqual(snap['rows'][0]['v5vpn']['status'], 'ok')
        self.assertEqual(snap['rows'][0]['v5vpn']['source'], 'daemon_cache')
        self.assertEqual(snap['rows'][0]['v5vpn']['latency_ms'], 19)
        self.assertEqual(snap['rows'][1]['v5vpn']['status'], 'failed')
        self.assertEqual(snap['rows'][1]['v5vpn']['source'], 'daemon_cache')
        self.assertIn('503', snap['rows'][1]['v5vpn']['reason'])

        # 2. POST 探活时对已有新鲜 daemon_cache 的 9001 绝不重复向 V5VPN 套接字拨号
        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 11, 'reason': ''}), \
                patch.object(urp_vpn_health, 'probe_v5vpn_url', side_effect=AssertionError('不应重复探测 V5VPN 套接字')) as v5_spy:
            refreshed = urp_vpn_health.refresh_vpn_port_comparison(settings, now=now_ts)
        v5_spy.assert_not_called()
        self.assertEqual(refreshed['rows'][0]['v5vpn']['status'], 'ok')
        self.assertEqual(refreshed['rows'][0]['v5vpn']['source'], 'daemon_cache')

        # 3. 退回旧版 status.json（无 port_details 字段）：平滑回退到本地 socket 探测
        legacy_now = now_ts + 40
        self.write_v5_status(online=True, ports=[9001], checked_at=legacy_now - 2)
        self.serve_unix_socket(9001, LOGIN_HTML)
        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 12, 'reason': ''}):
            fallback_res = urp_vpn_health.refresh_vpn_port_comparison(settings, now=legacy_now)
        self.assertEqual(fallback_res['rows'][0]['v5vpn']['status'], 'ok')
        self.assertEqual(fallback_res['rows'][0]['v5vpn']['source'], 'socket_probe')

    def test_cross_process_lease_lock_and_30s_cooldown_reuse(self):
        settings = {'transport': 'zerotier', 'direct_urls': [{'url': CAMPUS_URLS[0], 'enabled': True}]}
        config_service.save_config({'urp_routing': settings})
        probe_calls = []

        def fake_zt(url, **kwargs):
            probe_calls.append(url)
            return {'status': 'ok', 'latency_ms': 12, 'reason': ''}

        # 第一次主动探活（t=2000）执行真实探测并进入 30s 冷却
        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_zt):
            first = urp_vpn_health.refresh_vpn_port_comparison(settings, now=2000.0)
        self.assertFalse(first['reused_cached'])
        self.assertFalse(first['in_progress'])
        self.assertEqual(first['cooldown_remaining_s'], 30)
        self.assertEqual(len(probe_calls), 1)

        # 冷却期内（t=2010，剩余 20s）重复调用不报错也不重复发探针
        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_zt):
            second = urp_vpn_health.refresh_vpn_port_comparison(settings, now=2010.0)
        self.assertTrue(second['reused_cached'])
        self.assertFalse(second['in_progress'])
        self.assertEqual(second['cooldown_remaining_s'], 20)
        self.assertEqual(len(probe_calls), 1)

        # 模拟另一 worker 持有跨进程 SQLite 租约锁（t=2040）时，并发请求立即返回 in_progress 不重复发探针
        held = urp_routing_store.acquire_vpn_health_probe_lease(owner='other-worker', now=2040.0, lease_seconds=20)
        self.assertTrue(held['acquired'])
        try:
            with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_zt):
                concurrent = urp_vpn_health.refresh_vpn_port_comparison(settings, now=2042.0)
            self.assertTrue(concurrent['reused_cached'])
            self.assertTrue(concurrent['in_progress'])
            self.assertGreater(concurrent['cooldown_remaining_s'], 0)
            self.assertEqual(len(probe_calls), 1)
        finally:
            urp_routing_store.release_vpn_health_probe_lease('other-worker', completed=False, now=2043.0)

        # 租约释放且冷却已过（t=2045 > 2000 + 30），允许发起新一轮探测
        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=fake_zt):
            third = urp_vpn_health.refresh_vpn_port_comparison(settings, now=2045.0)
        self.assertFalse(third['reused_cached'])
        self.assertEqual(len(probe_calls), 2)

    def test_patch_endpoint_decouples_mode_and_urls_with_409_conflict_and_async_probe(self):
        self.write_v5_status(online=True, ports=[9001, 9002, 9003, 9004])
        # 1. GET 返回 config_version 与统一 lines 数组（每条线路仅 1 次）
        initial = self.client.get('/api/admin/urp-routing', headers=self.headers)
        self.assertEqual(initial.status_code, 200)
        v1 = initial.json['config_version']
        self.assertTrue(v1)
        self.assertEqual(len(initial.json['lines']), 4)
        self.assertEqual([line['url'] for line in initial.json['lines']], CAMPUS_URLS)

        # 2. 单独 PATCH 切换 transport（不提交 direct_urls），不清空其他通道历史隔离态
        urp_routing_store.mark_route_unavailable(CAMPUS_URLS[1], time.time(), transport='zerotier')
        with patch.object(urp_vpn_health, 'schedule_background_vpn_probe', return_value=True) as async_spy:
            patch_mode = self.client.patch(
                '/api/admin/urp-routing',
                headers=self.headers,
                json={'transport': 'v5vpn', 'config_version': v1},
            )
        self.assertEqual(patch_mode.status_code, 200)
        self.assertEqual(patch_mode.json['settings']['transport'], 'v5vpn')
        self.assertEqual(len(patch_mode.json['settings']['direct_urls']), 4)
        v2 = patch_mode.json['config_version']
        self.assertNotEqual(v1, v2)
        # 切到 v5vpn 后 9002 不被 ZeroTier 隔离误杀
        self.assertFalse(patch_mode.json['lines'][1]['runtime']['quarantined'])
        # 切回 zerotier 仍保留 ZeroTier 历史隔离态
        with patch.object(urp_vpn_health, 'schedule_background_vpn_probe', return_value=True):
            back_zt = self.client.patch(
                '/api/admin/urp-routing',
                headers=self.headers,
                json={'transport': 'zerotier', 'config_version': v2},
            )
        self.assertEqual(back_zt.status_code, 200)
        self.assertTrue(back_zt.json['lines'][1]['runtime']['quarantined'])
        v3 = back_zt.json['config_version']

        # 3. 使用过期 config_version 提交 PATCH 返回 409 及最新快照
        conflict = self.client.patch(
            '/api/admin/urp-routing',
            headers=self.headers,
            json={'transport': 'auto', 'config_version': v1},
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertFalse(conflict.json['success'])
        self.assertEqual(conflict.json['code'], 'config_version_conflict')
        self.assertEqual(conflict.json['config_version'], v3)
        self.assertEqual(conflict.json['settings']['transport'], 'zerotier')

        # 4. 单独 PATCH 修改 direct_urls（保留原 transport）并触发非阻塞异步轻量补测
        new_urls = [
            {'url': CAMPUS_URLS[0], 'enabled': True},
            {'url': CAMPUS_URLS[1], 'enabled': False},
        ]
        with patch.object(urp_vpn_health, 'schedule_background_vpn_probe', return_value=True) as async_spy:
            patch_urls = self.client.patch(
                '/api/admin/urp-routing',
                headers=self.headers,
                json={'direct_urls': new_urls, 'config_version': v3},
            )
        self.assertEqual(patch_urls.status_code, 200)
        self.assertEqual(patch_urls.json['settings']['transport'], 'zerotier')
        self.assertEqual(patch_urls.json['settings']['direct_urls'], new_urls)
        self.assertTrue(patch_urls.json['async_probe_scheduled'])
        async_spy.assert_called_once()

    def test_single_port_gbk_redirect_header_error_is_isolated_from_batch(self):
        ok_port, _ = self.serve_tcp_http(LOGIN_HTML)
        bad_location = b'Location: http://127.0.0.1/' + '维护跳转'.encode('gbk') + b'\r\n'
        gbk_302 = _http_response(b'HTTP/1.1 302 Found', b'', bad_location)
        bad_port, _ = self.serve_tcp_http(gbk_302)

        settings = {
            'transport': 'zerotier',
            'direct_urls': [
                {'url': f'http://127.0.0.1:{ok_port}/', 'enabled': True},
                {'url': f'http://127.0.0.1:{bad_port}/', 'enabled': True},
            ],
        }
        config_service.save_config({'urp_routing': settings})
        resp = self.client.post('/api/admin/urp-routing/vpn-health', headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json['success'])
        rows = resp.json['vpn_comparison']['rows']
        self.assertEqual(rows[0]['zerotier']['status'], 'ok')
        self.assertEqual(rows[1]['zerotier']['status'], 'failed')
        self.assertTrue(rows[1]['zerotier']['reason'])
        self.assertEqual(resp.json['vpn_comparison']['lines']['zerotier']['available'], 1)
        self.assertEqual(resp.json['vpn_comparison']['lines']['zerotier']['failed'], 1)

    def test_comparison_db_failure_does_not_break_routing_get_or_drop_routes_on_save(self):
        with patch.object(urp_vpn_health, 'get_vpn_port_comparison', side_effect=sqlite3.OperationalError('locked')):
            get_resp = self.client.get('/api/admin/urp-routing', headers=self.headers)
            self.assertEqual(get_resp.status_code, 200)
            self.assertTrue(get_resp.json['success'])
            self.assertEqual(len(get_resp.json['routes']), 4)
            self.assertIsNone(get_resp.json['vpn_comparison'])
            self.assertIn('暂不可用', get_resp.json['vpn_comparison_error'])

            save_payload = {
                'transport': 'zerotier',
                'direct_urls': [{'url': url, 'enabled': False} for url in CAMPUS_URLS],
            }
            post_resp = self.client.post('/api/admin/urp-routing', headers=self.headers, json=save_payload)
            self.assertEqual(post_resp.status_code, 200)
            self.assertTrue(post_resp.json['success'])
            self.assertEqual(len(post_resp.json['routes']), 4)
            self.assertTrue(all(r['status'] == 'disabled' for r in post_resp.json['routes']))
            self.assertIsNone(post_resp.json['vpn_comparison'])
            self.assertIn('暂不可用', post_resp.json['vpn_comparison_error'])

    def test_refresh_rereads_latest_saved_config_when_disabled_mid_probe(self):
        disabled_settings = {
            'transport': 'zerotier',
            'direct_urls': [{'url': url, 'enabled': False} for url in CAMPUS_URLS],
        }

        def disable_mid_probe(url, **kwargs):
            config_service.save_config({'urp_routing': disabled_settings})
            return {'status': 'ok', 'latency_ms': 11, 'reason': ''}

        with patch.object(urp_vpn_health, 'probe_zerotier_url', side_effect=disable_mid_probe):
            resp = self.client.post('/api/admin/urp-routing/vpn-health', headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        rows = resp.json['vpn_comparison']['rows']
        self.assertTrue(all(not r['enabled'] for r in rows))
        self.assertTrue(all(r['zerotier']['status'] == 'disabled' and r['v5vpn']['status'] == 'disabled' for r in rows))

    def test_no_redirect_no_env_proxy_and_non_login_page_rejected(self):
        port_login, _ = self.serve_tcp_http(LOGIN_HTML)
        port_redir, _ = self.serve_tcp_http(REDIRECT_RESPONSE)
        port_plain, _ = self.serve_tcp_http(NON_LOGIN_HTML)
        # 故意注入不可达环境代理，确保 probe_zerotier_url 完全忽略环境代理。
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://127.0.0.1:1', 'HTTPS_PROXY': 'http://127.0.0.1:1'}):
            ok_res = urp_vpn_health.probe_zerotier_url(f'http://127.0.0.1:{port_login}/')
            redir_res = urp_vpn_health.probe_zerotier_url(f'http://127.0.0.1:{port_redir}/')
            plain_res = urp_vpn_health.probe_zerotier_url(f'http://127.0.0.1:{port_plain}/')

        self.assertEqual(ok_res['status'], 'ok')
        self.assertEqual(redir_res['status'], 'failed')
        self.assertIn('重定向', redir_res['reason'])
        self.assertEqual(plain_res['status'], 'failed')
        self.assertIn('不是教务登录页', plain_res['reason'])

    def test_api_requires_admin_auth_and_rejects_arbitrary_targets(self):
        # 无权限 403
        self.assertEqual(self.client.get('/api/admin/urp-routing/vpn-health').status_code, 403)
        self.assertEqual(self.client.post('/api/admin/urp-routing/vpn-health').status_code, 403)
        self.assertEqual(
            self.client.post('/api/admin/urp-routing/vpn-health', headers={'X-Admin-Key': 'wrong'}).status_code,
            403,
        )

        # 拒绝任意目标参数（JSON 与 Query）
        for resp in (
            self.client.post('/api/admin/urp-routing/vpn-health', headers=self.headers, json={'url': 'http://127.0.0.1:22/'}),
            self.client.post('/api/admin/urp-routing/vpn-health?url=http://127.0.0.1:22/', headers=self.headers),
            self.client.get('/api/admin/urp-routing/vpn-health?host=127.0.0.1', headers=self.headers),
        ):
            self.assertEqual(resp.status_code, 400)
            self.assertFalse(resp.json['success'])

        # 合法鉴权读写
        get_resp = self.client.get('/api/admin/urp-routing/vpn-health', headers=self.headers)
        self.assertEqual(get_resp.status_code, 200)
        self.assertTrue(get_resp.json['success'])
        self.assertEqual(len(get_resp.json['vpn_comparison']['rows']), 4)

        with patch.object(urp_vpn_health, 'probe_zerotier_url', return_value={'status': 'ok', 'latency_ms': 10, 'reason': ''}):
            post_resp = self.client.post('/api/admin/urp-routing/vpn-health', headers=self.headers)
        self.assertEqual(post_resp.status_code, 200)
        self.assertTrue(post_resp.json['success'])
        self.assertEqual(post_resp.json['vpn_comparison']['lines']['zerotier']['available'], 4)
        self.assertEqual(post_resp.headers.get('Cache-Control'), 'no-store')


if __name__ == '__main__':
    unittest.main()
