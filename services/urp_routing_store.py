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
_PROBE_INTERVAL = 60
_ROUTE_RECHECK_INTERVAL = 300
_ROUTE_VERIFICATION_TTL = 900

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
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            connection.executescript(_SCHEMA)
        if version < 4:
            connection.executescript('''
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS route_verification (
                    url TEXT PRIMARY KEY, state TEXT NOT NULL, checked_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS route_probe_lock (
                    id INTEGER PRIMARY KEY CHECK (id = 1), url TEXT NOT NULL, started_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS route_probe_history (
                    url TEXT PRIMARY KEY, attempted_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS route_probe_pause (
                    id INTEGER PRIMARY KEY CHECK (id = 1), until_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manual_probe_pause (
                    id INTEGER PRIMARY KEY CHECK (id = 1), until_at REAL NOT NULL
                );
                PRAGMA user_version = 4;
                COMMIT;
            ''')
        if version < 5:
            connection.executescript('''
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS vpn_line_health (
                    transport TEXT NOT NULL,
                    url TEXT NOT NULL,
                    status TEXT NOT NULL,
                    checked_at REAL NOT NULL,
                    latency_ms INTEGER,
                    reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (transport, url)
                );
                PRAGMA user_version = 5;
                COMMIT;
            ''')
        if version < 6:
            connection.executescript('''
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS vpn_line_invalidations (
                    transport TEXT NOT NULL,
                    url TEXT NOT NULL,
                    invalidated_at REAL NOT NULL,
                    PRIMARY KEY (transport, url)
                );
                PRAGMA user_version = 6;
                COMMIT;
            ''')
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


def verification_enabled(*, urls=()):
    """Configured direct routes use health-based routing by default."""
    from services.config_service import get_urp_routing
    settings = get_urp_routing()
    direct = {line['url'] for line in settings['direct_urls']}
    return bool(urls) and set(urls) <= direct


def probe_credentials_configured():
    return bool(os.environ.get('URP_PROBE_USERNAME') and os.environ.get('URP_PROBE_PASSWORD'))


def can_probe_url(url):
    return probe_credentials_configured() and (
        url.startswith('https://') or os.environ.get('URP_PROBE_ALLOW_HTTP') == '1'
    )


def _verified_status(connection, url, *, now=None):
    row = connection.execute(
        'SELECT state, checked_at FROM route_verification WHERE url = ?', (url,),
    ).fetchone()
    if row is None:
        return 'unverified'
    # 兼容此前同时验证登录和学期数据的记录。
    if row['state'] in ('verified', 'data_verified'):
        if now is not None and can_probe_url(url) and now - row['checked_at'] >= _ROUTE_VERIFICATION_TTL:
            return 'unverified'
        return 'verified'
    return row['state']


def _verification_record(connection, url, state, now):
    return bool(connection.execute("""
        INSERT INTO route_verification (url, state, checked_at) VALUES (?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET state = excluded.state, checked_at = excluded.checked_at
        WHERE route_verification.checked_at <= excluded.checked_at
    """, (url, state, now)).rowcount)


def _quarantine(connection, url, started_at, detected_at):
    if _verification_record(connection, url, 'quarantined', started_at):
        # 保留全局探测间隔，但作废隔离前已开始的本线路探测。
        connection.execute("UPDATE route_probe_lock SET url = '!' || url WHERE url = ? AND started_at <= ?",
                           (url, detected_at))


def mark_route_unavailable(url, started_at):
    """用实时教务查询观察到的故障隔离直连线路。"""
    if verification_enabled(urls=(url,)):
        with _transaction(write=True) as connection:
            _quarantine(connection, url, started_at, time.time())


class RecoveryBlocked(Exception):
    """管理端复测已失效或已有探测正在执行。"""


def _claim_probe(urls, now, *, scheduled, recovery=False):
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return None
    with _transaction(write=True) as connection:
        # 与领取探测锁在同一事务内检查，避免旧页面重新测试已恢复的线路。
        if recovery and _verified_status(connection, urls[0]) != 'quarantined':
            raise RecoveryBlocked('线路已不在隔离状态，请刷新线路用量。')
        row = connection.execute('SELECT url, started_at FROM route_probe_lock WHERE id = 1').fetchone()
        if recovery:
            # 手动恢复只与在途探测互斥。进程意外退出时，沿用原锁的超时回收。
            if row and row['url'] and now - row['started_at'] < _PROBE_INTERVAL:
                raise RecoveryBlocked('正在验证教务线路，请等本次验证结束后再试。')
        else:
            pause = connection.execute('SELECT until_at FROM route_probe_pause WHERE id = 1').fetchone()
            if pause and now < pause['until_at']:
                return None
            if row and now - row['started_at'] < _PROBE_INTERVAL:
                return None
        url = urls[0]
        if scheduled:
            history = dict(connection.execute('SELECT url, attempted_at FROM route_probe_history'))
            url = min(urls, key=lambda candidate: history.get(candidate, float('-inf')))
            if url in history and now - history[url] < _ROUTE_RECHECK_INTERVAL:
                return None
        connection.execute("""
            INSERT INTO route_probe_lock (id, url, started_at) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET url = excluded.url, started_at = excluded.started_at
        """, (url, now))
        connection.execute("""
            INSERT INTO route_probe_history (url, attempted_at) VALUES (?, ?)
            ON CONFLICT(url) DO UPDATE SET attempted_at = excluded.attempted_at
        """, (url, now))
        return url, now


def claim_route_probe(url, *, now=None, recovery=False):
    return _claim_probe((url,), time.time() if now is None else now, scheduled=False,
                        recovery=recovery)


def claim_due_probe(urls, *, now=None):
    return _claim_probe(urls, time.time() if now is None else now, scheduled=True)


def finish_route_probe(probe, *, success, account_rejected=False):
    url, started_at = probe
    with _transaction(write=True) as connection:
        row = connection.execute('SELECT url, started_at FROM route_probe_lock WHERE id = 1').fetchone()
        if not row or row['started_at'] != started_at or row['url'] not in (url, '!' + url):
            return False
        # 清除占用，保留开始时间供自动探测和命令行限频。带 ! 的探测已被新故障作废。
        connection.execute("UPDATE route_probe_lock SET url = '' WHERE id = 1")
        if row['url'] != url:
            return False
        if account_rejected:
            connection.execute("""
                INSERT INTO route_probe_pause (id, until_at) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET until_at = excluded.until_at
            """, (started_at + 900,))
        if success is None:
            return True
        state = 'verified' if success else 'quarantined'
        return _verification_record(connection, url, state, started_at)


def all_routes_in_cooldown(urls, *, now=None, require_verified=None):
    """只有每条指定线路都仍在故障冷却期，才视为已确认不可用。"""
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return False
    require_verified = verification_enabled(urls=urls) if require_verified is None else require_verified
    placeholders = ','.join('?' for _ in urls)
    with _transaction() as connection:
        if require_verified:
            return all(_verified_status(connection, url) == 'quarantined' for url in urls)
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


def reserve_login(urls, *, source, now=None, require_verified=None):
    """原子选择并占用一个已启用路径，全部冷却或探测时返回 None。"""
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return None

    allow_bootstrap = require_verified is None
    require_verified = verification_enabled(urls=urls) if require_verified is None else require_verified
    with _transaction(write=True) as connection:
        now = time.time() if now is None else now
        connection.execute('DELETE FROM login_attempts WHERE started_at < ?', (now - _ATTEMPT_RETENTION,))
        candidates = {}
        unknown = {}
        for url in urls:
            health = _health(connection, url, now)
            if not require_verified:
                if _status(health, now) == 'ready':
                    candidates[url] = health
                continue
            state = _verified_status(connection, url, now=now)
            if state == 'verified':
                candidates[url] = health
            elif state == 'unverified' and not can_probe_url(url) and allow_bootstrap:
                unknown[url] = health
        if not candidates and unknown:
            candidates = unknown
        if not candidates:
            return None

        url = min(candidates, key=lambda url: _load(connection, url, now))
        attempt = connection.execute('''
            INSERT INTO login_attempts (url, source, started_at) VALUES (?, ?, ?)
        ''', (url, source if source in _SOURCES else 'unknown', now))
        health = candidates[url]
        if not require_verified and health is not None and health['cooldown_until'] is not None:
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


def settle_login(lease, outcome, *, release=True, now=None, require_verified=None):
    """只接受首个有效结算，允许超时后继续占用路径直到工作线程退出。"""
    if outcome not in _OUTCOMES:
        raise ValueError('无法识别教务登录结果')

    require_verified = verification_enabled(urls=(lease.url,)) if require_verified is None else require_verified
    with _transaction(write=True) as connection:
        now = time.time() if now is None else now
        attempt = connection.execute('''
            UPDATE login_attempts SET outcome = ?, latency_ms = ?
            WHERE id = ? AND outcome IS NULL AND started_at > ?
        ''', (outcome, max(0, round((now - lease.started_at) * 1000)), lease.id, now - _LEASE_TTL))
        if attempt.rowcount:
            if require_verified and outcome in _UPSTREAM_FAILURES:
                _quarantine(connection, lease.url, lease.started_at, now)
            elif (require_verified and outcome == 'success'
                  and _verified_status(connection, lease.url) != 'quarantined'):
                _verification_record(connection, lease.url, 'verified', lease.started_at)
            elif not require_verified:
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


def get_login_metrics(settings, *, now=None, require_verified=None):
    """读取当前配置下各条路径的一致快照，今日统计按上海时间零点滚动。"""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, _SHANGHAI_TIME).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    routes = [(item['url'], 'direct', item['enabled']) for item in settings['direct_urls']]

    require_verified = True if require_verified is None else require_verified
    rows = []
    with _transaction() as connection:
        for url, kind, enabled in routes:
            if not enabled:
                status = 'disabled'
            elif require_verified:
                status = _verified_status(connection, url, now=now)
            else:
                status = _status(_health(connection, url, now), now)
            rows.append({'url': url, 'kind': kind, 'status': status, **_route_metrics(connection, url, now, today)})
    return rows


_LINE_HEALTH_TRANSPORTS = frozenset({'zerotier', 'v5vpn'})
_LINE_HEALTH_STATES = frozenset({'ok', 'failed'})


def record_vpn_line_health(transport, url, *, status, checked_at, latency_ms=None, reason='', now=None):
    """按 (transport, url) 独立记录线路探测结果。

    必须在取得 SQLite 写锁（BEGIN IMMEDIATE）后再读取当前可信时钟，
    仅允许覆盖更旧记录或相对持锁当前时钟明显异常的未来/非正记录。
    """
    if transport not in _LINE_HEALTH_TRANSPORTS:
        raise ValueError('仅支持分别记录 zerotier 或 v5vpn 线路状态')
    if status not in _LINE_HEALTH_STATES:
        raise ValueError('无效的线路检测状态')
    latency = None if latency_ms is None else max(0, int(latency_ms))
    clean_reason = str(reason or '')[:200]
    checked = float(checked_at)
    with _transaction(write=True) as connection:
        locked_now = time.time() if now is None else float(now)
        trusted_now = max(checked, locked_now)
        cursor = connection.execute('''
            INSERT INTO vpn_line_health (transport, url, status, checked_at, latency_ms, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(transport, url) DO UPDATE SET
                status = excluded.status,
                checked_at = excluded.checked_at,
                latency_ms = excluded.latency_ms,
                reason = excluded.reason
            WHERE vpn_line_health.checked_at <= excluded.checked_at
               OR vpn_line_health.checked_at > ?
               OR vpn_line_health.checked_at <= 0
        ''', (transport, url, status, checked, latency, clean_reason, trusted_now))
        return bool(cursor.rowcount)


def clear_vpn_line_health(transport, url, *, before_or_at=None, now=None):
    """清除指定 (transport, url) 的旧探测结果，持写锁后取时避免跨进程误删更新记录。"""
    if transport not in _LINE_HEALTH_TRANSPORTS:
        raise ValueError('仅支持清除 zerotier 或 v5vpn 线路状态')
    with _transaction(write=True) as connection:
        if before_or_at is None:
            connection.execute(
                'DELETE FROM vpn_line_health WHERE transport = ? AND url = ?',
                (transport, url),
            )
        else:
            cutoff = float(before_or_at)
            locked_now = time.time() if now is None else float(now)
            trusted_now = max(cutoff, locked_now)
            connection.execute(
                'DELETE FROM vpn_line_health WHERE transport = ? AND url = ? '
                'AND (checked_at <= ? OR checked_at > ? OR checked_at <= 0)',
                (transport, url, cutoff, trusted_now),
            )


def mark_vpn_line_invalidated(transport, url, *, invalidated_at, now=None):
    """记录线路失效时间点，使离线/失效前的旧成功（含尚未落库的在途探测）在恢复后不再被复用。"""
    if transport not in _LINE_HEALTH_TRANSPORTS:
        raise ValueError('仅支持标记 zerotier 或 v5vpn 线路失效')
    at_ts = float(invalidated_at)
    with _transaction(write=True) as connection:
        locked_now = time.time() if now is None else float(now)
        trusted_now = max(at_ts, locked_now)
        connection.execute('''
            INSERT INTO vpn_line_invalidations (transport, url, invalidated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(transport, url) DO UPDATE SET
                invalidated_at = excluded.invalidated_at
            WHERE vpn_line_invalidations.invalidated_at < excluded.invalidated_at
               OR vpn_line_invalidations.invalidated_at > ?
               OR vpn_line_invalidations.invalidated_at <= 0
        ''', (transport, url, at_ts, trusted_now))


def load_vpn_line_invalidations(urls=()):
    """按 (transport, url) 读取线路失效时间点。"""
    urls = tuple(dict.fromkeys(urls))
    with _transaction() as connection:
        if urls:
            placeholders = ','.join('?' for _ in urls)
            rows = connection.execute(
                f'SELECT transport, url, invalidated_at FROM vpn_line_invalidations '
                f'WHERE url IN ({placeholders})',
                urls,
            ).fetchall()
        else:
            rows = connection.execute(
                'SELECT transport, url, invalidated_at FROM vpn_line_invalidations'
            ).fetchall()
    return {
        (row['transport'], row['url']): float(row['invalidated_at'])
        for row in rows
        if row['transport'] in _LINE_HEALTH_TRANSPORTS
    }


def load_vpn_line_health(urls=()):
    """按 (transport, url) 读取已记录的双线路探测结果。"""
    urls = tuple(dict.fromkeys(urls))
    with _transaction() as connection:
        if urls:
            placeholders = ','.join('?' for _ in urls)
            rows = connection.execute(
                f'SELECT transport, url, status, checked_at, latency_ms, reason '
                f'FROM vpn_line_health WHERE url IN ({placeholders})',
                urls,
            ).fetchall()
        else:
            rows = connection.execute(
                'SELECT transport, url, status, checked_at, latency_ms, reason FROM vpn_line_health'
            ).fetchall()
    return {
        (row['transport'], row['url']): dict(row)
        for row in rows
        if row['transport'] in _LINE_HEALTH_TRANSPORTS
    }
