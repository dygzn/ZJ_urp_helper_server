"""为校园 HTTP 线路选择连接方式，保留教务地址、请求头和会话。"""
import json
import time
import socket
import threading
from pathlib import Path
from urllib.parse import urlsplit

import requests
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from services.config_service import (
    _CAMPUS_PORTS, campus_transport_port, get_urp_routing, normalize_urp_url,
)


_RUNTIME = Path('/run/urp-v5vpn')
V5VPN_STATUS_TTL = 150


def inspect_v5vpn_runtime(now=None):
    """Inspect local V5VPN daemon status.json without falling back or mutating state."""
    current = time.time() if now is None else now
    base = {
        'state': 'missing',
        'online': False,
        'ports': [],
        'latency_ms': None,
        'checked_at': None,
        'reason': '未检测到 V5VPN 状态文件',
    }
    try:
        raw = (_RUNTIME / 'status.json').read_bytes()
    except FileNotFoundError:
        return base
    except OSError:
        return {**base, 'reason': '无法读取 V5VPN 状态文件'}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {**base, 'state': 'unknown', 'reason': 'V5VPN 状态文件无效'}
    if not isinstance(data, dict):
        return {**base, 'state': 'unknown', 'reason': 'V5VPN 状态文件无效'}
    checked = data.get('checked_at')
    if type(checked) not in (int, float) or not 0 < checked <= current:
        return {**base, 'state': 'unknown', 'reason': 'V5VPN 状态时间无效'}
    checked_at = int(checked)
    if current - checked >= V5VPN_STATUS_TTL:
        return {
            **base,
            'state': 'stale',
            'checked_at': checked_at,
            'reason': f'V5VPN 状态已过期（超过 {V5VPN_STATUS_TTL} 秒未更新）',
        }
    if data.get('online') is not True or not isinstance(data.get('ports'), list):
        return {
            **base,
            'state': 'offline',
            'checked_at': checked_at,
            'reason': 'V5VPN 服务离线',
        }
    ports = sorted({p for p in data['ports'] if type(p) is int and p in _CAMPUS_PORTS})
    if not ports:
        return {
            **base,
            'state': 'offline',
            'checked_at': checked_at,
            'reason': 'V5VPN 未授权可用教务端口',
        }
    latency = data.get('latency_ms')
    return {
        'state': 'online',
        'online': True,
        'ports': ports,
        'latency_ms': latency if type(latency) is int and latency >= 0 else None,
        'checked_at': checked_at,
        'reason': '',
    }


def get_v5vpn_status():
    runtime = inspect_v5vpn_runtime()
    return {
        'online': runtime['online'],
        'ports': runtime['ports'],
        'latency_ms': runtime['latency_ms'],
        'checked_at': runtime['checked_at'],
    }


def validate_v5vpn_availability(settings, status):
    if settings.get('transport') != 'v5vpn':
        return
    if not status['online']:
        raise ValueError('V5VPN 离线或状态已过期，请检查服务后刷新。')
    for row in settings['direct_urls']:
        port = campus_transport_port(row['url'])
        if row['enabled'] and port not in status['ports']:
            raise ValueError(f'V5VPN 端口 {port} 暂不可用，请停用这条线路或稍后重试。')


class _V5Connection(HTTPConnection):
    def _new_conn(self):
        if self.port not in get_v5vpn_status()['ports']:
            raise NewConnectionError(self, 'V5VPN 端口不可用或状态已过期。')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(str(_RUNTIME / f'{self.port}.sock'))
            return sock
        except OSError as exc:
            sock.close()
            if isinstance(exc, TimeoutError):
                raise ConnectTimeoutError(self, 'V5VPN 连接超时。') from exc
            raise NewConnectionError(self, '无法连接 V5VPN 本地服务。') from exc


class _AutoConnection(_V5Connection):
    def _new_conn(self):
        # 只有建连阶段尚未写出请求，响应超时和断开都不能重发登录表单。
        original = self.timeout
        fallback = self.port in get_v5vpn_status()['ports']
        if fallback and self.vpn_selected.is_set():
            return super()._new_conn()
        try:
            if fallback and (original is None or isinstance(original, (int, float))):
                # 给备用线路保留时间，避免直连黑洞耗尽整个登录预算。
                self.timeout = 0.8 if original is None else min(0.8, original / 2)
            direct = HTTPConnection._new_conn(self)
        except ConnectTimeoutError:  # 含 NewConnectionError
            if not fallback:
                raise
        else:
            direct.settimeout(original)
            return direct
        finally:
            self.timeout = original
        vpn = super()._new_conn()
        self.vpn_selected.set()
        return vpn


class _V5Pool(HTTPConnectionPool):
    ConnectionCls = _V5Connection


class _AutoPool(HTTPConnectionPool):
    ConnectionCls = _AutoConnection

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 一次登录可能多次新建连接。切换后让验证码、提交沿用同一路径。
        self.vpn_selected = threading.Event()

    def _new_conn(self):
        conn = super()._new_conn()
        conn.vpn_selected = self.vpn_selected
        return conn


class _CampusAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, base, transport):
        super().__init__(max_retries=0)
        self.base = base
        # urllib3 默认共享该字典，不能影响其他请求或并行会话。
        pool = _AutoPool if transport == 'auto' else _V5Pool
        self.poolmanager.pool_classes_by_scheme = {'http': pool}

    def send(self, request, **kwargs):
        dest = urlsplit(request.url)
        if not self.base or f'{dest.scheme}://{dest.netloc}/' != self.base:
            raise requests.ConnectionError('教务请求超出已启用的校园线路。', request=request)
        # 使用原始路径，禁止环境代理接收教务流量或绕开本地套接字。
        return super().send(request, **dict(kwargs, proxies={}))


def configure_urp_transport(session, url):
    settings = get_urp_routing()
    transport = settings.get('transport')
    if transport not in ('auto', 'v5vpn'):
        return
    base = normalize_urp_url(url)
    if not campus_transport_port(base):
        if transport == 'auto':
            return
        base = None
    elif not any(row['enabled'] and row['url'] == base for row in settings['direct_urls']):
        base = None
    # 两种协议都检查，以拦截跨站表单和保留 POST 正文的 307/308 跳转。
    adapter = _CampusAdapter(base, transport)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
