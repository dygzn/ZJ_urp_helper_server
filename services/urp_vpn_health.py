"""Independent per-line (ZeroTier vs V5VPN) port health probing for configured URP services.

Design invariants:
- Probes ONLY trusted configured services from config_service.get_urp_routing()['direct_urls'].
- Stores results strictly keyed by (transport, url) where transport is 'zerotier' or 'v5vpn'.
- Never infers availability from 'auto' mode, historical URL login metrics, or V5VPN aggregate status alone.
- Reuses fresh per-port daemon status.json details (<= 150s) when available, smoothly falling back to local socket probes for legacy status.json.
- Never falls back between transports, never follows redirects, never uses environment proxies.
- Pure read-only GET: get_vpn_port_comparison() never writes to SQLite.
- Uses cross-process SQLite atomic lease lock + 30s cooldown to prevent multi-worker probe storms.
- Uses an isolated credential-free session verifying an active URP login form; never touches production route_verification state.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time
from urllib.parse import urlsplit
import uuid

import requests
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from services import urp_routing_store as routing_store
from services import urp_transport
from services.config_service import (
    _CAMPUS_PORTS, campus_transport_port, get_urp_routing, normalize_urp_url,
)

_logger = logging.getLogger(__name__)
_SHANGHAI_TIME = timezone(timedelta(hours=8), 'Asia/Shanghai')
LINE_HEALTH_TTL = urp_transport.V5VPN_STATUS_TTL
PROBE_TIMEOUT = (2.0, 3.0)
MAX_BODY_BYTES = 512 * 1024

_ZEROTIER_NOTE = '经服务器系统路由检测，未确认具体网卡'
_V5VPN_NOTE = '仅限校园 9001 至 9004 授权交集，优先复用守护进程缓存，旧版回退本地套接字实测'

_RUNTIME_STATUS_LABELS = {
    'ready': '可分流',
    'unverified': '待验证登录',
    'verified': '登录已验证',
    'quarantined': '已隔离',
    'cooldown': '冷却中',
    'probing': '探测中',
    'disabled': '已停用',
    'standby': '待用',
}


class _V5SocketError(NewConnectionError):
    def __init__(self, pool, message, reason):
        super().__init__(pool, message)
        self.probe_reason = reason


class _V5SocketTimeout(ConnectTimeoutError):
    def __init__(self, pool, message, reason):
        super().__init__(pool, message)
        self.probe_reason = reason


def _extract_probe_reason(exc, default):
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        reason = getattr(current, 'probe_reason', None)
        if reason:
            return reason
        for attr in ('reason', '__cause__', '__context__'):
            nxt = getattr(current, attr, None)
            if nxt is not None and id(nxt) not in seen:
                current = nxt
                break
        else:
            if getattr(current, 'args', None) and isinstance(current.args[0], BaseException):
                current = current.args[0]
            else:
                break
    return default


class _DirectProbeAdapter(requests.adapters.HTTPAdapter):
    """Strict direct HTTP(S) adapter using OS routing, never falling back to V5VPN or proxies."""

    def __init__(self, expected_url):
        super().__init__(max_retries=0)
        self.expected_url = normalize_urp_url(expected_url)

    def send(self, request, **kwargs):
        if normalize_urp_url(request.url) != self.expected_url:
            raise requests.ConnectionError('探测目标与已配置线路不一致。', request=request)
        safe_kwargs = dict(kwargs)
        safe_kwargs['proxies'] = {}
        safe_kwargs['verify'] = True
        return super().send(request, **safe_kwargs)


class _V5ProbeConnection(HTTPConnection):
    """Strict Unix-socket-only connection for V5VPN health checks. Never falls back to TCP."""

    expected_port = None

    def _new_conn(self):
        port = self.expected_port
        if port is None or self.port != port or port not in _CAMPUS_PORTS:
            raise _V5SocketError(self, 'V5VPN 端口不在允许范围内。', 'V5VPN 仅支持校园 9001 至 9004 端口')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(str(urp_transport._RUNTIME / f'{port}.sock'))
            return sock
        except FileNotFoundError as exc:
            sock.close()
            raise _V5SocketError(self, 'V5VPN 本地套接字不存在。', 'V5VPN 本地套接字不存在') from exc
        except PermissionError as exc:
            sock.close()
            raise _V5SocketError(self, '无权访问 V5VPN 本地套接字。', '无权访问 V5VPN 本地套接字') from exc
        except ConnectionRefusedError as exc:
            sock.close()
            raise _V5SocketError(self, 'V5VPN 本地套接字拒绝连接。', 'V5VPN 本地套接字拒绝连接') from exc
        except TimeoutError as exc:
            sock.close()
            raise _V5SocketTimeout(self, 'V5VPN 本地套接字连接超时。', 'V5VPN 本地套接字连接超时') from exc
        except OSError as exc:
            sock.close()
            raise _V5SocketError(self, '无法连接 V5VPN 本地套接字。', '无法连接 V5VPN 本地套接字') from exc


def _make_v5_pool_class(port):
    conn_cls = type(f'_V5ProbeConnection_{port}', (_V5ProbeConnection,), {'expected_port': port})
    return type(f'_V5ProbePool_{port}', (HTTPConnectionPool,), {'ConnectionCls': conn_cls})


class _V5ProbeAdapter(requests.adapters.HTTPAdapter):
    """Strict V5VPN local-socket-only adapter for a single authorized campus port."""

    def __init__(self, expected_url, port):
        super().__init__(max_retries=0)
        self.expected_url = normalize_urp_url(expected_url)
        self.port = port
        self.poolmanager.pool_classes_by_scheme = {'http': _make_v5_pool_class(port)}

    def send(self, request, **kwargs):
        dest = urlsplit(request.url)
        if dest.scheme != 'http' or normalize_urp_url(request.url) != self.expected_url:
            raise requests.ConnectionError('V5VPN 探测目标超出允许的校园端口。', request=request)
        safe_kwargs = dict(kwargs)
        safe_kwargs['proxies'] = {}
        return super().send(request, **safe_kwargs)


def _normalized_origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def _is_valid_login_action(action, target_origin):
    if not action or not isinstance(action, str):
        return False
    cleaned = action.strip()
    if not cleaned:
        return False
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return False
    if parsed.scheme or parsed.netloc:
        if parsed.scheme.lower() not in ('http', 'https'):
            return False
        if target_origin is None or _normalized_origin(cleaned) != target_origin:
            return False
    path = (parsed.path or '').strip().lower()
    if not path:
        return False
    return path == 'loginaction.do' or path.endswith('/loginaction.do')


class _URPLoginPageParser(HTMLParser):
    """Verify an active (non-commented, non-template/noscript) loginForm with loginAction.do."""

    def __init__(self, target_origin):
        super().__init__(convert_charrefs=True)
        self.target_origin = target_origin
        self.inert_depth = 0
        self.valid_login_form = False

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        if tag_lower in ('template', 'noscript'):
            self.inert_depth += 1
            return
        if self.inert_depth > 0 or self.valid_login_form or tag_lower != 'form':
            return
        attr_map = {k.lower(): (v or '') for k, v in attrs if k}
        # 与生产 urp/login.py:172 保持一致，要求表单 name 精确等于 loginForm。
        if attr_map.get('name') != 'loginForm':
            return
        if _is_valid_login_action(attr_map.get('action', ''), self.target_origin):
            self.valid_login_form = True

    def handle_endtag(self, tag):
        if tag.lower() in ('template', 'noscript') and self.inert_depth > 0:
            self.inert_depth -= 1


def _read_bounded_body(response):
    chunks = []
    remaining = MAX_BODY_BYTES
    for chunk in response.iter_content(chunk_size=16384):
        if not chunk:
            continue
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            break
        chunks.append(chunk)
        remaining -= len(chunk)
        if remaining <= 0:
            break
    return b''.join(chunks)


def _decode_html(body, encoding):
    for candidate in (encoding, 'utf-8', 'gb18030'):
        if not candidate:
            continue
        try:
            return body.decode(candidate)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode('utf-8', errors='replace')


def _verify_login_page(response, target_url):
    code = response.status_code
    if 300 <= code < 400:
        return False, f'返回重定向（HTTP {code}），未跟随'
    if code != 200:
        return False, f'上游返回 HTTP {code}'
    body = _read_bounded_body(response)
    text = _decode_html(body, getattr(response, 'encoding', None))
    parser = _URPLoginPageParser(_normalized_origin(target_url))
    parser.feed(text)
    parser.close()
    if parser.valid_login_form:
        return True, ''
    return False, '响应内容不是教务登录页'


def _run_http_probe(url, adapter, *, timeout=PROBE_TIMEOUT, transport='zerotier'):
    session = requests.Session()
    session.trust_env = False
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    started = time.monotonic()
    try:
        with session.get(
            url,
            timeout=timeout,
            allow_redirects=False,
            verify=True,
            proxies={},
            stream=True,
            headers={'Connection': 'close'},
        ) as response:
            ok, reason = _verify_login_page(response, url)
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            return {
                'status': 'ok' if ok else 'failed',
                'latency_ms': latency_ms,
                'reason': reason,
            }
    except requests.exceptions.ConnectTimeout as exc:
        default = 'V5VPN 本地套接字连接超时' if transport == 'v5vpn' else '连接超时'
        return {'status': 'failed', 'latency_ms': None, 'reason': _extract_probe_reason(exc, default)}
    except requests.exceptions.ReadTimeout:
        return {'status': 'failed', 'latency_ms': None, 'reason': '读取响应超时'}
    except requests.exceptions.SSLError:
        return {'status': 'failed', 'latency_ms': None, 'reason': 'TLS 证书校验失败'}
    except requests.exceptions.ConnectionError as exc:
        default = '无法连接 V5VPN 本地套接字' if transport == 'v5vpn' else '无法建立直连连接'
        return {'status': 'failed', 'latency_ms': None, 'reason': _extract_probe_reason(exc, default)}
    except requests.RequestException:
        return {'status': 'failed', 'latency_ms': None, 'reason': '检测请求异常'}
    except (UnicodeError, ValueError):
        return {'status': 'failed', 'latency_ms': None, 'reason': '响应头或响应内容编码异常'}
    except Exception:
        return {'status': 'failed', 'latency_ms': None, 'reason': '检测响应解析异常'}
    finally:
        session.close()


def probe_zerotier_url(url, *, timeout=PROBE_TIMEOUT):
    """Probe a single configured URL directly via OS routing without fallback or credentials."""
    normalized = normalize_urp_url(url)
    return _run_http_probe(normalized, _DirectProbeAdapter(normalized), timeout=timeout, transport='zerotier')


def probe_v5vpn_url(url, runtime, *, timeout=PROBE_TIMEOUT):
    """Probe a single configured campus URL strictly through its local V5VPN Unix socket."""
    normalized = normalize_urp_url(url)
    port = campus_transport_port(normalized)
    if port is None:
        return None
    if runtime['state'] != 'online' or port not in runtime['ports']:
        return None
    return _run_http_probe(normalized, _V5ProbeAdapter(normalized, port), timeout=timeout, transport='v5vpn')


def _service_meta(row):
    url = normalize_urp_url(row['url'])
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    campus_port = campus_transport_port(url)
    service = 'URP 教务系统' if campus_port is not None else '教务直连服务'
    label = f'教务 {port} 端口' if campus_port is not None else (f'直连 {port} 端口' if port else '直连线路')
    return {
        'service': service,
        'label': label,
        'host': host,
        'port': port,
        'url': url,
        'enabled': bool(row.get('enabled')),
        'campus_port': campus_port,
    }


def _config_fingerprint(direct_urls):
    canonical = [
        {'url': normalize_urp_url(item.get('url')), 'enabled': bool(item.get('enabled'))}
        for item in (direct_urls or [])
    ]
    raw = json.dumps(canonical, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:24]


def _stale_reason(record, default_message):
    if record and record.get('status') == 'failed' and record.get('reason'):
        return f"上次失败（{record['reason']}），结果已过期"
    return default_message


def _record_checked_at(record, now):
    """Validate stored probe timestamp; reject non-positive or future timestamps on clock rollback."""
    if not record:
        return None, None, False
    raw = record.get('checked_at')
    if type(raw) not in (int, float):
        return None, None, True
    if raw <= 0 or raw > now:
        return None, None, True
    return int(raw), float(raw), False


def _is_invalidated(raw_checked_at, invalidated_at, now):
    if raw_checked_at is None or invalidated_at is None:
        return False
    if invalidated_at <= 0 or invalidated_at > now:
        return False
    return raw_checked_at <= invalidated_at


def _fresh_daemon_port_detail(runtime, campus_port, now):
    if runtime.get('state') != 'online' or campus_port is None:
        return None
    details = runtime.get('port_details') or {}
    detail = details.get(campus_port)
    if not isinstance(detail, dict):
        return None
    raw_checked = detail.get('raw_checked_at', detail.get('checked_at'))
    if type(raw_checked) not in (int, float) or raw_checked <= 0 or raw_checked > now:
        return None
    if now - float(raw_checked) >= LINE_HEALTH_TTL:
        return None
    return detail


def _resolve_zerotier_cell(meta, record, now):
    if not meta['enabled']:
        return {
            'status': 'disabled',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'stale': False,
            'source': 'none',
            'reason': '该线路已在配置中停用',
        }
    if record is None:
        return {
            'status': 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'stale': False,
            'source': 'none',
            'reason': '尚未检测',
        }
    checked_at, raw_checked, invalid_time = _record_checked_at(record, now)
    if invalid_time:
        return {
            'status': 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'stale': False,
            'source': 'none',
            'reason': '检测时间异常，请重新检测',
        }
    if now - raw_checked >= LINE_HEALTH_TTL:
        return {
            'status': 'stale',
            'latency_ms': record['latency_ms'],
            'checked_at': checked_at,
            'expires_at': None,
            'stale': True,
            'source': 'direct_probe',
            'reason': _stale_reason(record, f'检测结果已过期（超过 {LINE_HEALTH_TTL} 秒）'),
        }
    return {
        'status': record['status'],
        'latency_ms': record['latency_ms'],
        'checked_at': checked_at,
        'expires_at': raw_checked + LINE_HEALTH_TTL,
        'stale': False,
        'source': 'direct_probe',
        'reason': record.get('reason') or '',
    }


def _resolve_v5vpn_cell(meta, record, runtime, now, *, invalidated_at=None):
    daemon_state = runtime['state']
    daemon_offline = daemon_state != 'online'
    if meta['campus_port'] is None:
        return {
            'status': 'unsupported',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': None,
            'stale': False,
            'source': 'none',
            'daemon_state': daemon_state,
            'daemon_offline': daemon_offline,
            'reason': 'V5VPN 仅支持校园 9001 至 9004 端口',
        }
    if not meta['enabled']:
        return {
            'status': 'disabled',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': None,
            'stale': False,
            'source': 'none',
            'daemon_state': daemon_state,
            'daemon_offline': daemon_offline,
            'reason': '该线路已在配置中停用',
        }
    rec_checked_at, rec_raw_checked, rec_invalid_time = _record_checked_at(record, now)
    valid_rec = record if (record is not None and not rec_invalid_time) else None

    if daemon_state in ('missing', 'unknown'):
        return {
            'status': 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': None,
            'stale': False,
            'source': 'daemon_status',
            'daemon_state': daemon_state,
            'daemon_offline': True,
            'reason': runtime['reason'],
        }
    if daemon_state == 'stale':
        return {
            'status': 'stale',
            'latency_ms': valid_rec['latency_ms'] if valid_rec else None,
            'checked_at': rec_checked_at if valid_rec else None,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': True,
            'source': 'daemon_status',
            'daemon_state': daemon_state,
            'daemon_offline': True,
            'reason': runtime['reason'],
        }
    if daemon_state == 'offline':
        return {
            'status': 'failed',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': False,
            'source': 'daemon_status',
            'daemon_state': daemon_state,
            'daemon_offline': True,
            'reason': runtime['reason'],
        }

    daemon_detail = _fresh_daemon_port_detail(runtime, meta['campus_port'], now)
    if meta['campus_port'] not in runtime['ports']:
        if daemon_detail is not None and daemon_detail['status'] == 'failed':
            return {
                'status': 'failed',
                'latency_ms': None,
                'checked_at': daemon_detail['checked_at'],
                'expires_at': daemon_detail['raw_checked_at'] + LINE_HEALTH_TTL,
                'runtime_checked_at': runtime['checked_at'],
                'stale': False,
                'source': 'daemon_cache',
                'daemon_state': daemon_state,
                'daemon_offline': False,
                'reason': daemon_detail['reason'] or 'V5VPN 守护进程探测该端口失败',
            }
        return {
            'status': 'failed',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': False,
            'source': 'daemon_status',
            'daemon_state': daemon_state,
            'daemon_offline': False,
            'reason': 'V5VPN 未授权或该端口未就绪',
        }

    # 端口在线且已授权：若存在更晚且有效的本地套接字实测记录则优先使用，否则直接复用新鲜守护进程逐端口缓存。
    rec_usable = (
        valid_rec is not None
        and not _is_invalidated(rec_raw_checked, invalidated_at, now)
        and (now - rec_raw_checked) < LINE_HEALTH_TTL
    )
    if daemon_detail is not None:
        daemon_ts = float(daemon_detail.get('raw_checked_at', daemon_detail['checked_at']))
        if rec_usable and rec_raw_checked > daemon_ts:
            return {
                'status': record['status'],
                'latency_ms': record['latency_ms'],
                'checked_at': rec_checked_at,
                'expires_at': rec_raw_checked + LINE_HEALTH_TTL,
                'runtime_checked_at': runtime['checked_at'],
                'stale': False,
                'source': 'socket_probe',
                'daemon_state': daemon_state,
                'daemon_offline': False,
                'reason': record.get('reason') or '',
            }
        return {
            'status': daemon_detail['status'],
            'latency_ms': daemon_detail['latency_ms'],
            'checked_at': daemon_detail['checked_at'],
            'expires_at': daemon_ts + LINE_HEALTH_TTL,
            'runtime_checked_at': runtime['checked_at'],
            'stale': False,
            'source': 'daemon_cache',
            'daemon_state': daemon_state,
            'daemon_offline': False,
            'reason': daemon_detail.get('reason') or '',
        }

    # 向后兼容旧版 status.json（无 port_details 字段）：平滑回退到本地 socket 探测记录或未知态。
    if record is None:
        return {
            'status': 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': False,
            'source': 'none',
            'daemon_state': daemon_state,
            'daemon_offline': False,
            'reason': '端口已授权，尚未验证本地套接字',
        }
    if rec_invalid_time:
        return {
            'status': 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': False,
            'source': 'none',
            'daemon_state': daemon_state,
            'daemon_offline': False,
            'reason': '检测时间异常，请重新检测',
        }
    if _is_invalidated(rec_raw_checked, invalidated_at, now):
        return {
            'status': 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': False,
            'source': 'none',
            'daemon_state': daemon_state,
            'daemon_offline': False,
            'reason': 'V5VPN 服务曾离线或失效，端口待复测',
        }
    if now - rec_raw_checked >= LINE_HEALTH_TTL:
        return {
            'status': 'stale',
            'latency_ms': record['latency_ms'],
            'checked_at': rec_checked_at,
            'expires_at': None,
            'runtime_checked_at': runtime['checked_at'],
            'stale': True,
            'source': 'socket_probe',
            'daemon_state': daemon_state,
            'daemon_offline': False,
            'reason': _stale_reason(record, f'本地套接字检测结果已过期（超过 {LINE_HEALTH_TTL} 秒）'),
        }
    return {
        'status': record['status'],
        'latency_ms': record['latency_ms'],
        'checked_at': rec_checked_at,
        'expires_at': rec_raw_checked + LINE_HEALTH_TTL,
        'runtime_checked_at': runtime['checked_at'],
        'stale': False,
        'source': 'socket_probe',
        'daemon_state': daemon_state,
        'daemon_offline': False,
        'reason': record.get('reason') or '',
    }


def _summarize_line(rows, key, *, label, note, extra=None):
    counts = {'available': 0, 'total': 0, 'failed': 0, 'unknown': 0, 'stale': 0, 'unsupported': 0, 'disabled': 0}
    for row in rows:
        status = row[key]['status']
        if status == 'disabled':
            counts['disabled'] += 1
            continue
        if status == 'unsupported':
            counts['unsupported'] += 1
            continue
        counts['total'] += 1
        if status == 'ok':
            counts['available'] += 1
        elif status == 'failed':
            counts['failed'] += 1
        elif status == 'stale':
            counts['stale'] += 1
        else:
            counts['unknown'] += 1
    summary = {'label': label, **counts, 'note': note}
    if extra:
        summary.update(extra)
    return summary


def get_vpn_port_comparison(settings=None, *, now=None, db_path=None, require_existing=False):
    """Pure read-only snapshot of ZeroTier vs V5VPN availability without network probes or DB writes."""
    current = time.time() if now is None else float(now)
    settings = get_urp_routing() if settings is None else settings
    direct_urls = settings.get('direct_urls') or []
    runtime = urp_transport.inspect_v5vpn_runtime(now=current)
    urls = [normalize_urp_url(row['url']) for row in direct_urls]
    records = routing_store.load_vpn_line_health(urls, db_path=db_path, require_existing=require_existing) if urls else {}
    invalidations = routing_store.load_vpn_line_invalidations(urls, db_path=db_path, require_existing=require_existing) if urls else {}
    probe_state = routing_store.get_vpn_health_probe_state(now=current, db_path=db_path, require_existing=require_existing)

    rows = []
    latest_checked = None
    for item in direct_urls:
        meta = _service_meta(item)
        v5_record = records.get(('v5vpn', meta['url']))
        v5_invalidated_at = invalidations.get(('v5vpn', meta['url']))

        zt_cell = _resolve_zerotier_cell(meta, records.get(('zerotier', meta['url'])), current)
        v5_cell = _resolve_v5vpn_cell(
            meta, v5_record, runtime, current, invalidated_at=v5_invalidated_at,
        )
        for cell in (zt_cell, v5_cell):
            if cell['checked_at'] is not None:
                latest_checked = cell['checked_at'] if latest_checked is None else max(latest_checked, cell['checked_at'])
        rows.append({
            'service': meta['service'],
            'label': meta['label'],
            'host': meta['host'],
            'port': meta['port'],
            'url': meta['url'],
            'enabled': meta['enabled'],
            'zerotier': zt_cell,
            'v5vpn': v5_cell,
        })

    snapshot_dt = datetime.fromtimestamp(current, _SHANGHAI_TIME)
    checked_iso = (
        datetime.fromtimestamp(latest_checked, _SHANGHAI_TIME).isoformat(timespec='seconds')
        if latest_checked is not None else None
    )
    return {
        'ttl_seconds': LINE_HEALTH_TTL,
        'config_fingerprint': _config_fingerprint(direct_urls),
        'checked_at': checked_iso,
        'snapshot_at': snapshot_dt.isoformat(timespec='milliseconds'),
        'snapshot_ts': current,
        'in_progress': probe_state['in_progress'],
        'cooldown_remaining_s': probe_state['cooldown_remaining_s'],
        'lines': {
            'zerotier': _summarize_line(rows, 'zerotier', label='ZeroTier', note=_ZEROTIER_NOTE),
            'v5vpn': _summarize_line(
                rows,
                'v5vpn',
                label='V5VPN',
                note=_V5VPN_NOTE,
                extra={
                    'runtime_state': runtime['state'],
                    'runtime_checked_at': runtime['checked_at'],
                    'runtime_reason': runtime['reason'],
                    'daemon_latency_ms': runtime.get('latency_ms'),
                },
            ),
        },
        'rows': rows,
    }


def refresh_vpn_port_comparison(
    settings=None,
    *,
    timeout=PROBE_TIMEOUT,
    now=None,
    cooldown_seconds=routing_store.VPN_HEALTH_COOLDOWN_SECONDS,
    target_urls=None,
    record_cooldown=True,
    db_path=None,
    require_existing=False,
):
    """Run credential-free ZeroTier/V5VPN checks under a cross-process SQLite lease lock + 30s cooldown."""
    read_live_config = settings is None
    active_settings = get_urp_routing(fresh=True) if read_live_config else settings
    owner = f'{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex[:12]}'
    lease = routing_store.acquire_vpn_health_probe_lease(
        owner=owner,
        now=now,
        cooldown_seconds=cooldown_seconds,
        force=(cooldown_seconds <= 0),
        db_path=db_path,
        require_existing=require_existing,
    )
    if not lease['acquired']:
        snapshot = get_vpn_port_comparison(active_settings, now=now, db_path=db_path, require_existing=require_existing)
        snapshot['reused_cached'] = True
        snapshot['in_progress'] = lease['in_progress']
        snapshot['cooldown_remaining_s'] = lease['cooldown_remaining_s']
        return snapshot

    completed = False
    try:
        direct_urls = active_settings.get('direct_urls') or []
        allowed_targets = (
            {normalize_urp_url(u) for u in target_urls}
            if target_urls is not None else None
        )
        check_now = time.time() if now is None else float(now)
        runtime = urp_transport.inspect_v5vpn_runtime(now=check_now)

        tasks = []
        v5_unprobed = []
        for item in direct_urls:
            if not item.get('enabled'):
                continue
            url = normalize_urp_url(item['url'])
            if allowed_targets is not None and url not in allowed_targets:
                continue
            tasks.append(('zerotier', url))
            port = campus_transport_port(url)
            if port is not None:
                if runtime['state'] == 'online' and port in runtime['ports']:
                    # 若守护进程 status.json 含新鲜逐端口明细（<=150s），直接复用缓存，不重复向校园网探活。
                    if _fresh_daemon_port_detail(runtime, port, check_now) is None:
                        tasks.append(('v5vpn', url))
                else:
                    v5_unprobed.append(url)

        def run_one(task):
            transport, url = task
            checked_at = time.time() if now is None else float(now)
            try:
                if transport == 'zerotier':
                    result = probe_zerotier_url(url, timeout=timeout)
                else:
                    result = probe_v5vpn_url(url, runtime, timeout=timeout)
            except Exception:
                result = {'status': 'failed', 'latency_ms': None, 'reason': '单端口检测异常'}
            return transport, url, result, checked_at

        for url in v5_unprobed:
            routing_store.mark_vpn_line_invalidated(
                'v5vpn', url, invalidated_at=check_now, now=now, db_path=db_path, require_existing=require_existing,
            )
            routing_store.clear_vpn_line_health(
                'v5vpn', url, before_or_at=check_now, now=now, db_path=db_path, require_existing=require_existing,
            )

        if tasks:
            workers = min(8, len(tasks))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(run_one, task) for task in tasks]
                for future in as_completed(futures):
                    transport, url, result, checked_at = future.result()
                    if result is None:
                        continue
                    routing_store.record_vpn_line_health(
                        transport,
                        url,
                        status=result['status'],
                        checked_at=checked_at,
                        latency_ms=result['latency_ms'],
                        reason=result['reason'],
                        now=now,
                        db_path=db_path,
                        require_existing=require_existing,
                    )
        completed = bool(record_cooldown)
    finally:
        finished_now = time.time() if now is None else float(now)
        try:
            routing_store.release_vpn_health_probe_lease(
                owner, completed=completed, now=finished_now, db_path=db_path, require_existing=require_existing,
            )
        except (FileNotFoundError, OSError, sqlite3.Error):
            pass

    final_settings = get_urp_routing(fresh=True) if read_live_config else active_settings
    finished_now = time.time() if now is None else float(now)
    snapshot = get_vpn_port_comparison(final_settings, now=finished_now, db_path=db_path, require_existing=require_existing)
    snapshot['reused_cached'] = False
    snapshot['in_progress'] = False
    snapshot['cooldown_remaining_s'] = cooldown_seconds if completed else snapshot.get('cooldown_remaining_s', 0)
    return snapshot


def build_unified_lines(settings, routes, vpn_comparison, channel_states=None, v5vpn_runtime=None):
    """按逻辑直连线路聚合连通性、生产分流态、隔离态与用量指标（每条线路仅出现 1 次）。"""
    direct_urls = (settings or {}).get('direct_urls') or []
    transport_mode = (settings or {}).get('transport', 'zerotier')
    route_by_url = {normalize_urp_url(r['url']): r for r in (routes or [])}
    comp_by_url = {
        normalize_urp_url(r['url']): r
        for r in ((vpn_comparison or {}).get('rows') or [])
    }
    state_by_url = {
        normalize_urp_url(u): st
        for u, st in (channel_states or {}).items()
    }
    daemon_state = (v5vpn_runtime or {}).get('state', 'unknown')
    daemon_offline = daemon_state != 'online'

    unified = []
    for item in direct_urls:
        meta = _service_meta(item)
        url = meta['url']
        enabled = meta['enabled']
        route = route_by_url.get(url) or {}
        comp_row = comp_by_url.get(url) or {}
        ch_state = state_by_url.get(url) or {}

        zt_cell = comp_row.get('zerotier') or {
            'status': 'disabled' if not enabled else 'unknown',
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'stale': False,
            'source': 'none',
            'reason': '该线路已在配置中停用' if not enabled else '尚未检测',
        }
        v5_cell = comp_row.get('v5vpn') or {
            'status': 'disabled' if not enabled else ('unsupported' if meta['campus_port'] is None else 'unknown'),
            'latency_ms': None,
            'checked_at': None,
            'expires_at': None,
            'runtime_checked_at': (v5vpn_runtime or {}).get('checked_at'),
            'stale': False,
            'source': 'none',
            'daemon_state': daemon_state,
            'daemon_offline': daemon_offline,
            'reason': '该线路已在配置中停用' if not enabled else '',
        }

        status = ch_state.get('status') or route.get('status') or ('disabled' if not enabled else 'unverified')
        quarantined = bool(ch_state.get('quarantined', status == 'quarantined'))
        effective_transport = ch_state.get('effective_transport') or (
            transport_mode if transport_mode in ('zerotier', 'v5vpn') else 'zerotier'
        )
        degraded_transports = list(ch_state.get('degraded_transports') or [])
        recovery_transport = ch_state.get('recovery_transport')
        can_recover = bool(ch_state.get('can_recover', enabled and status == 'quarantined'))
        recovery = ch_state.get('recovery') if 'recovery' in ch_state else route.get('recovery')

        # 明确语义：网络连通正常，但生产登录仍处于隔离状态。
        reachable_but_quarantined = False
        if enabled and quarantined:
            if transport_mode == 'zerotier':
                reachable_but_quarantined = zt_cell.get('status') == 'ok'
            elif transport_mode == 'v5vpn':
                reachable_but_quarantined = v5_cell.get('status') == 'ok'
            else:
                reachable_but_quarantined = zt_cell.get('status') == 'ok' or v5_cell.get('status') == 'ok'

        if reachable_but_quarantined:
            status_label = '可达但已隔离'
        else:
            status_label = _RUNTIME_STATUS_LABELS.get(status, '未知')

        quarantine_reason = ch_state.get('quarantine_reason') or ''
        if reachable_but_quarantined and not quarantine_reason:
            quarantine_reason = '连通探测正常，但生产登录处于隔离态，需验证并恢复'

        attempts_today = int(route.get('attempts_today') or 0)
        runtime_info = {
            'transport_mode': transport_mode,
            'effective_transport': effective_transport,
            'status': status,
            'status_label': status_label,
            'quarantined': quarantined,
            'reachable_but_quarantined': reachable_but_quarantined,
            'can_recover': can_recover,
            'recovery': recovery,
            'recovery_transport': recovery_transport,
            'degraded_transports': degraded_transports,
            'quarantine_reason': quarantine_reason,
            'channels': ch_state.get('channels') or {},
            'in_flight': int(route.get('in_flight') or 0),
            'today_attempts': attempts_today,
            'attempts_today': attempts_today,
            'attempts_15m': int(route.get('attempts_15m') or 0),
            'success_15m': int(route.get('success_15m') or 0),
            'timeouts_15m': int(route.get('timeouts_15m') or 0),
            'failures_15m': int(route.get('failures_15m') or 0),
            'rejections_15m': int(route.get('rejections_15m') or 0),
            'p95_ms': route.get('p95_ms'),
        }

        unified.append({
            'url': url,
            'service': meta['service'],
            'label': meta['label'],
            'host': meta['host'],
            'port': meta['port'],
            'enabled': enabled,
            'zerotier': zt_cell,
            'v5vpn': v5_cell,
            'runtime': runtime_info,
        })
    return unified


def find_urls_needing_probe(settings, vpn_comparison, *, previous_settings=None):
    """找出配置保存后新增、重新启用或连通结果已过期的启用线路 URL。"""
    prev_enabled = {
        normalize_urp_url(row['url'])
        for row in ((previous_settings or {}).get('direct_urls') or [])
        if row.get('enabled')
    }
    comp_by_url = {
        normalize_urp_url(row['url']): row
        for row in ((vpn_comparison or {}).get('rows') or [])
    }
    needed = []
    for row in (settings or {}).get('direct_urls') or []:
        if not row.get('enabled'):
            continue
        url = normalize_urp_url(row['url'])
        if url not in prev_enabled:
            needed.append(url)
            continue
        comp = comp_by_url.get(url)
        if not comp:
            needed.append(url)
            continue
        zt_status = (comp.get('zerotier') or {}).get('status')
        v5_status = (comp.get('v5vpn') or {}).get('status')
        if zt_status in ('unknown', 'stale') or v5_status in ('unknown', 'stale'):
            needed.append(url)
    return needed


def schedule_background_vpn_probe(urls, settings, *, db_path=None):
    """配置变更后异步触发轻量无凭据补测，遵守跨进程租约锁，绝不阻塞接口返回。"""
    clean_urls = [normalize_urp_url(u) for u in (urls or []) if u]
    if not clean_urls:
        return False
    captured_db = str(db_path or routing_store._resolve_db_path())
    captured_settings = {
        'transport': (settings or {}).get('transport', 'zerotier'),
        'direct_urls': [
            {'url': normalize_urp_url(row['url']), 'enabled': bool(row.get('enabled'))}
            for row in ((settings or {}).get('direct_urls') or [])
        ],
    }

    def _worker():
        try:
            # 若数据库文件不存在（如测试临时目录已清理），安全退出不重建目录。
            if not Path(captured_db).exists():
                return
            refresh_vpn_port_comparison(
                settings=captured_settings,
                target_urls=clean_urls,
                cooldown_seconds=0,
                record_cooldown=False,
                db_path=captured_db,
                require_existing=True,
            )
        except Exception:
            _logger.debug('配置保存后的异步连通性补测未完成。')

    thread = threading.Thread(target=_worker, name='urp-vpn-health-async', daemon=True)
    try:
        thread.start()
        return True
    except RuntimeError:
        return False


def main():
    parser = argparse.ArgumentParser(description='按线路独立检测已配置教务服务的 ZeroTier 与 V5VPN 端口可用性。')
    parser.add_argument('--snapshot-only', action='store_true', help='只读取已记录快照，不发起网络探测')
    args = parser.parse_args()
    data = get_vpn_port_comparison() if args.snapshot_only else refresh_vpn_port_comparison()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
