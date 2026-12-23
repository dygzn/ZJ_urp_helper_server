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
from urllib.parse import quote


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
_PHYSICAL_TRANSPORTS = frozenset({'zerotier', 'v5vpn'})
ROUTING_STORE_SCHEMA_VERSION = 7
VPN_HEALTH_COOLDOWN_SECONDS = 30
VPN_HEALTH_LEASE_SECONDS = 25


class RoutingStoreMigrationRequired(sqlite3.OperationalError):
    """现有教务线路状态库版本低于 v7，需由启动或显式迁移步骤升级。"""


class VpnHealthLeaseLostError(RuntimeError):
    """当前探活任务已失去跨进程租约锁，禁止继续落库。"""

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
    transport: str = 'zerotier'


def _table_columns(connection, table_name):
    rows = connection.execute(f'PRAGMA table_info({table_name})').fetchall()
    return {row['name'] for row in rows}


def _table_exists(connection, table_name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


def _ensure_vpn_health_lock_table(connection):
    connection.execute('''
        CREATE TABLE IF NOT EXISTS vpn_health_probe_lock (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            owner TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL DEFAULT 0,
            lease_until REAL NOT NULL DEFAULT 0,
            last_completed_at REAL NOT NULL DEFAULT 0,
            pending_reprobe INTEGER NOT NULL DEFAULT 0
        )
    ''')
    lock_cols = _table_columns(connection, 'vpn_health_probe_lock')
    if 'pending_reprobe' not in lock_cols:
        connection.execute('ALTER TABLE vpn_health_probe_lock ADD COLUMN pending_reprobe INTEGER NOT NULL DEFAULT 0')


def _create_fresh_v7_schema(connection):
    """仅对全新空库（user_version=0）直接建立 v7 表结构。"""
    connection.execute('BEGIN IMMEDIATE')
    try:
        connection.execute('''
            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                source TEXT NOT NULL,
                started_at REAL NOT NULL,
                released INTEGER NOT NULL DEFAULT 0,
                outcome TEXT,
                latency_ms INTEGER
            )
        ''')
        connection.execute('CREATE INDEX IF NOT EXISTS login_attempts_by_time ON login_attempts (started_at)')
        connection.execute('CREATE INDEX IF NOT EXISTS login_attempts_by_route ON login_attempts (url, started_at)')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS login_attempts_active ON login_attempts (url, started_at) WHERE released = 0'
        )
        connection.execute('''
            CREATE TABLE IF NOT EXISTS route_health (
                url TEXT PRIMARY KEY,
                consecutive_failures INTEGER NOT NULL,
                cooldown_until REAL,
                probe_id INTEGER
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS login_affinity (
                digest BLOB PRIMARY KEY,
                url TEXT NOT NULL,
                started_at REAL NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS route_verification (
                transport TEXT NOT NULL,
                url TEXT NOT NULL,
                state TEXT NOT NULL,
                checked_at REAL NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (transport, url)
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS route_probe_lock (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                transport TEXT NOT NULL DEFAULT 'zerotier',
                url TEXT NOT NULL,
                started_at REAL NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS route_probe_history (
                transport TEXT NOT NULL,
                url TEXT NOT NULL,
                attempted_at REAL NOT NULL,
                PRIMARY KEY (transport, url)
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS route_probe_pause (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                until_at REAL NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS manual_probe_pause (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                until_at REAL NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS vpn_line_health (
                transport TEXT NOT NULL,
                url TEXT NOT NULL,
                status TEXT NOT NULL,
                checked_at REAL NOT NULL,
                latency_ms INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (transport, url)
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS vpn_line_invalidations (
                transport TEXT NOT NULL,
                url TEXT NOT NULL,
                invalidated_at REAL NOT NULL,
                PRIMARY KEY (transport, url)
            )
        ''')
        _ensure_vpn_health_lock_table(connection)
        connection.execute(f'PRAGMA user_version = {ROUTING_STORE_SCHEMA_VERSION}')
        connection.execute('COMMIT')
    except Exception:
        connection.execute('ROLLBACK')
        raise


def _migrate_to_v7(connection):
    """安全幂等迁移到 v7：route_verification / probe 表升级为 (transport, url)，新增探活租约锁表。

    来源通道不明的旧版 route_verification 记录不保留为隔离/已验证，统一视作待验证，
    避免 ZeroTier 历史隔离误阻断 V5VPN（反之亦然）。
    """
    connection.execute('BEGIN IMMEDIATE')
    try:
        rv_cols = _table_columns(connection, 'route_verification')
        if not rv_cols:
            connection.execute('''
                CREATE TABLE route_verification (
                    transport TEXT NOT NULL,
                    url TEXT NOT NULL,
                    state TEXT NOT NULL,
                    checked_at REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (transport, url)
                )
            ''')
        elif 'transport' not in rv_cols:
            connection.execute('DROP TABLE IF EXISTS route_verification_legacy_v6')
            connection.execute('ALTER TABLE route_verification RENAME TO route_verification_legacy_v6')
            connection.execute('''
                CREATE TABLE route_verification (
                    transport TEXT NOT NULL,
                    url TEXT NOT NULL,
                    state TEXT NOT NULL,
                    checked_at REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (transport, url)
                )
            ''')
            connection.execute('DROP TABLE route_verification_legacy_v6')
        elif 'reason' not in rv_cols:
            connection.execute("ALTER TABLE route_verification ADD COLUMN reason TEXT NOT NULL DEFAULT ''")

        lock_cols = _table_columns(connection, 'route_probe_lock')
        if not lock_cols:
            connection.execute('''
                CREATE TABLE route_probe_lock (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    transport TEXT NOT NULL DEFAULT 'zerotier',
                    url TEXT NOT NULL,
                    started_at REAL NOT NULL
                )
            ''')
        elif 'transport' not in lock_cols:
            connection.execute("ALTER TABLE route_probe_lock ADD COLUMN transport TEXT NOT NULL DEFAULT 'zerotier'")

        hist_cols = _table_columns(connection, 'route_probe_history')
        if not hist_cols:
            connection.execute('''
                CREATE TABLE route_probe_history (
                    transport TEXT NOT NULL,
                    url TEXT NOT NULL,
                    attempted_at REAL NOT NULL,
                    PRIMARY KEY (transport, url)
                )
            ''')
        elif 'transport' not in hist_cols:
            connection.execute('DROP TABLE IF EXISTS route_probe_history_legacy_v6')
            connection.execute('ALTER TABLE route_probe_history RENAME TO route_probe_history_legacy_v6')
            connection.execute('''
                CREATE TABLE route_probe_history (
                    transport TEXT NOT NULL,
                    url TEXT NOT NULL,
                    attempted_at REAL NOT NULL,
                    PRIMARY KEY (transport, url)
                )
            ''')
            connection.execute('DROP TABLE route_probe_history_legacy_v6')

        _ensure_vpn_health_lock_table(connection)
        connection.execute(f'PRAGMA user_version = {ROUTING_STORE_SCHEMA_VERSION}')
        connection.execute('COMMIT')
    except Exception:
        connection.execute('ROLLBACK')
        raise


def _resolve_db_path(db_path=None):
    return Path(db_path or os.environ.get('URP_ROUTING_DB_PATH') or _DEFAULT_PATH)


def _sqlite_uri(path, mode):
    return f'file:{quote(path.as_posix(), safe="/")}?mode={mode}'


def initialize_routing_store(*, db_path=None):
    """显式初始化或幂等升级教务线路状态库至 v7（应在应用启动或显式部署迁移时调用）。"""
    path = _resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=0.5, isolation_level=None)) as connection, connection:
        connection.row_factory = sqlite3.Row
        previous_version = connection.execute('PRAGMA user_version').fetchone()[0]
        version = previous_version
        if version == 0:
            _create_fresh_v7_schema(connection)
            return {'version': ROUTING_STORE_SCHEMA_VERSION, 'migrated_from': 0}
        if version < 4:
            connection.executescript('''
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
            version = 4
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
            version = 5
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
            version = 6
        if version < ROUTING_STORE_SCHEMA_VERSION:
            _migrate_to_v7(connection)
        else:
            connection.execute('BEGIN IMMEDIATE')
            try:
                _ensure_vpn_health_lock_table(connection)
                connection.execute('COMMIT')
            except Exception:
                connection.execute('ROLLBACK')
                raise
    return {'version': ROUTING_STORE_SCHEMA_VERSION, 'migrated_from': previous_version}


migrate_routing_store = initialize_routing_store


@contextmanager
def _read_connection(*, db_path=None, require_existing=False):
    """严格只读连接：库文件不存在时不建库，存在时以 SQLite URI mode=ro 打开，绝不写库或迁移。"""
    path = _resolve_db_path(db_path)
    if not path.exists():
        if require_existing:
            raise FileNotFoundError(str(path))
        yield None, 0
        return
    with closing(sqlite3.connect(
        _sqlite_uri(path, 'ro'), timeout=0.15, isolation_level=None, uri=True,
    )) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute('BEGIN')
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        yield connection, version


def get_routing_store_schema_status(*, db_path=None):
    """只读检查状态库存在性与 schema 版本，绝不建库、绝不迁移。"""
    path = _resolve_db_path(db_path)
    if not path.exists():
        return {
            'exists': False,
            'version': 0,
            'target_version': ROUTING_STORE_SCHEMA_VERSION,
            'needs_migration': False,
        }
    with _read_connection(db_path=db_path) as (connection, version):
        return {
            'exists': connection is not None,
            'version': int(version),
            'target_version': ROUTING_STORE_SCHEMA_VERSION,
            'needs_migration': 0 < int(version) < ROUTING_STORE_SCHEMA_VERSION,
        }


@contextmanager
def _transaction(*, write=False, db_path=None, require_existing=False, vpn_health_only=False):
    if not write:
        with _read_connection(db_path=db_path, require_existing=require_existing) as (connection, _version):
            yield connection
        return
    path = _resolve_db_path(db_path)
    if require_existing:
        if not path.exists():
            raise FileNotFoundError(str(path))
        conn_target = _sqlite_uri(path, 'rw')
        conn_kwargs = {'uri': True}
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn_target = path
        conn_kwargs = {}
    with closing(sqlite3.connect(conn_target, timeout=0.15, isolation_level=None, **conn_kwargs)) as connection, connection:
        connection.row_factory = sqlite3.Row
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            _create_fresh_v7_schema(connection)
            version = ROUTING_STORE_SCHEMA_VERSION
        elif version < ROUTING_STORE_SCHEMA_VERSION:
            if vpn_health_only and version >= 6:
                # 在未显式迁移的 v6 旧库上执行无凭据探活：绝不触碰 route_verification，绝不升 user_version。
                connection.execute('BEGIN IMMEDIATE')
                try:
                    _ensure_vpn_health_lock_table(connection)
                    connection.execute('COMMIT')
                except Exception:
                    connection.execute('ROLLBACK')
                    raise
            else:
                raise RoutingStoreMigrationRequired(
                    f'教务线路状态库当前为 v{version}，需显式执行迁移初始化至 v{ROUTING_STORE_SCHEMA_VERSION}。'
                )
        elif vpn_health_only:
            lock_cols = _table_columns(connection, 'vpn_health_probe_lock')
            if not lock_cols or 'pending_reprobe' not in lock_cols:
                connection.execute('BEGIN IMMEDIATE')
                try:
                    _ensure_vpn_health_lock_table(connection)
                    connection.execute('COMMIT')
                except Exception:
                    connection.execute('ROLLBACK')
                    raise
        connection.execute('BEGIN IMMEDIATE')
        yield connection


def _active_mode(transport=None):
    if transport in ('zerotier', 'v5vpn', 'auto'):
        return transport
    from services.config_service import get_urp_routing
    mode = get_urp_routing().get('transport', 'zerotier')
    return mode if mode in ('zerotier', 'v5vpn', 'auto') else 'zerotier'


def _normalize_physical_transport(transport=None):
    if transport in _PHYSICAL_TRANSPORTS:
        return transport
    mode = _active_mode(transport)
    return 'v5vpn' if mode == 'v5vpn' else 'zerotier'


def _v5vpn_online_ports(now=None):
    from services.urp_transport import inspect_v5vpn_runtime
    runtime = inspect_v5vpn_runtime(now=now)
    return frozenset(runtime['ports']) if runtime.get('online') else frozenset()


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


def _verified_detail(connection, transport, url, *, now=None, schema_version=ROUTING_STORE_SCHEMA_VERSION):
    if connection is None or schema_version < ROUTING_STORE_SCHEMA_VERSION:
        return {'status': 'unverified', 'checked_at': None, 'reason': ''}
    phys = _normalize_physical_transport(transport)
    row = connection.execute(
        'SELECT state, checked_at, reason FROM route_verification WHERE transport = ? AND url = ?',
        (phys, url),
    ).fetchone()
    if row is None:
        return {'status': 'unverified', 'checked_at': None, 'reason': ''}
    checked_at = float(row['checked_at']) if row['checked_at'] is not None else None
    reason = str(row['reason'] or '')
    # 兼容此前同时验证登录和学期数据的记录。
    if row['state'] in ('verified', 'data_verified'):
        if now is not None and can_probe_url(url) and checked_at is not None and now - checked_at >= _ROUTE_VERIFICATION_TTL:
            return {'status': 'unverified', 'checked_at': checked_at, 'reason': ''}
        return {'status': 'verified', 'checked_at': checked_at, 'reason': ''}
    return {'status': row['state'], 'checked_at': checked_at, 'reason': reason}


def _verified_status(connection, transport, url, *, now=None, schema_version=ROUTING_STORE_SCHEMA_VERSION):
    return _verified_detail(connection, transport, url, now=now, schema_version=schema_version)['status']


def _verification_record(connection, transport, url, state, now, *, reason=''):
    phys = _normalize_physical_transport(transport)
    clean_reason = str(reason or '')[:200]
    return bool(connection.execute("""
        INSERT INTO route_verification (transport, url, state, checked_at, reason) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(transport, url) DO UPDATE SET
            state = excluded.state,
            checked_at = excluded.checked_at,
            reason = excluded.reason
        WHERE route_verification.checked_at <= excluded.checked_at
    """, (phys, url, state, now, clean_reason)).rowcount)


def _quarantine(connection, transport, url, started_at, detected_at, *, reason=''):
    phys = _normalize_physical_transport(transport)
    if _verification_record(connection, phys, url, 'quarantined', started_at, reason=reason):
        # 保留全局探测间隔，但作废隔离前已开始的本通道本线路探测。
        connection.execute(
            "UPDATE route_probe_lock SET url = '!' || url WHERE transport = ? AND url = ? AND started_at <= ?",
            (phys, url, detected_at),
        )


def mark_route_unavailable(url, started_at, *, transport=None, reason='教务查询异常触发隔离'):
    """用实时教务查询观察到的故障隔离指定通道上的直连线路。"""
    if verification_enabled(urls=(url,)):
        phys = _normalize_physical_transport(transport)
        with _transaction(write=True) as connection:
            _quarantine(connection, phys, url, started_at, time.time(), reason=reason)


class RecoveryBlocked(Exception):
    """管理端复测已失效或已有探测正在执行。"""


def _resolve_recovery_transport(connection, url, transport):
    if transport in _PHYSICAL_TRANSPORTS:
        return transport if _verified_status(connection, transport, url) == 'quarantined' else None
    mode = _active_mode(transport)
    if mode in _PHYSICAL_TRANSPORTS:
        return mode if _verified_status(connection, mode, url) == 'quarantined' else None
    # auto 模式：优先恢复隔离中的 zerotier，否则恢复隔离中的 v5vpn。
    for candidate in ('zerotier', 'v5vpn'):
        if _verified_status(connection, candidate, url) == 'quarantined':
            return candidate
    return None


def _claim_probe(urls, now, *, scheduled, recovery=False, transport=None):
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return None
    with _transaction(write=True) as connection:
        chosen_transport = None
        if recovery:
            # 与领取探测锁在同一事务内检查，避免旧页面重新测试已恢复的线路。
            chosen_transport = _resolve_recovery_transport(connection, urls[0], transport)
            if chosen_transport is None:
                raise RecoveryBlocked('线路已不在隔离状态，请刷新线路用量。')
        row = connection.execute('SELECT transport, url, started_at FROM route_probe_lock WHERE id = 1').fetchone()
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
            mode = _active_mode(transport)
            from services.config_service import campus_transport_port
            if mode == 'auto':
                v5_ports = _v5vpn_online_ports(now)
                candidates = []
                for candidate_url in urls:
                    candidates.append(('zerotier', candidate_url))
                    if campus_transport_port(candidate_url) in v5_ports:
                        candidates.append(('v5vpn', candidate_url))
            else:
                candidates = [(mode, candidate_url) for candidate_url in urls]
            history = {
                (r['transport'], r['url']): r['attempted_at']
                for r in connection.execute('SELECT transport, url, attempted_at FROM route_probe_history')
            }
            chosen_transport, url = min(
                candidates,
                key=lambda item: history.get(item, float('-inf')),
            )
            if (chosen_transport, url) in history and now - history[(chosen_transport, url)] < _ROUTE_RECHECK_INTERVAL:
                return None
        elif chosen_transport is None:
            chosen_transport = _normalize_physical_transport(transport)

        connection.execute("""
            INSERT INTO route_probe_lock (id, transport, url, started_at) VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                transport = excluded.transport,
                url = excluded.url,
                started_at = excluded.started_at
        """, (chosen_transport, url, now))
        connection.execute("""
            INSERT INTO route_probe_history (transport, url, attempted_at) VALUES (?, ?, ?)
            ON CONFLICT(transport, url) DO UPDATE SET attempted_at = excluded.attempted_at
        """, (chosen_transport, url, now))
        return url, now, chosen_transport


def claim_route_probe(url, *, now=None, recovery=False, transport=None):
    return _claim_probe(
        (url,),
        time.time() if now is None else now,
        scheduled=False,
        recovery=recovery,
        transport=transport,
    )


def claim_due_probe(urls, *, now=None, transport=None):
    return _claim_probe(
        urls,
        time.time() if now is None else now,
        scheduled=True,
        transport=transport,
    )


def finish_route_probe(probe, *, success, account_rejected=False, reason=''):
    if len(probe) >= 3:
        url, started_at, transport = probe[0], probe[1], probe[2]
    else:
        url, started_at, transport = probe[0], probe[1], None
    with _transaction(write=True) as connection:
        row = connection.execute('SELECT transport, url, started_at FROM route_probe_lock WHERE id = 1').fetchone()
        if not row or row['started_at'] != started_at:
            return False
        actual_transport = transport or row['transport'] or 'zerotier'
        if row['transport'] != actual_transport or row['url'] not in (url, '!' + url):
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
        final_reason = '' if success else (reason or '登录探活失败触发隔离')
        return _verification_record(connection, actual_transport, url, state, started_at, reason=final_reason)


def _auto_v5_applicable(url, v5_ports):
    from services.config_service import campus_transport_port
    port = campus_transport_port(url)
    return port is not None and port in v5_ports


def all_routes_in_cooldown(urls, *, now=None, require_verified=None, transport=None, v5vpn_ports=None):
    """只有每条指定线路在当前生效模式的所有可用通道上都已隔离/冷却，才视为不可用。"""
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return False
    require_verified = verification_enabled(urls=urls) if require_verified is None else require_verified
    placeholders = ','.join('?' for _ in urls)
    with _read_connection() as (connection, version):
        if connection is None or version == 0:
            return False
        if require_verified:
            if version < ROUTING_STORE_SCHEMA_VERSION:
                return False
            mode = _active_mode(transport)
            if mode in _PHYSICAL_TRANSPORTS:
                return all(_verified_status(connection, mode, url, schema_version=version) == 'quarantined' for url in urls)
            v5_ports = _v5vpn_online_ports(now) if v5vpn_ports is None else frozenset(v5vpn_ports)
            for url in urls:
                zt_q = _verified_status(connection, 'zerotier', url, schema_version=version) == 'quarantined'
                if not zt_q:
                    return False
                if _auto_v5_applicable(url, v5_ports) and _verified_status(connection, 'v5vpn', url, schema_version=version) != 'quarantined':
                    return False
            return True
        if not _table_exists(connection, 'route_health'):
            return False
        now = time.time() if now is None else now
        failures = connection.execute(
            f'SELECT COUNT(*) FROM route_health WHERE url IN ({placeholders}) AND cooldown_until > ?',
            (*urls, now),
        ).fetchone()[0]
    return failures == len(urls)


def get_available_transports(url, *, mode=None, now=None, v5vpn_ports=None, db_path=None):
    """只读返回指定线路在当前模式下未处于隔离态的可用物理通道有序元组（zerotier 优先于 v5vpn）。"""
    from services.config_service import normalize_urp_url
    normalized = normalize_urp_url(url)
    active_mode = _active_mode(mode)
    with _read_connection(db_path=db_path) as (connection, version):
        if active_mode in _PHYSICAL_TRANSPORTS:
            if connection is None or version < ROUTING_STORE_SCHEMA_VERSION:
                return (active_mode,)
            if _verified_status(connection, active_mode, normalized, schema_version=version) == 'quarantined':
                return ()
            return (active_mode,)

        v5_ports = _v5vpn_online_ports(now) if v5vpn_ports is None else frozenset(v5vpn_ports)
        v5_ok = _auto_v5_applicable(normalized, v5_ports)
        if connection is None or version < ROUTING_STORE_SCHEMA_VERSION:
            return ('zerotier', 'v5vpn') if v5_ok else ('zerotier',)
        available = []
        if _verified_status(connection, 'zerotier', normalized, schema_version=version) != 'quarantined':
            available.append('zerotier')
        if v5_ok and _verified_status(connection, 'v5vpn', normalized, schema_version=version) != 'quarantined':
            available.append('v5vpn')
        return tuple(available)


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


def reserve_login(urls, *, source, now=None, require_verified=None, transport=None, v5vpn_ports=None):
    """原子选择并占用一个已启用路径，在 auto 模式下按通道独立态判定，ZeroTier 隔离时不阻断 V5VPN。"""
    urls = tuple(dict.fromkeys(urls))
    if not urls:
        return None

    allow_bootstrap = require_verified is None
    require_verified = verification_enabled(urls=urls) if require_verified is None else require_verified
    mode = _active_mode(transport)
    with _transaction(write=True) as connection:
        now = time.time() if now is None else now
        connection.execute('DELETE FROM login_attempts WHERE started_at < ?', (now - _ATTEMPT_RETENTION,))
        v5_ports = _v5vpn_online_ports(now) if (mode == 'auto' and v5vpn_ports is None) else frozenset(v5vpn_ports or ())

        candidates = {}
        unknown = {}
        for url in urls:
            health = _health(connection, url, now)
            if not require_verified:
                if _status(health, now) == 'ready':
                    candidates[url] = (health, _normalize_physical_transport(mode))
                continue

            if mode in _PHYSICAL_TRANSPORTS:
                state = _verified_status(connection, mode, url, now=now)
                if state == 'verified':
                    candidates[url] = (health, mode)
                elif state == 'unverified' and not can_probe_url(url) and allow_bootstrap:
                    unknown[url] = (health, mode)
                continue

            # mode == 'auto': 分别评估 ZeroTier（主）与 V5VPN（备）通道。
            zt_state = _verified_status(connection, 'zerotier', url, now=now)
            v5_ok = _auto_v5_applicable(url, v5_ports)
            v5_state = _verified_status(connection, 'v5vpn', url, now=now) if v5_ok else None

            if zt_state == 'verified':
                candidates[url] = (health, 'zerotier')
            elif v5_state == 'verified':
                candidates[url] = (health, 'v5vpn')
            elif zt_state == 'unverified' and not can_probe_url(url) and allow_bootstrap:
                unknown[url] = (health, 'zerotier')
            elif v5_state == 'unverified' and not can_probe_url(url) and allow_bootstrap:
                unknown[url] = (health, 'v5vpn')

        if not candidates and unknown:
            candidates = unknown
        if not candidates:
            return None

        url = min(candidates, key=lambda candidate_url: _load(connection, candidate_url, now))
        attempt = connection.execute('''
            INSERT INTO login_attempts (url, source, started_at) VALUES (?, ?, ?)
        ''', (url, source if source in _SOURCES else 'unknown', now))
        health, chosen_transport = candidates[url]
        if not require_verified and health is not None and health['cooldown_until'] is not None:
            connection.execute('UPDATE route_health SET probe_id = ? WHERE url = ?', (attempt.lastrowid, url))
        return LoginLease(url, attempt.lastrowid, now, chosen_transport)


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


def settle_login(lease, outcome, *, release=True, now=None, require_verified=None, transport=None):
    """只接受首个有效结算，按 (transport, url) 维度记录隔离/验证状态。"""
    if outcome not in _OUTCOMES:
        raise ValueError('无法识别教务登录结果')

    require_verified = verification_enabled(urls=(lease.url,)) if require_verified is None else require_verified
    phys = _normalize_physical_transport(transport or getattr(lease, 'transport', None))
    with _transaction(write=True) as connection:
        now = time.time() if now is None else now
        attempt = connection.execute('''
            UPDATE login_attempts SET outcome = ?, latency_ms = ?
            WHERE id = ? AND outcome IS NULL AND started_at > ?
        ''', (outcome, max(0, round((now - lease.started_at) * 1000)), lease.id, now - _LEASE_TTL))
        if attempt.rowcount:
            if require_verified and outcome in _UPSTREAM_FAILURES:
                reason = '登录超时触发隔离' if outcome == 'timeout' else '上游连接失败触发隔离'
                _quarantine(connection, phys, lease.url, lease.started_at, now, reason=reason)
            elif (require_verified and outcome == 'success'
                  and _verified_status(connection, phys, lease.url) != 'quarantined'):
                _verification_record(connection, phys, lease.url, 'verified', lease.started_at, reason='')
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
    with _read_connection() as (connection, version):
        if connection is None or version < 1 or not _table_exists(connection, 'login_affinity'):
            return None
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


def _empty_route_metrics():
    return {
        'in_flight': 0,
        'attempts_15m': 0,
        'attempts_today': 0,
        'success_15m': 0,
        'timeouts_15m': 0,
        'failures_15m': 0,
        'rejections_15m': 0,
        'p95_ms': None,
    }


def _route_metrics(connection, url, now, today):
    if connection is None or not _table_exists(connection, 'login_attempts'):
        return _empty_route_metrics()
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


def _evaluate_effective_channel(
    connection, url, enabled, mode, now, v5_ports, *,
    require_verified=True, schema_version=ROUTING_STORE_SCHEMA_VERSION,
):
    zt_detail = _verified_detail(connection, 'zerotier', url, now=now, schema_version=schema_version)
    v5_detail = _verified_detail(connection, 'v5vpn', url, now=now, schema_version=schema_version)
    v5_ok = _auto_v5_applicable(url, v5_ports)

    if not enabled:
        return {
            'status': 'disabled',
            'effective_transport': mode if mode in _PHYSICAL_TRANSPORTS else None,
            'quarantined': False,
            'quarantine_reason': '',
            'recovery_transport': None,
            'degraded_transports': [],
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }

    if not require_verified:
        health = _health(connection, url, now) if (connection is not None and _table_exists(connection, 'route_health')) else None
        status = _status(health, now)
        return {
            'status': status,
            'effective_transport': _normalize_physical_transport(mode),
            'quarantined': False,
            'quarantine_reason': '',
            'recovery_transport': None,
            'degraded_transports': [],
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }

    if mode in _PHYSICAL_TRANSPORTS:
        detail = zt_detail if mode == 'zerotier' else v5_detail
        is_q = detail['status'] == 'quarantined'
        return {
            'status': detail['status'],
            'effective_transport': mode,
            'quarantined': is_q,
            'quarantine_reason': detail['reason'] or ('生产登录异常已隔离' if is_q else ''),
            'recovery_transport': mode if is_q else None,
            'degraded_transports': [mode] if is_q else [],
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }

    # auto 模式：按 ZeroTier 与 V5VPN 独立验证态综合判定。
    zt_status = zt_detail['status']
    v5_status = v5_detail['status'] if v5_ok else None
    degraded = []
    if zt_status == 'quarantined':
        degraded.append('zerotier')
    if v5_status == 'quarantined':
        degraded.append('v5vpn')

    if zt_status == 'verified':
        return {
            'status': 'verified',
            'effective_transport': 'zerotier',
            'quarantined': False,
            'quarantine_reason': '',
            'recovery_transport': 'v5vpn' if v5_status == 'quarantined' else None,
            'degraded_transports': degraded,
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }
    if v5_status == 'verified':
        return {
            'status': 'verified',
            'effective_transport': 'v5vpn',
            'quarantined': False,
            'quarantine_reason': '',
            'recovery_transport': 'zerotier' if zt_status == 'quarantined' else None,
            'degraded_transports': degraded,
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }
    if zt_status == 'unverified':
        return {
            'status': 'unverified',
            'effective_transport': 'zerotier',
            'quarantined': False,
            'quarantine_reason': '',
            'recovery_transport': 'v5vpn' if v5_status == 'quarantined' else None,
            'degraded_transports': degraded,
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }
    if v5_status == 'unverified':
        return {
            'status': 'unverified',
            'effective_transport': 'v5vpn',
            'quarantined': False,
            'quarantine_reason': '',
            'recovery_transport': 'zerotier' if zt_status == 'quarantined' else None,
            'degraded_transports': degraded,
            'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
        }

    # ZeroTier 隔离，且 V5VPN 不可用或同样隔离。
    rec_transport = 'zerotier' if zt_status == 'quarantined' else ('v5vpn' if v5_status == 'quarantined' else None)
    reason = zt_detail['reason'] or (v5_detail['reason'] if v5_ok else '') or '生产登录异常已隔离'
    return {
        'status': 'quarantined',
        'effective_transport': 'zerotier',
        'quarantined': True,
        'quarantine_reason': reason,
        'recovery_transport': rec_transport,
        'degraded_transports': degraded,
        'channels': {'zerotier': zt_detail, 'v5vpn': v5_detail},
    }


def get_login_metrics(settings, *, now=None, require_verified=None, v5vpn_ports=None):
    """只读返回当前配置下各条路径的一致快照，今日统计按上海时间零点滚动，绝不建库或触发迁移。"""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, _SHANGHAI_TIME).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    routes = [(item['url'], 'direct', item['enabled']) for item in settings['direct_urls']]
    mode = settings.get('transport', 'zerotier')
    require_verified = True if require_verified is None else require_verified
    v5_ports = _v5vpn_online_ports(now) if (mode == 'auto' and v5vpn_ports is None) else frozenset(v5vpn_ports or ())

    rows = []
    with _read_connection() as (connection, version):
        for url, kind, enabled in routes:
            evaluated = _evaluate_effective_channel(
                connection, url, enabled, mode, now, v5_ports,
                require_verified=require_verified, schema_version=version,
            )
            rows.append({'url': url, 'kind': kind, 'status': evaluated['status'], **_route_metrics(connection, url, now, today)})
    return rows


def get_route_channel_states(settings, *, now=None, v5vpn_ports=None):
    """只读返回当前配置下每条线路在各通道的详细验证与隔离状态，绝不建库或触发迁移。"""
    now = time.time() if now is None else now
    mode = settings.get('transport', 'zerotier')
    v5_ports = _v5vpn_online_ports(now) if (mode == 'auto' and v5vpn_ports is None) else frozenset(v5vpn_ports or ())
    states = {}
    with _read_connection() as (connection, version):
        for item in settings.get('direct_urls') or []:
            url = item['url']
            enabled = bool(item.get('enabled'))
            evaluated = _evaluate_effective_channel(
                connection, url, enabled, mode, now, v5_ports,
                require_verified=True, schema_version=version,
            )
            rec_transport = evaluated['recovery_transport']
            can_recover = bool(enabled and rec_transport is not None)
            states[url] = {
                'transport_mode': mode,
                **evaluated,
                'can_recover': can_recover,
                'recovery': ('server' if can_probe_url(url) else 'manual') if can_recover else None,
            }
    return states


_LINE_HEALTH_TRANSPORTS = frozenset({'zerotier', 'v5vpn'})
_LINE_HEALTH_STATES = frozenset({'ok', 'failed'})


def _assert_active_vpn_health_lease(connection, lease_owner, current):
    if lease_owner is None:
        return
    row = connection.execute(
        'SELECT owner, lease_until FROM vpn_health_probe_lock WHERE id = 1'
    ).fetchone()
    if row is None or str(row['owner'] or '') != str(lease_owner) or float(row['lease_until'] or 0) <= current:
        raise VpnHealthLeaseLostError('探活租约已失效或被其他进程接管，放弃写入。')


def record_vpn_line_health(
    transport, url, *, status, checked_at, latency_ms=None, reason='',
    now=None, db_path=None, require_existing=False, require_lease_owner=None,
):
    """按 (transport, url) 独立记录线路探测结果。

    必须在取得 SQLite 写锁（BEGIN IMMEDIATE）后再读取当前可信时钟，
    可选在同一事务内校验租约所有权，失主立即放弃写入。
    """
    if transport not in _LINE_HEALTH_TRANSPORTS:
        raise ValueError('仅支持分别记录 zerotier 或 v5vpn 线路状态')
    if status not in _LINE_HEALTH_STATES:
        raise ValueError('无效的线路检测状态')
    latency = None if latency_ms is None else max(0, int(latency_ms))
    clean_reason = str(reason or '')[:200]
    checked = float(checked_at)
    with _transaction(write=True, db_path=db_path, require_existing=require_existing, vpn_health_only=True) as connection:
        locked_now = time.time() if now is None else float(now)
        _assert_active_vpn_health_lease(connection, require_lease_owner, locked_now)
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


def clear_vpn_line_health(
    transport, url, *, before_or_at=None, now=None, db_path=None,
    require_existing=False, require_lease_owner=None,
):
    """清除指定 (transport, url) 的旧探测结果，持写锁后取时并可选校验租约所有权。"""
    if transport not in _LINE_HEALTH_TRANSPORTS:
        raise ValueError('仅支持清除 zerotier 或 v5vpn 线路状态')
    with _transaction(write=True, db_path=db_path, require_existing=require_existing, vpn_health_only=True) as connection:
        locked_now = time.time() if now is None else float(now)
        _assert_active_vpn_health_lease(connection, require_lease_owner, locked_now)
        if before_or_at is None:
            connection.execute(
                'DELETE FROM vpn_line_health WHERE transport = ? AND url = ?',
                (transport, url),
            )
        else:
            cutoff = float(before_or_at)
            trusted_now = max(cutoff, locked_now)
            connection.execute(
                'DELETE FROM vpn_line_health WHERE transport = ? AND url = ? '
                'AND (checked_at <= ? OR checked_at > ? OR checked_at <= 0)',
                (transport, url, cutoff, trusted_now),
            )


def mark_vpn_line_invalidated(
    transport, url, *, invalidated_at, now=None, db_path=None,
    require_existing=False, require_lease_owner=None,
):
    """记录线路失效时间点，使离线/失效前的旧成功（含尚未落库的在途探测）在恢复后不再被复用。"""
    if transport not in _LINE_HEALTH_TRANSPORTS:
        raise ValueError('仅支持标记 zerotier 或 v5vpn 线路失效')
    at_ts = float(invalidated_at)
    with _transaction(write=True, db_path=db_path, require_existing=require_existing, vpn_health_only=True) as connection:
        locked_now = time.time() if now is None else float(now)
        _assert_active_vpn_health_lease(connection, require_lease_owner, locked_now)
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


def load_vpn_line_invalidations(urls=(), *, db_path=None, require_existing=False):
    """严格只读按 (transport, url) 读取线路失效时间点。"""
    urls = tuple(dict.fromkeys(urls))
    with _read_connection(db_path=db_path, require_existing=require_existing) as (connection, version):
        if connection is None or version < 6 or not _table_exists(connection, 'vpn_line_invalidations'):
            return {}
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


def load_vpn_line_health(urls=(), *, db_path=None, require_existing=False):
    """严格只读按 (transport, url) 读取已记录的双线路探测结果。"""
    urls = tuple(dict.fromkeys(urls))
    with _read_connection(db_path=db_path, require_existing=require_existing) as (connection, version):
        if connection is None or version < 5 or not _table_exists(connection, 'vpn_line_health'):
            return {}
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


def acquire_vpn_health_probe_lease(
    *,
    owner,
    now=None,
    lease_seconds=VPN_HEALTH_LEASE_SECONDS,
    cooldown_seconds=VPN_HEALTH_COOLDOWN_SECONDS,
    force=False,
    mark_pending_on_busy=False,
    db_path=None,
    require_existing=False,
):
    """跨进程 SQLite 原子租约锁 + 冷却期保护；抢锁失败且带 mark_pending_on_busy 时原子标记待补测。"""
    with _transaction(write=True, db_path=db_path, require_existing=require_existing, vpn_health_only=True) as connection:
        current = time.time() if now is None else float(now)
        row = connection.execute(
            'SELECT owner, started_at, lease_until, last_completed_at, pending_reprobe '
            'FROM vpn_health_probe_lock WHERE id = 1'
        ).fetchone()
        if row is not None:
            active_owner = str(row['owner'] or '')
            lease_until = float(row['lease_until'] or 0)
            last_completed = float(row['last_completed_at'] or 0)
            if active_owner and lease_until > current:
                if mark_pending_on_busy:
                    connection.execute('UPDATE vpn_health_probe_lock SET pending_reprobe = 1 WHERE id = 1')
                remaining = max(1, int(math.ceil(lease_until - current)))
                return {
                    'acquired': False,
                    'in_progress': True,
                    'reused_cached': True,
                    'cooldown_remaining_s': remaining,
                    'pending_marked': bool(mark_pending_on_busy),
                }
            if (not force and cooldown_seconds > 0 and last_completed > 0
                    and 0 <= current - last_completed < cooldown_seconds):
                remaining = max(1, int(math.ceil(cooldown_seconds - (current - last_completed))))
                return {
                    'acquired': False,
                    'in_progress': False,
                    'reused_cached': True,
                    'cooldown_remaining_s': remaining,
                    'pending_marked': False,
                }
        else:
            last_completed = 0.0

        lease_until = current + max(1.0, float(lease_seconds))
        connection.execute('''
            INSERT INTO vpn_health_probe_lock (id, owner, started_at, lease_until, last_completed_at, pending_reprobe)
            VALUES (1, ?, ?, ?, ?, 0)
            ON CONFLICT(id) DO UPDATE SET
                owner = excluded.owner,
                started_at = excluded.started_at,
                lease_until = excluded.lease_until,
                pending_reprobe = 0
        ''', (str(owner), current, lease_until, last_completed))
        return {
            'acquired': True,
            'in_progress': False,
            'reused_cached': False,
            'cooldown_remaining_s': 0,
            'owner': str(owner),
            'started_at': current,
            'lease_until': lease_until,
            'pending_marked': False,
        }


def renew_vpn_health_probe_lease(
    owner, *, now=None, lease_seconds=VPN_HEALTH_LEASE_SECONDS, db_path=None, require_existing=False,
):
    """按 owner 条件续租跨进程探活租约；若已过期或已被其他进程接管则返回 False。"""
    with _transaction(write=True, db_path=db_path, require_existing=require_existing, vpn_health_only=True) as connection:
        current = time.time() if now is None else float(now)
        new_until = current + max(1.0, float(lease_seconds))
        cursor = connection.execute('''
            UPDATE vpn_health_probe_lock
            SET lease_until = ?
            WHERE id = 1 AND owner = ? AND lease_until > ?
        ''', (new_until, str(owner), current))
        return bool(cursor.rowcount)


def release_vpn_health_probe_lease(owner, *, completed=True, now=None, db_path=None, require_existing=False):
    """释放跨进程探活租约锁并返回真实释放状态与待补测标记。"""
    with _transaction(write=True, db_path=db_path, require_existing=require_existing, vpn_health_only=True) as connection:
        current = time.time() if now is None else float(now)
        row = connection.execute(
            'SELECT owner, lease_until, pending_reprobe FROM vpn_health_probe_lock WHERE id = 1'
        ).fetchone()
        if row is None or str(row['owner'] or '') != str(owner):
            return {'released': False, 'pending_reprobe': False}
        lease_active = float(row['lease_until'] or 0) > current
        pending_reprobe = bool(row['pending_reprobe'])
        if completed and lease_active:
            connection.execute('''
                UPDATE vpn_health_probe_lock
                SET owner = '', lease_until = 0, last_completed_at = ?, pending_reprobe = 0
                WHERE id = 1 AND owner = ?
            ''', (current, str(owner)))
            return {'released': True, 'pending_reprobe': pending_reprobe}
        connection.execute('''
            UPDATE vpn_health_probe_lock
            SET owner = '', lease_until = 0, pending_reprobe = 0
            WHERE id = 1 AND owner = ?
        ''', (str(owner),))
        return {'released': bool(lease_active and not completed), 'pending_reprobe': pending_reprobe}


def get_vpn_health_probe_state(*, now=None, cooldown_seconds=VPN_HEALTH_COOLDOWN_SECONDS, db_path=None, require_existing=False):
    """严格只读查询当前跨进程探活进行中状态及剩余冷却秒数。"""
    current = time.time() if now is None else float(now)
    with _read_connection(db_path=db_path, require_existing=require_existing) as (connection, _version):
        if connection is None or not _table_exists(connection, 'vpn_health_probe_lock'):
            return {'in_progress': False, 'cooldown_remaining_s': 0, 'last_completed_at': None}
        row = connection.execute(
            'SELECT owner, lease_until, last_completed_at FROM vpn_health_probe_lock WHERE id = 1'
        ).fetchone()
    if row is None:
        return {'in_progress': False, 'cooldown_remaining_s': 0, 'last_completed_at': None}
    active_owner = str(row['owner'] or '')
    lease_until = float(row['lease_until'] or 0)
    last_completed = float(row['last_completed_at'] or 0)
    if active_owner and lease_until > current:
        return {
            'in_progress': True,
            'cooldown_remaining_s': max(1, int(math.ceil(lease_until - current))),
            'last_completed_at': last_completed if last_completed > 0 else None,
        }
    if cooldown_seconds > 0 and last_completed > 0 and 0 <= current - last_completed < cooldown_seconds:
        return {
            'in_progress': False,
            'cooldown_remaining_s': max(1, int(math.ceil(cooldown_seconds - (current - last_completed)))),
            'last_completed_at': last_completed,
        }
    return {
        'in_progress': False,
        'cooldown_remaining_s': 0,
        'last_completed_at': last_completed if last_completed > 0 else None,
    }
