"""同机进程共享的教务登录分配、健康状态和指标。"""
import hashlib
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


_DEFAULT_PATH = Path(__file__).resolve().parents[1] / 'data' / 'urp_routing.db'
_SHANGHAI_TIME = timezone(timedelta(hours=8), 'Asia/Shanghai')
_LEASE_TTL = 120
_BALANCE_WINDOW = 60
_METRIC_WINDOW = 15 * 60
_ATTEMPT_RETENTION = 2 * 86400
_FAILURE_LIMIT = 3
_COOLDOWN = 30
_SOURCES = {'web', 'miniprogram', 'automatic'}
_UPSTREAM_FAILURES = {'timeout', 'unavailable'}
_OUTCOMES = _UPSTREAM_FAILURES | {'success', 'rejected', 'internal'}

_SCHEMA = '''
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    source TEXT NOT NULL,
    started_at REAL NOT NULL,
    released INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,
    latency_ms INTEGER
);
CREATE INDEX IF NOT EXISTS login_attempts_by_time ON login_attempts (started_at);
CREATE INDEX IF NOT EXISTS login_attempts_by_route ON login_attempts (url, started_at);
CREATE INDEX IF NOT EXISTS login_attempts_active ON login_attempts (url, started_at) WHERE released = 0;
CREATE TABLE IF NOT EXISTS route_health (
    url TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL,
    cooldown_until REAL,
    probe_id INTEGER
);
CREATE TABLE IF NOT EXISTS login_affinity (
    digest BLOB PRIMARY KEY,
    url TEXT NOT NULL,
    started_at REAL NOT NULL
);
PRAGMA user_version = 1;
COMMIT;
'''


@dataclass(frozen=True, slots=True)
class LoginLease:
    url: str
    id: int
    started_at: float


@contextmanager
def _transaction(*, write=False):
    path = Path(os.environ.get('URP_ROUTING_DB_PATH') or _DEFAULT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=0.15, isolation_level=None)) as connection, connection:
        connection.row_factory = sqlite3.Row
        if connection.execute('PRAGMA user_version').fetchone()[0] == 0:
            connection.executescript(_SCHEMA)
        connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield connection


def _health(connection, url, now):
    return connection.execute('''
        SELECT health.*, attempt.released = 0 AND attempt.started_at > ? AS probe_active
        FROM route_health AS health
        LEFT JOIN login_attempts AS attempt ON attempt.id = health.probe_id
        WHERE health.url = ?
    ''', (now - _LEASE_TTL, url)).fetchone()


def _status(health, now):
    if health is not None and health['cooldown_until'] is not None:
        if health['cooldown_until'] > now:
            return 'cooldown'
        if health['probe_active']:
            return 'probing'
    return 'ready'


def all_routes_in_cooldown(urls, *, now=None):
    """只有每条指定线路都仍在故障冷却期，才视为已确认不可用。"""
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return False
    placeholders = ','.join('?' for _ in urls)
    with _transaction() as connection:
        now = time.time() if now is None else now
        failures = connection.execute(
            f'SELECT COUNT(*) FROM route_health WHERE url IN ({placeholders}) AND cooldown_until > ?',
            (*urls, now),
        ).fetchone()[0]
    return failures == len(urls)


def _in_flight(connection, url, now):
    return connection.execute('''
        SELECT COUNT(*) FROM login_attempts
        WHERE url = ? AND released = 0 AND started_at > ? AND started_at <= ?
    ''', (url, now - _LEASE_TTL, now)).fetchone()[0]


def _load(connection, url, now):
    recent = connection.execute('''
        SELECT COUNT(*) FROM login_attempts WHERE url = ? AND started_at BETWEEN ? AND ?
    ''', (url, now - _BALANCE_WINDOW, now)).fetchone()[0]
    last = connection.execute('''
        SELECT id FROM login_attempts WHERE url = ? AND started_at <= ?
        ORDER BY started_at DESC, id DESC LIMIT 1
    ''', (url, now)).fetchone()
    return _in_flight(connection, url, now), recent, last['id'] if last else 0


def reserve_login(urls, *, source, now=None):
    """原子选择并占用一个已启用路径，全部冷却或探测时返回 None。"""
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return None

    with _transaction(write=True) as connection:
        now = time.time() if now is None else now
        connection.execute('DELETE FROM login_attempts WHERE started_at < ?', (now - _ATTEMPT_RETENTION,))
        candidates = {}
        for url in urls:
            health = _health(connection, url, now)
            if _status(health, now) == 'ready':
                candidates[url] = health
        if not candidates:
            return None

        url = min(candidates, key=lambda url: _load(connection, url, now))
        attempt = connection.execute('''
            INSERT INTO login_attempts (url, source, started_at) VALUES (?, ?, ?)
        ''', (url, source if source in _SOURCES else 'unknown', now))
        health = candidates[url]
        if health is not None and health['cooldown_until'] is not None:
            connection.execute('UPDATE route_health SET probe_id = ? WHERE url = ?', (attempt.lastrowid, url))
        return LoginLease(url, attempt.lastrowid, now)


def _update_health(connection, lease, outcome, now):
    if outcome == 'internal':
        return
    health = _health(connection, lease.url, now)
    if health is not None:
        probe_id = health['probe_id']
        # 打开冷却后只允许当前探测改变健康状态，旧请求仍可结算自己的指标。
        if health['cooldown_until'] is not None and probe_id != lease.id:
            return
        if probe_id is not None and lease.id < probe_id:
            return

    failures = 0
    cooldown_until = None
    if outcome in _UPSTREAM_FAILURES:
        previous = health['consecutive_failures'] if health is not None else 0
        failures = min(previous + 1, _FAILURE_LIMIT)
        if failures == _FAILURE_LIMIT:
            cooldown_until = now + _COOLDOWN
    elif health is None:
        return

    connection.execute('''
        INSERT INTO route_health (url, consecutive_failures, cooldown_until) VALUES (?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET consecutive_failures = excluded.consecutive_failures,
                                      cooldown_until = excluded.cooldown_until
    ''', (lease.url, failures, cooldown_until))


def settle_login(lease, outcome, *, release=True, now=None):
    """只接受首个有效结算，允许超时后继续占用路径直到工作线程退出。"""
    if outcome not in _OUTCOMES:
        raise ValueError('无法识别教务登录结果')

    with _transaction(write=True) as connection:
        now = time.time() if now is None else now
        attempt = connection.execute('''
            UPDATE login_attempts SET outcome = ?, latency_ms = ?
            WHERE id = ? AND outcome IS NULL AND started_at > ?
        ''', (outcome, max(0, round((now - lease.started_at) * 1000)), lease.id, now - _LEASE_TTL))
        if attempt.rowcount:
            _update_health(connection, lease, outcome, now)
        if release:
            _release(connection, lease)
        return bool(attempt.rowcount)


def _release(connection, lease):
    connection.execute('UPDATE login_attempts SET released = 1 WHERE id = ? AND released = 0', (lease.id,))


def release_login(lease):
    with _transaction(write=True) as connection:
        _release(connection, lease)


def get_affinity(identity):
    if not identity:
        return None
    digest = hashlib.sha256(identity.encode('utf-8')).digest()
    with _transaction() as connection:
        affinity = connection.execute('SELECT url FROM login_affinity WHERE digest = ?', (digest,)).fetchone()
    return affinity['url'] if affinity else None


def remember_affinity(identity, url, started_at):
    if not identity:
        return
    digest = hashlib.sha256(identity.encode('utf-8')).digest()
    with _transaction(write=True) as connection:
        connection.execute('''
            INSERT INTO login_affinity (digest, url, started_at) VALUES (?, ?, ?)
            ON CONFLICT(digest) DO UPDATE SET url = excluded.url, started_at = excluded.started_at
            WHERE excluded.started_at > login_affinity.started_at
        ''', (digest, url, started_at))


def _route_metrics(connection, url, now, today):
    recent = now - _METRIC_WINDOW
    counts = connection.execute('''
        SELECT COUNT(CASE WHEN started_at >= :recent THEN 1 END) AS attempts_15m,
               COUNT(CASE WHEN started_at >= :today THEN 1 END) AS attempts_today,
               COUNT(CASE WHEN started_at >= :recent AND outcome = 'success' THEN 1 END) AS success_15m,
               COUNT(CASE WHEN started_at >= :recent AND outcome = 'timeout' THEN 1 END) AS timeouts_15m,
               COUNT(CASE WHEN started_at >= :recent AND outcome = 'unavailable' THEN 1 END) AS failures_15m,
               COUNT(CASE WHEN started_at >= :recent AND outcome = 'rejected' THEN 1 END) AS rejections_15m
        FROM login_attempts WHERE url = :url AND started_at BETWEEN :earliest AND :now
    ''', {'recent': recent, 'today': today, 'url': url, 'earliest': min(today, recent), 'now': now}).fetchone()
    latencies = connection.execute('''
        SELECT latency_ms FROM login_attempts
        WHERE url = ? AND started_at BETWEEN ? AND ? AND latency_ms IS NOT NULL
        ORDER BY latency_ms
    ''', (url, recent, now)).fetchall()
    return {
        'in_flight': _in_flight(connection, url, now),
        **dict(counts),
        'p95_ms': latencies[math.ceil(len(latencies) * .95) - 1]['latency_ms'] if latencies else None,
    }


def get_login_metrics(settings, *, now=None):
    """读取当前配置下各条路径的一致快照，今日统计按上海时间零点滚动。"""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, _SHANGHAI_TIME).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    routes = [(item['url'], 'direct', item['enabled']) for item in settings['direct_urls']]
    if settings['vpn_url']:
        routes.append((settings['vpn_url'], 'vpn', True))

    rows = []
    with _transaction() as connection:
        for url, kind, enabled in routes:
            if not enabled:
                status = 'disabled'
            elif settings['mode'] != kind:
                status = 'standby'
            else:
                status = _status(_health(connection, url, now), now)
            rows.append({'url': url, 'kind': kind, 'status': status, **_route_metrics(connection, url, now, today)})
    return rows
