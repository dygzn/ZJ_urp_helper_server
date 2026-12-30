"""为校园 HTTP 线路选择连接方式，保留教务地址、请求头和会话。"""
from contextlib import contextmanager
from contextvars import ContextVar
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
    _CAMPUS_HOST, _CAMPUS_PORTS, campus_transport_port, get_urp_routing, normalize_urp_url,
)


_RUNTIME = Path('/run/urp-v5vpn')
LAB_HOST = '192.168.16.235'
V5VPN_STATUS_TTL = 150
STRICT_VALIDATION_LEVEL = 'strict_form'
_FORCED_TRANSPORT = ContextVar('urp_forced_transport', default=None)
_ALLOWED_TRANSPORTS = ContextVar('urp_allowed_transports', default=None)


def _normalize_allowed_transports(transports):
    if transports is None:
        return None
    normalized = frozenset(transports)
    if not normalized.issubset({'zerotier', 'v5vpn'}):
        raise ValueError('允许的通道集合仅支持 zerotier 或 v5vpn。')
    return normalized


@contextmanager
def use_forced_transport(transport):
    """在当前执行上下文中强制使用指定物理通道（zerotier 或 v5vpn）。"""
    if transport not in ('zerotier', 'v5vpn', None):
        raise ValueError('仅支持强制指定 zerotier 或 v5vpn 通道。')
    token = _FORCED_TRANSPORT.set(transport)
    try:
        yield
    finally:
        _FORCED_TRANSPORT.reset(token)


def get_forced_transport():
    return _FORCED_TRANSPORT.get()


@contextmanager
def use_allowed_transports(transports):
    """在当前执行上下文中限制 auto 模式允许尝试或回退的物理通道集合。"""
    normalized = _normalize_allowed_transports(transports)
    token = _ALLOWED_TRANSPORTS.set(normalized)
    try:
        yield
    finally:
        _ALLOWED_TRANSPORTS.reset(token)


def get_allowed_transports():
    return _ALLOWED_TRANSPORTS.get()


def _parse_port_details(raw_details, current, *, top_validation_level=''):
    if not isinstance(raw_details, dict):
        return {}
    default_level = str(top_validation_level or '').strip()
    details = {}
    for key, item in raw_details.items():
        if not isinstance(item, dict):
            continue
        try:
            port = int(key)
        except (TypeError, ValueError):
            continue
        if port not in _CAMPUS_PORTS:
            continue
        status = item.get('status')
        if status not in ('ok', 'failed'):
            continue
        checked = item.get('checked_at')
        if type(checked) not in (int, float) or not 0 < checked <= current:
            continue
        if current - float(checked) >= V5VPN_STATUS_TTL:
            continue
        latency = item.get('latency_ms')
        valid_latency = latency if type(latency) is int and latency >= 0 else None
        validation_level = str(item.get('validation_level') or default_level or '').strip()
        details[port] = {
            'status': status,
            'latency_ms': valid_latency,
            'checked_at': int(checked),
            'raw_checked_at': float(checked),
            'reason': str(item.get('reason') or '')[:200],
            'validation_level': validation_level,
        }
    return details


def inspect_v5vpn_runtime(now=None):
    """Inspect local V5VPN daemon status.json without falling back or mutating state."""
    current = time.time() if now is None else now
    base = {
        'state': 'missing',
        'online': False,
        'ports': [],
        'latency_ms': None,
        'checked_at': None,
        'session_started_at': None,
        'reason': '未检测到 V5VPN 状态文件',
        'port_details': {},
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
    raw_session_started = data.get('session_started_at')
    session_started_at = (
        float(raw_session_started)
        if type(raw_session_started) in (int, float) and 0 < raw_session_started <= current
        else None
    )
    port_details = _parse_port_details(
        data.get('port_details'),
        current,
        top_validation_level=data.get('validation_level') or '',
    )
    if data.get('online') is not True or not isinstance(data.get('ports'), list):
        return {
            **base,
            'state': 'offline',
            'checked_at': checked_at,
            'session_started_at': session_started_at,
            'reason': 'V5VPN 服务离线',
            'port_details': port_details,
        }
    ports = sorted({p for p in data['ports'] if type(p) is int and p in _CAMPUS_PORTS})
    if not ports:
        return {
            **base,
            'state': 'offline',
            'checked_at': checked_at,
            'session_started_at': session_started_at,
            'reason': 'V5VPN 未授权可用教务端口',
            'port_details': port_details,
        }
    latency = data.get('latency_ms')
    return {
        'state': 'online',
        'online': True,
        'ports': ports,
        'latency_ms': latency if type(latency) is int and latency >= 0 else None,
        'checked_at': checked_at,
        'session_started_at': session_started_at,
        'reason': '',
        'port_details': port_details,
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


def _lab_v5_socket():
    """实验站只认自己的授权和登录页探活，不沿用教务端口的状态。"""
    try:
        status = json.loads((_RUNTIME / 'lab.json').read_bytes())
        if (not isinstance(status, dict) or status.get('authorized') is not True
                or status.get('online') is not True
                or status.get('validation_level') != STRICT_VALIDATION_LEVEL):
            return None
        checked = status.get('checked_at')
        now = time.time()
        if type(checked) not in (int, float) or not now - V5VPN_STATUS_TTL < checked <= now:
            return None
        path = _RUNTIME / 'lab.sock'
        return path if path.is_socket() else None
    except (OSError, ValueError, RecursionError):
        return None


class _V5Connection(HTTPConnection):
    def _vpn_socket_path(self):
        if self.host == LAB_HOST and self.port == 80:
            return _lab_v5_socket()
        if self.host == _CAMPUS_HOST and self.port in get_v5vpn_status()['ports']:
            return _RUNTIME / f'{self.port}.sock'
        return None

    def _new_conn(self):
        path = self._vpn_socket_path()
        if path is None:
            raise NewConnectionError(self, 'V5VPN 端口不可用或状态已过期。')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(str(path))
            return sock
        except OSError as exc:
            sock.close()
            if isinstance(exc, TimeoutError):
                raise ConnectTimeoutError(self, 'V5VPN 连接超时。') from exc
            raise NewConnectionError(self, '无法连接 V5VPN 本地服务。') from exc


class _AutoConnection(_V5Connection):
    allow_v5vpn_fallback = True

    def _new_conn(self):
        # 只有建连阶段尚未写出请求，响应超时和断开都不能重发登录表单。
        original = self.timeout
        fallback = self.allow_v5vpn_fallback and self._vpn_socket_path() is not None
        if fallback and self.vpn_selected.is_set():
            if getattr(self, 'on_vpn_selected', None) is not None:
                self.on_vpn_selected.set()
            try:
                return super()._new_conn()
            except ConnectTimeoutError:
                # 实验站复用长会话。旧套接字可能尚未清理，连接被拒时还未写出请求。
                if self.host != LAB_HOST:
                    raise
                self.vpn_selected.clear()
                return HTTPConnection._new_conn(self)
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
        # 决定切入 V5VPN 前即标记物理通道，确保 V5VPN 建连或等待上游超时结算记在 v5vpn 上。
        self.vpn_selected.set()
        if getattr(self, 'on_vpn_selected', None) is not None:
            self.on_vpn_selected.set()
        return super()._new_conn()


class _V5Pool(HTTPConnectionPool):
    ConnectionCls = _V5Connection

    def _put_conn(self, conn):
        # 实验站会话可存活半小时，不能让空闲 HTTP 长连接一直占用有限的转发名额。
        # 读完响应只归还池容量，保留池上的通道选择和 Session 的 Cookie。
        if (self.host == LAB_HOST and conn is not None
                and getattr(conn.sock, 'family', None) == socket.AF_UNIX):
            conn.close()
            conn = None
        super()._put_conn(conn)


class _AutoPool(_V5Pool):
    ConnectionCls = _AutoConnection
    _on_vpn_selected = None
    _allow_v5vpn_fallback = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 一次登录可能多次新建连接。切换后让验证码、提交沿用同一路径。
        self.vpn_selected = threading.Event()

    def _new_conn(self):
        conn = super()._new_conn()
        conn.vpn_selected = self.vpn_selected
        conn.on_vpn_selected = self._on_vpn_selected
        conn.allow_v5vpn_fallback = self._allow_v5vpn_fallback
        return conn


def _make_auto_pool_class(vpn_used_event, allow_v5vpn_fallback=True):
    return type(
        '_BoundAutoPool',
        (_AutoPool,),
        {
            '_on_vpn_selected': vpn_used_event,
            '_allow_v5vpn_fallback': bool(allow_v5vpn_fallback),
        },
    )


class _CampusAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, base, transport, vpn_used_event=None, allow_v5vpn_fallback=True):
        self._vpn_used_event = vpn_used_event
        self._allow_v5vpn_fallback = bool(allow_v5vpn_fallback)
        super().__init__(max_retries=0)
        self.base = base
        # urllib3 默认共享该字典，不能影响其他请求或并行会话。
        pool = (
            _make_auto_pool_class(vpn_used_event, allow_v5vpn_fallback=self._allow_v5vpn_fallback)
            if transport == 'auto' else _V5Pool
        )
        self.poolmanager.pool_classes_by_scheme = {'http': pool}

    def send(self, request, **kwargs):
        dest = urlsplit(request.url)
        if not self.base or f'{dest.scheme}://{dest.netloc}/' != self.base:
            raise requests.ConnectionError('教务请求超出已启用的校园线路。', request=request)
        # 使用原始路径，禁止环境代理接收教务流量或绕开本地套接字。
        return super().send(request, **dict(kwargs, proxies={}))


class LabTransportAdapter(requests.adapters.HTTPAdapter):
    """实验站复用校园网建连策略，单独验证目标、授权和可用性。"""

    def __init__(self):
        super().__init__(max_retries=0)
        self._pool_type = None

    def send(self, request, **kwargs):
        dest = urlsplit(request.url)
        if (dest.scheme != 'http' or dest.netloc != LAB_HOST
                or request.headers.get('Host', LAB_HOST) != LAB_HOST):
            raise requests.ConnectionError('实验站请求超出已授权的地址。', request=request)

        # 同一实验会话可能缓存 30 分钟。每次发送前确认模式和授权，切换时仅清连接池。
        mode = get_urp_routing()['transport']
        pool = HTTPConnectionPool
        if mode != 'zerotier' and _lab_v5_socket() is not None:
            pool = _V5Pool if mode == 'v5vpn' else _AutoPool
        if pool is not self._pool_type:
            self.poolmanager.clear()
            self.poolmanager.pool_classes_by_scheme = {'http': pool}
            self._pool_type = pool
        if mode == 'v5vpn' and pool is HTTPConnectionPool:
            raise requests.ConnectionError('实验站 V5VPN 通道暂不可用。', request=request)

        try:
            response = super().send(request, **dict(kwargs, proxies={}))
            if not kwargs.get('stream'):
                # requests 默认会在离开适配器后读取正文，这里一并处理正文截断。
                _ = response.content
            return response
        except requests.RequestException:
            # 丢弃失效的通道选择，下次请求再优先直连。本次请求可能已写出，不能重发。
            self.poolmanager.clear()
            raise


class _BlockedTransportAdapter(requests.adapters.HTTPAdapter):
    """允许的物理通道集合为空（所有通道均已隔离或不可用）时，在建连前直接拦截请求。"""

    def send(self, request, **kwargs):
        raise requests.ConnectionError('当前线路没有可用的非隔离物理通道。', request=request)


def get_session_transport(session, default='zerotier'):
    """返回该 Session 实际使用的物理通道（zerotier 或 v5vpn）。"""
    tracker = getattr(session, '_urp_transport_state', None)
    if not isinstance(tracker, dict):
        return default
    mode = tracker.get('mode')
    if mode == 'v5vpn':
        return 'v5vpn'
    if mode == 'auto':
        event = tracker.get('vpn_used')
        if event is not None and event.is_set():
            return 'v5vpn'
        return 'zerotier'
    if mode == 'blocked':
        return default
    return 'zerotier'


def configure_urp_transport(session, url, *, forced_transport=None, allowed_transports=None):
    forced = forced_transport if forced_transport in ('zerotier', 'v5vpn') else get_forced_transport()
    allowed = (
        _normalize_allowed_transports(allowed_transports)
        if allowed_transports is not None else get_allowed_transports()
    )
    settings = get_urp_routing()
    vpn_used = threading.Event()
    if forced is None and allowed is not None and len(allowed) == 0:
        session._urp_transport_state = {
            'mode': 'blocked',
            'vpn_used': vpn_used,
            'allow_v5vpn_fallback': False,
        }
        blocked = _BlockedTransportAdapter()
        session.mount('http://', blocked)
        session.mount('https://', blocked)
        return

    allow_v5vpn_fallback = True
    if forced in ('zerotier', 'v5vpn'):
        transport = forced
        allow_v5vpn_fallback = (forced == 'v5vpn')
    else:
        transport = settings.get('transport')
        if transport == 'auto' and allowed is not None:
            if 'v5vpn' in allowed and 'zerotier' not in allowed:
                transport = 'v5vpn'
            else:
                allow_v5vpn_fallback = ('v5vpn' in allowed)
    session._urp_transport_state = {
        'mode': transport or 'zerotier',
        'vpn_used': vpn_used,
        'allow_v5vpn_fallback': allow_v5vpn_fallback,
    }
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
    adapter = _CampusAdapter(
        base, transport, vpn_used_event=vpn_used, allow_v5vpn_fallback=allow_v5vpn_fallback,
    )
    session.mount('http://', adapter)
    session.mount('https://', adapter)
