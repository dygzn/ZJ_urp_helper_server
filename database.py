"""
数据库初始化与连接管理。

默认使用本机 SQLite；在后台配置 MySQL/MariaDB 后，所有业务数据会写入同一个远程数据库，
用于多台服务器共享用户、会员、订单、返佣等数据。
"""
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from weakref import WeakSet
from flask import current_app, has_request_context, request
from constants import DB_FILE
from services import mysql_pool
from services.config_service import get_config
from services.credential_service import CredentialCipher


MYSQL_DUPLICATE_CODES = {1060, 1061, 1091}
_REQUEST_DB = 'urp.sqlite_connection'


def _default_database_config():
    return {
        'type': 'sqlite',
        'sqlite_path': DB_FILE,
        'mysql': {
            'host': '',
            'port': 3306,
            'database': 'urp_helper',
            'user': '',
            'password': '',
        }
    }


def get_database_config(config_override=None):
    config = config_override or get_config()
    db_config = dict(_default_database_config())
    saved = config.get('database') or {}
    db_config.update({k: v for k, v in saved.items() if k != 'mysql'})
    mysql = dict(db_config['mysql'])
    mysql.update(saved.get('mysql') or {})
    mysql['port'] = int(mysql.get('port') or 3306)
    db_config['mysql'] = mysql
    db_config['type'] = (db_config.get('type') or 'sqlite').lower()
    if db_config['type'] not in ('sqlite', 'mysql'):
        db_config['type'] = 'sqlite'
    return db_config


def _mysql_identifier(name):
    name = str(name or '').strip()
    if not re.match(r'^[A-Za-z0-9_]+$', name):
        raise ValueError('数据库名称只能包含字母、数字和下划线')
    return f'`{name}`'


def _replace_qmark_params(sql):
    return sql.replace('?', '%s')


def _normalize_mysql_sql(sql):
    sql = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'REPLACE INTO', sql, flags=re.IGNORECASE)
    sql = re.sub(r'INSERT\s+OR\s+IGNORE\s+INTO', 'INSERT IGNORE INTO', sql, flags=re.IGNORECASE)
    return _replace_qmark_params(sql)


class MySQLConnectionAdapter:
    def __init__(self, conn, *, pooled=False):
        self.conn = conn
        self._cursors = WeakSet() if pooled else None

    def _cursor(self, *, stream=False):
        if self.conn is None:
            raise RuntimeError('数据库事务已结束')
        if stream:
            from pymysql.cursors import SSDictCursor
            cursor = self.conn.cursor(SSDictCursor)
        else:
            cursor = self.conn.cursor()
        if self._cursors is not None:
            self._cursors.add(cursor)
        return cursor

    @contextmanager
    def stream(self, sql, params=None):
        cursor = self._cursor(stream=True)
        raw = cursor.connection
        try:
            cursor.execute(_normalize_mysql_sql(sql), params or ())
            yield cursor
        except BaseException:
            # 仍在线时排空未读结果。排空中再次断线也要保留原业务或驱动异常。
            if raw.open:
                try:
                    cursor.close()
                except Exception:
                    pass
            raise
        else:
            cursor.close()
        finally:
            if not raw.open:
                # PyMySQL 1.1.1 断线后仍会在游标和结果析构时读包，须同时解除引用。
                cursor.connection = None
                if cursor._result is not None:
                    cursor._result.unbuffered_active = False
                    cursor._result.connection = None

    def detach(self):
        self.conn = None
        for cursor in list(self._cursors):
            cursor.close()

    def execute(self, sql, params=None):
        cursor = self._cursor()
        normalized_sql = _normalize_mysql_sql(sql)
        try:
            cursor.execute(normalized_sql, params or ())
            return cursor
        except Exception as exc:
            code = exc.args[0] if getattr(exc, 'args', None) else None
            first_word = normalized_sql.lstrip().split(' ', 1)[0].upper() if normalized_sql.strip() else ''
            if code in MYSQL_DUPLICATE_CODES and first_word in ('CREATE', 'ALTER', 'DROP'):
                return cursor
            raise

    def executemany(self, sql, seq_of_params):
        cursor = self._cursor()
        cursor.executemany(_normalize_mysql_sql(sql), seq_of_params)
        return cursor

    def commit(self):
        self.conn.commit()

    def rollback(self):
        # 连接已断开就不能再发 ROLLBACK，否则会把原始断线错误覆盖成 InterfaceError。
        if self.conn.open:
            self.conn.rollback()

    def close(self):
        self.conn.close()


def _connect_sqlite(db_config):
    path = db_config.get('sqlite_path') or DB_FILE
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _connect_mysql(db_config, ensure_database=True):
    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError('当前环境缺少 PyMySQL，请先执行 pip install PyMySQL') from exc

    mysql = db_config.get('mysql') or {}
    host = (mysql.get('host') or '').strip()
    user = (mysql.get('user') or '').strip()
    password = mysql.get('password') or ''
    database = (mysql.get('database') or '').strip()
    port = int(mysql.get('port') or 3306)

    if not host or not user or not database:
        raise RuntimeError('请完整填写 MySQL 主机、数据库名和用户名')

    base_kwargs = {
        'host': host,
        'port': port,
        'user': user,
        'password': password,
        'charset': 'utf8mb4',
        'connect_timeout': 8,
        'read_timeout': 15,
        'write_timeout': 15,
        'cursorclass': pymysql.cursors.DictCursor,
        'autocommit': False,
    }

    if ensure_database:
        try:
            bootstrap = pymysql.connect(**base_kwargs)
            try:
                with bootstrap.cursor() as cursor:
                    cursor.execute(
                        f'CREATE DATABASE IF NOT EXISTS {_mysql_identifier(database)} '
                        'DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci'
                    )
                bootstrap.commit()
            finally:
                bootstrap.close()
        except Exception:
            # 账号可能没有 CREATE DATABASE 权限；如果目标库已经存在且可连接，也允许继续。
            probe = pymysql.connect(database=database, **base_kwargs)
            probe.close()

    return MySQLConnectionAdapter(pymysql.connect(database=database, **base_kwargs))


def init_database_connections(app):
    app.extensions[_REQUEST_DB] = True

    @app.teardown_request
    def close_request_database(_error):
        idle = request.environ.pop(_REQUEST_DB, None)
        if idle is not None:
            idle[1].close()


@contextmanager
def _pooled_mysql(db_config, pool):
    def connect():
        return _connect_mysql(db_config, ensure_database=False).conn

    with pool.connection(db_config['mysql'], connect) as raw:
        adapter = MySQLConnectionAdapter(raw, pooled=True)
        try:
            yield adapter
            adapter.detach()
            raw.commit()
        except BaseException:
            # 断线时提交结果可能未知，保留原异常，不重连或重放。
            adapter.conn = None
            try:
                raw.rollback()
            except Exception:
                pass
            raise


@contextmanager
def get_db(config_override=None, *, ensure_database=False):
    """每个调用块独立提交或回滚。显式指定的 MySQL 目标和初始化连接不进入业务池。"""
    db_config = get_database_config(config_override)
    mysql = db_config['type'] == 'mysql'
    pool = mysql_pool.current_pool()
    if not mysql and config_override is None and pool.configured:
        pool.drain()
    if mysql and config_override is None and not ensure_database and pool.size:
        with _pooled_mysql(db_config, pool) as conn:
            yield conn
        return
    can_reuse = (not mysql and not ensure_database and db_config.get('sqlite_path') != ':memory:'
                 and has_request_context() and _REQUEST_DB in current_app.extensions)
    if can_reuse and config_override is not None:
        # 自习等本地读取会传入同一份配置快照。只能借用本请求中已有且目标完全匹配的连接。
        existing = request.environ.get(_REQUEST_DB)
        can_reuse = existing is not None and existing[0] == db_config
    cache = request.environ if can_reuse else None
    # 取出空闲连接。嵌套的调用没有可复用连接时，会建立独立事务。
    idle = cache.pop(_REQUEST_DB, None) if cache is not None else None
    if idle is not None and idle[0] != db_config:
        idle[1].close()
        idle = None
    if idle is not None:
        conn = idle[1]
    elif mysql:
        conn = _connect_mysql(db_config, ensure_database=ensure_database)
    else:
        conn = _connect_sqlite(db_config)
    try:
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        finally:
            conn.close()
        raise
    else:
        if cache is not None and _REQUEST_DB not in cache:
            cache[_REQUEST_DB] = (db_config, conn)
        else:
            conn.close()


def _exec_ignore(conn, sql):
    try:
        conn.execute(sql)
    except Exception as exc:
        # 迁移需要可重复执行，但权限不足、表损坏或目标表不存在都不应
        # 被伪装成成功，否则应用会在运行请求时才以更难定位的方式失败。
        message = str(exc).lower()
        ignorable = (
            'already exists',
            'duplicate column',
            'duplicate key name',
            'duplicate key',
        )
        if not any(marker in message for marker in ignorable):
            raise


def _create_grade_alert_schema(conn, db_type):
    mysql = db_type == 'mysql'
    primary_id = 'BIGINT AUTO_INCREMENT PRIMARY KEY' if mysql else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    flag = 'TINYINT' if mysql else 'INTEGER'
    text_type = 'LONGTEXT' if mysql else 'TEXT'
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if mysql else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_subscriptions (
        username VARCHAR(64) PRIMARY KEY,
        state VARCHAR(24) NOT NULL DEFAULT 'off',
        email VARCHAR(255) NOT NULL DEFAULT '',
        email_hash VARCHAR(64) NOT NULL DEFAULT '',
        include_scores {flag} NOT NULL DEFAULT 0,
        consent_version VARCHAR(32) NOT NULL DEFAULT '',
        consent_at VARCHAR(32),
        baseline_ready {flag} NOT NULL DEFAULT 0,
        baseline_semester VARCHAR(64) NOT NULL DEFAULT '',
        baseline_source VARCHAR(24) NOT NULL DEFAULT '',
        baseline_updated_at VARCHAR(32),
        schedule_mtime_ns BIGINT NOT NULL DEFAULT 0,
        schedule_semester VARCHAR(64) NOT NULL DEFAULT '',
        last_checked_at VARCHAR(32),
        last_attempt_at VARCHAR(32),
        last_notified_at VARCHAR(32),
        last_sentinel_at VARCHAR(32),
        next_check_after VARCHAR(32),
        pause_reason VARCHAR(64) NOT NULL DEFAULT '',
        status_message VARCHAR(255) NOT NULL DEFAULT '',
        bounce_count INTEGER NOT NULL DEFAULT 0,
        last_bounce_at VARCHAR(32),
        version BIGINT NOT NULL DEFAULT 1,
        created_at VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_email_limits (
        email_hash VARCHAR(64) PRIMARY KEY,
        touched_at BIGINT NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_verification_codes (
        id {primary_id},
        username VARCHAR(64) NOT NULL,
        email VARCHAR(255) NOT NULL,
        email_hash VARCHAR(64) NOT NULL,
        code_hash VARCHAR(64) NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        expires_at BIGINT NOT NULL,
        used_at BIGINT,
        created_at BIGINT NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_baselines (
        username VARCHAR(64) NOT NULL,
        semester VARCHAR(64) NOT NULL,
        course_key VARCHAR(160) NOT NULL,
        course_no VARCHAR(64) NOT NULL DEFAULT '',
        course_seq VARCHAR(64) NOT NULL DEFAULT '',
        course_name VARCHAR(255) NOT NULL,
        credit VARCHAR(32) NOT NULL DEFAULT '',
        score VARCHAR(64) NOT NULL DEFAULT '',
        score_hash VARCHAR(64) NOT NULL,
        source VARCHAR(24) NOT NULL DEFAULT 'current',
        first_seen_at VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL,
        PRIMARY KEY (username, semester, course_key)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_courses (
        username VARCHAR(64) NOT NULL,
        semester_key VARCHAR(64) NOT NULL,
        course_key VARCHAR(160) NOT NULL,
        course_no VARCHAR(64) NOT NULL DEFAULT '',
        course_seq VARCHAR(64) NOT NULL DEFAULT '',
        course_name VARCHAR(255) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL,
        PRIMARY KEY (username, semester_key, course_key)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_deliveries (
        id {primary_id},
        delivery_uid VARCHAR(64) NOT NULL DEFAULT '',
        username VARCHAR(64) NOT NULL,
        subscription_version BIGINT NOT NULL DEFAULT 0,
        email VARCHAR(255) NOT NULL,
        include_scores {flag} NOT NULL DEFAULT 0,
        payload_json {text_type} NOT NULL,
        status VARCHAR(24) NOT NULL DEFAULT 'pending',
        handoff_stage VARCHAR(24) NOT NULL DEFAULT '',
        sending_owner VARCHAR(128) NOT NULL DEFAULT '',
        sending_lease_until BIGINT,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 4,
        next_retry_at BIGINT,
        last_error VARCHAR(255) NOT NULL DEFAULT '',
        bounce_type VARCHAR(24) NOT NULL DEFAULT '',
        reconciliation_note VARCHAR(255) NOT NULL DEFAULT '',
        created_at VARCHAR(32) NOT NULL,
        sent_at VARCHAR(32),
        updated_at VARCHAR(32) NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_unsubscribe_tokens (
        token_hash VARCHAR(64) PRIMARY KEY,
        username VARCHAR(64) NOT NULL,
        email_hash VARCHAR(64) NOT NULL,
        subscription_version BIGINT NOT NULL DEFAULT 0,
        expires_at BIGINT NOT NULL,
        used_at BIGINT,
        created_at BIGINT NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_notified_items (
        username VARCHAR(64) NOT NULL,
        semester VARCHAR(64) NOT NULL,
        course_key VARCHAR(160) NOT NULL,
        score_hash VARCHAR(64) NOT NULL,
        delivery_id BIGINT,
        created_at VARCHAR(32) NOT NULL,
        PRIMARY KEY (username, semester, course_key, score_hash)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_fanout_tasks (
        id {primary_id},
        username VARCHAR(64) NOT NULL,
        semester_key VARCHAR(64) NOT NULL,
        trigger_group_key VARCHAR(160) NOT NULL,
        trigger_course_key VARCHAR(160) NOT NULL DEFAULT '',
        status VARCHAR(16) NOT NULL DEFAULT 'pending',
        attempt INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        due_at BIGINT NOT NULL,
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL,
        UNIQUE (username, semester_key, trigger_group_key, trigger_course_key)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_login_limits (
        username VARCHAR(64) PRIMARY KEY,
        credential_id VARCHAR(64) NOT NULL,
        window_start BIGINT NOT NULL,
        attempts INTEGER NOT NULL,
        owner_id VARCHAR(64) NOT NULL,
        lease_until BIGINT NOT NULL,
        blocked VARCHAR(24) NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS grade_alert_leases (
        lease_key VARCHAR(64) PRIMARY KEY,
        owner_id VARCHAR(128) NOT NULL,
        lease_until BIGINT NOT NULL,
        heartbeat_at BIGINT NOT NULL
    ){suffix}''')


def _create_webpage_schema(conn, db_type):
    mysql = db_type == 'mysql'
    primary_id = 'BIGINT AUTO_INCREMENT PRIMARY KEY' if mysql else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    html_type = 'MEDIUMTEXT' if mysql else 'TEXT'
    category_column = "category VARCHAR(16) NOT NULL DEFAULT 'other'"
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if mysql else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS webpages (
        id {primary_id},
        title VARCHAR(60) NOT NULL,
        description VARCHAR(200) NOT NULL,
        {category_column},
        filename VARCHAR(255) NOT NULL,
        size_bytes INTEGER NOT NULL,
        published INTEGER NOT NULL DEFAULT 0 CHECK (published IN (0, 1)),
        revision BIGINT NOT NULL,
        updated_at BIGINT NOT NULL,
        html {html_type} NOT NULL
    ){suffix}''')
    if 'category' not in _table_columns(conn, 'webpages', db_type):
        _exec_ignore(conn, f'ALTER TABLE webpages ADD COLUMN {category_column}')
    _exec_ignore(conn, 'CREATE INDEX idx_webpages_published ON webpages(published, updated_at, id)')


def _create_paper_schema(conn, db_type):
    mysql = db_type == 'mysql'
    primary_id = 'BIGINT AUTO_INCREMENT PRIMARY KEY' if mysql else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    account = 'VARCHAR(64) COLLATE utf8mb4_bin' if mysql else 'TEXT'
    payload = 'MEDIUMBLOB' if mysql else 'BLOB'
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if mysql else ''
    # 只有审核中、已发布记录持有文件和唯一摘要。退出这两个状态时一并清除。
    conn.execute(f'''CREATE TABLE IF NOT EXISTS exam_papers (
        id {primary_id},
        username {account} NOT NULL,
        title VARCHAR(100) NOT NULL,
        course VARCHAR(60) NOT NULL,
        exam_year INTEGER,
        original_name VARCHAR(255) NOT NULL,
        file_size INTEGER NOT NULL,
        content_sha256 CHAR(64) UNIQUE,
        status VARCHAR(12) NOT NULL CHECK (status IN ('pending','published','rejected','withdrawn','removed')),
        reason VARCHAR(300),
        version BIGINT NOT NULL DEFAULT 1,
        created_at BIGINT NOT NULL,
        published_at BIGINT,
        updated_at BIGINT NOT NULL
    ){suffix}''')
    # 正文与列表分开。分块限制单条 MySQL 语句的长度，避免为文件调高 max_allowed_packet。
    conn.execute(f'''CREATE TABLE IF NOT EXISTS exam_paper_chunks (
        paper_id BIGINT NOT NULL,
        chunk_no INTEGER NOT NULL,
        payload {payload} NOT NULL,
        PRIMARY KEY (paper_id, chunk_no),
        FOREIGN KEY (paper_id) REFERENCES exam_papers(id)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS exam_paper_reports (
        id {primary_id},
        paper_id BIGINT NOT NULL,
        username {account} NOT NULL,
        reason VARCHAR(300) NOT NULL,
        created_at BIGINT NOT NULL,
        handled_at BIGINT,
        UNIQUE (paper_id, username),
        FOREIGN KEY (paper_id) REFERENCES exam_papers(id)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS exam_paper_storage (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        used_bytes BIGINT NOT NULL CHECK (used_bytes >= 0)
    ){suffix}''')
    _exec_ignore(conn, 'CREATE INDEX idx_paper_owner_time ON exam_papers(username, created_at, id)')
    _exec_ignore(conn, 'CREATE INDEX idx_paper_status_id ON exam_papers(status, id)')
    _exec_ignore(conn, 'CREATE INDEX idx_paper_published ON exam_papers(status, published_at, id)')
    _exec_ignore(conn, 'CREATE INDEX idx_paper_reports ON exam_paper_reports(paper_id, handled_at, id)')


def _create_chat_schema(conn, db_type):
    mysql = db_type == 'mysql'
    primary_id = 'BIGINT AUTO_INCREMENT PRIMARY KEY' if mysql else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    flag = 'TINYINT' if mysql else 'INTEGER'
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if mysql else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS chat_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        enabled {flag} NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
        readonly {flag} NOT NULL DEFAULT 0 CHECK (readonly IN (0, 1)),
        pinned_notice TEXT NOT NULL,
        max_length INTEGER NOT NULL DEFAULT 500,
        cooldown_seconds INTEGER NOT NULL DEFAULT 3,
        recall_seconds INTEGER NOT NULL DEFAULT 120,
        sensitive_words TEXT NOT NULL,
        settings_version BIGINT NOT NULL DEFAULT 1,
        history_version BIGINT NOT NULL DEFAULT 1,
        updated_at BIGINT NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS chat_user_settings (
        username VARCHAR(64) NOT NULL PRIMARY KEY,
        show_student_id {flag} NOT NULL DEFAULT 0 CHECK (show_student_id IN (0, 1)),
        anon_code VARCHAR(16) NOT NULL UNIQUE,
        updated_at BIGINT NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS chat_messages (
        id {primary_id},
        room_id VARCHAR(32) NOT NULL DEFAULT 'general',
        username VARCHAR(64),
        device_id VARCHAR(128),
        sender_role VARCHAR(8) NOT NULL CHECK (sender_role IN ('user', 'admin')),
        content TEXT NOT NULL,
        reply_to_id BIGINT,
        client_msg_id VARCHAR(36) NOT NULL UNIQUE,
        status VARCHAR(8) NOT NULL DEFAULT 'normal' CHECK (status IN ('normal', 'recalled', 'deleted')),
        deleted_by VARCHAR(8) CHECK (deleted_by IN ('user', 'admin')),
        create_time BIGINT NOT NULL,
        updated_at BIGINT NOT NULL,
        CHECK ((sender_role = 'user' AND username IS NOT NULL AND device_id IS NOT NULL)
            OR (sender_role = 'admin' AND username IS NULL AND device_id IS NULL))
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS chat_mutes (
        username VARCHAR(64) NOT NULL PRIMARY KEY,
        muted_until BIGINT,
        reason VARCHAR(200) NOT NULL,
        create_time BIGINT NOT NULL,
        updated_at BIGINT NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS chat_reports (
        id {primary_id},
        message_id BIGINT NOT NULL,
        reporter_username VARCHAR(64) NOT NULL,
        reason VARCHAR(24) NOT NULL,
        detail VARCHAR(200) NOT NULL,
        status VARCHAR(8) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved', 'ignored')),
        create_time BIGINT NOT NULL,
        handled_at BIGINT,
        UNIQUE (message_id, reporter_username)
    ){suffix}''')


def _create_schema_sqlite(conn):
    _create_chat_schema(conn, 'sqlite')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS users (
            device_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            password TEXT NOT NULL,
            bind_time TEXT NOT NULL,
            last_auto_update TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS wechat_bindings (
            openid TEXT PRIMARY KEY,
            device_id TEXT NOT NULL UNIQUE,
            unionid TEXT,
            bind_time TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS wechat_sessions (
            token_hash TEXT PRIMARY KEY,
            openid TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS pending_requests (
            request_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            old_username TEXT NOT NULL,
            new_username TEXT NOT NULL,
            reason TEXT NOT NULL,
            request_time TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            notified INTEGER DEFAULT 0
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            create_time TEXT NOT NULL,
            is_active INTEGER DEFAULT 1
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS user_read_announcements (
            device_id TEXT NOT NULL,
            announcement_id INTEGER NOT NULL,
            read_time TEXT NOT NULL,
            never_show INTEGER DEFAULT 0,
            PRIMARY KEY (device_id, announcement_id)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS feedbacks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            username TEXT NOT NULL,
            content TEXT NOT NULL,
            visibility TEXT DEFAULT 'self',
            create_time TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS feedback_replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            feedback_id INTEGER NOT NULL,
            device_id TEXT NOT NULL DEFAULT 'admin',
            username TEXT NOT NULL DEFAULT '管理员',
            content TEXT NOT NULL,
            create_time TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ad_click_stats (
            ad_key TEXT NOT NULL,
            click_date TEXT NOT NULL,
            impression_count INTEGER NOT NULL DEFAULT 0,
            click_count INTEGER NOT NULL DEFAULT 0,
            copy_count INTEGER NOT NULL DEFAULT 0,
            dismiss_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (ad_key, click_date)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ad_copy_users (
            ad_key TEXT NOT NULL,
            username TEXT NOT NULL,
            PRIMARY KEY (ad_key, username)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS memberships (
            username TEXT PRIMARY KEY,
            member_type TEXT NOT NULL,
            expire_time TEXT NOT NULL,
            create_time TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS membership_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            action TEXT NOT NULL,
            before_expire_time TEXT,
            after_expire_time TEXT,
            created_at TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_links (
            username TEXT PRIMARY KEY,
            token TEXT NOT NULL UNIQUE,
            create_time TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inviter_username TEXT NOT NULL,
            invitee_username TEXT NOT NULL UNIQUE,
            create_time TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_earnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            order_no TEXT NOT NULL,
            invitee_username TEXT NOT NULL,
            amount TEXT NOT NULL,
            rate TEXT NOT NULL,
            create_time TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_reward_claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            invitee_username TEXT NOT NULL,
            order_no TEXT NOT NULL,
            amount TEXT NOT NULL,
            rate TEXT NOT NULL,
            create_time TEXT NOT NULL,
            UNIQUE (username, invitee_username)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_milestone_rewards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            milestone_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            create_time TEXT NOT NULL,
            UNIQUE (username, milestone_id)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            real_name TEXT NOT NULL,
            alipay_account TEXT NOT NULL,
            amount TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            create_time TEXT NOT NULL,
            review_time TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            order_no TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            username TEXT NOT NULL,
            member_type TEXT NOT NULL,
            amount TEXT NOT NULL,
            pay_type TEXT,
            status TEXT DEFAULT 'pending',
            create_time TEXT NOT NULL,
            pay_time TEXT,
            notify_url TEXT,
            pay_url TEXT,
            checkout_active TINYINT DEFAULT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS admin_service_status (
            id INTEGER PRIMARY KEY,
            status_text TEXT NOT NULL,
            accepting_orders INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
    ''')


def _create_schema_mysql(conn):
    _create_chat_schema(conn, 'mysql')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS users (
            device_id VARCHAR(128) PRIMARY KEY,
            username VARCHAR(64) NOT NULL,
            password TEXT NOT NULL,
            bind_time VARCHAR(32) NOT NULL,
            last_auto_update VARCHAR(32)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS wechat_bindings (
            openid VARCHAR(128) PRIMARY KEY,
            device_id VARCHAR(128) NOT NULL UNIQUE,
            unionid VARCHAR(128),
            bind_time VARCHAR(32) NOT NULL,
            updated_at VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS wechat_sessions (
            token_hash VARCHAR(64) PRIMARY KEY,
            openid VARCHAR(128) NOT NULL,
            expires_at VARCHAR(32) NOT NULL,
            created_at VARCHAR(32) NOT NULL,
            last_seen_at VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS pending_requests (
            request_id VARCHAR(128) PRIMARY KEY,
            device_id VARCHAR(128) NOT NULL,
            old_username VARCHAR(64) NOT NULL,
            new_username VARCHAR(64) NOT NULL,
            reason TEXT NOT NULL,
            request_time VARCHAR(32) NOT NULL,
            status VARCHAR(32) DEFAULT 'pending',
            notified TINYINT DEFAULT 0
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS announcements (
            id INT AUTO_INCREMENT PRIMARY KEY,
            title VARCHAR(255) NOT NULL,
            content TEXT NOT NULL,
            create_time VARCHAR(32) NOT NULL,
            is_active TINYINT DEFAULT 1
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS user_read_announcements (
            device_id VARCHAR(128) NOT NULL,
            announcement_id INT NOT NULL,
            read_time VARCHAR(32) NOT NULL,
            never_show TINYINT DEFAULT 0,
            PRIMARY KEY (device_id, announcement_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS feedbacks (
            id INT AUTO_INCREMENT PRIMARY KEY,
            device_id VARCHAR(128) NOT NULL,
            username VARCHAR(64) NOT NULL,
            content TEXT NOT NULL,
            visibility VARCHAR(32) DEFAULT 'self',
            create_time VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS feedback_replies (
            id INT AUTO_INCREMENT PRIMARY KEY,
            feedback_id INT NOT NULL,
            device_id VARCHAR(128) NOT NULL DEFAULT 'admin',
            username VARCHAR(64) NOT NULL DEFAULT '管理员',
            content TEXT NOT NULL,
            create_time VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ad_click_stats (
            ad_key VARCHAR(64) NOT NULL,
            click_date VARCHAR(10) NOT NULL,
            impression_count INT NOT NULL DEFAULT 0,
            click_count INT NOT NULL DEFAULT 0,
            copy_count INT NOT NULL DEFAULT 0,
            dismiss_count INT NOT NULL DEFAULT 0,
            updated_at VARCHAR(32) NOT NULL,
            PRIMARY KEY (ad_key, click_date)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ad_copy_users (
            ad_key VARCHAR(64) NOT NULL,
            username VARCHAR(64) NOT NULL,
            PRIMARY KEY (ad_key, username)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS memberships (
            username VARCHAR(64) PRIMARY KEY,
            member_type VARCHAR(32) NOT NULL,
            expire_time VARCHAR(32) NOT NULL,
            create_time VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS membership_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(64) NOT NULL,
            action VARCHAR(32) NOT NULL,
            before_expire_time VARCHAR(32),
            after_expire_time VARCHAR(32),
            created_at VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_links (
            username VARCHAR(64) PRIMARY KEY,
            token VARCHAR(128) NOT NULL UNIQUE,
            create_time VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitations (
            id INT AUTO_INCREMENT PRIMARY KEY,
            inviter_username VARCHAR(64) NOT NULL,
            invitee_username VARCHAR(64) NOT NULL UNIQUE,
            create_time VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_earnings (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(64) NOT NULL,
            order_no VARCHAR(64) NOT NULL,
            invitee_username VARCHAR(64) NOT NULL,
            amount VARCHAR(32) NOT NULL,
            rate VARCHAR(16) NOT NULL,
            create_time VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_reward_claims (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(64) NOT NULL,
            invitee_username VARCHAR(64) NOT NULL,
            order_no VARCHAR(64) NOT NULL,
            amount VARCHAR(32) NOT NULL,
            rate VARCHAR(16) NOT NULL,
            create_time VARCHAR(32) NOT NULL,
            UNIQUE KEY uq_invitation_reward_claim (username, invitee_username)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS invitation_milestone_rewards (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(64) NOT NULL,
            milestone_id VARCHAR(128) NOT NULL,
            amount VARCHAR(32) NOT NULL,
            create_time VARCHAR(32) NOT NULL,
            UNIQUE KEY uq_invitation_milestone (username, milestone_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS withdrawals (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(64) NOT NULL,
            real_name VARCHAR(64) NOT NULL,
            alipay_account VARCHAR(128) NOT NULL,
            amount VARCHAR(32) NOT NULL,
            status VARCHAR(32) DEFAULT 'pending',
            create_time VARCHAR(32) NOT NULL,
            review_time VARCHAR(32)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            order_no VARCHAR(64) PRIMARY KEY,
            device_id VARCHAR(128) NOT NULL,
            username VARCHAR(64) NOT NULL,
            member_type VARCHAR(32) NOT NULL,
            amount VARCHAR(32) NOT NULL,
            pay_type VARCHAR(32),
            status VARCHAR(32) DEFAULT 'pending',
            create_time VARCHAR(32) NOT NULL,
            pay_time VARCHAR(32),
            notify_url TEXT,
            pay_url TEXT,
            checkout_active TINYINT DEFAULT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS admin_service_status (
            id INT PRIMARY KEY,
            status_text VARCHAR(40) NOT NULL,
            accepting_orders TINYINT NOT NULL DEFAULT 0,
            updated_at VARCHAR(32) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    ''')


def _create_indexes(conn):
    indexes = [
        'CREATE INDEX idx_username ON users(username)',
        'CREATE INDEX idx_wechat_binding_device ON wechat_bindings(device_id)',
        'CREATE INDEX idx_wechat_session_openid ON wechat_sessions(openid)',
        'CREATE INDEX idx_wechat_session_expire ON wechat_sessions(expires_at)',
        'CREATE INDEX idx_device_id ON pending_requests(device_id)',
        'CREATE INDEX idx_announcement_active ON announcements(is_active)',
        'CREATE INDEX idx_user_read ON user_read_announcements(device_id)',
        'CREATE INDEX idx_feedback_device ON feedbacks(device_id)',
        'CREATE INDEX idx_feedback_username_time ON feedbacks(username, create_time)',
        'CREATE INDEX idx_feedback_visibility ON feedbacks(visibility)',
        'CREATE INDEX idx_feedback_visibility_time ON feedbacks(visibility, create_time, id, username)',
        'CREATE INDEX idx_feedback_reply_time ON feedback_replies(feedback_id, create_time, id)',
        'CREATE INDEX idx_feedback_reply_fid ON feedback_replies(feedback_id)',
        'CREATE INDEX idx_ad_click_stats_date ON ad_click_stats(click_date)',
        'CREATE INDEX idx_inviter ON invitations(inviter_username)',
        'CREATE INDEX idx_invitee ON invitations(invitee_username)',
        'CREATE UNIQUE INDEX idx_invitation_links_token ON invitation_links(token)',
        # 仅新建的有效待支付订单占用 1，历史和终态行均为 NULL，允许多次续费。
        'CREATE UNIQUE INDEX idx_orders_checkout ON orders(username, member_type, pay_type, checkout_active)',
        'CREATE INDEX idx_orders_username_status ON orders(username, status)',
        'CREATE INDEX idx_orders_status_pay_time ON orders(status, pay_time)',
        'CREATE INDEX idx_earnings_username ON invitation_earnings(username)',
        'CREATE UNIQUE INDEX idx_earnings_user_order ON invitation_earnings(username, order_no)',
        'CREATE INDEX idx_earnings_order_no ON invitation_earnings(order_no)',
        'CREATE INDEX idx_reward_claims_username ON invitation_reward_claims(username)',
        'CREATE INDEX idx_milestone_rewards_username ON invitation_milestone_rewards(username)',
        'CREATE INDEX idx_withdrawals_username ON withdrawals(username)',
        'CREATE INDEX idx_withdrawals_status ON withdrawals(status)',
        'CREATE INDEX idx_withdrawals_status_time ON withdrawals(status, create_time, id)',
        'CREATE INDEX idx_withdrawals_time ON withdrawals(create_time, id)',
        'CREATE INDEX idx_withdrawals_review ON withdrawals(review_time)',
        'CREATE INDEX idx_chat_message_room_id ON chat_messages(room_id, id)',
        'CREATE INDEX idx_chat_message_author_time ON chat_messages(username, create_time)',
        'CREATE INDEX idx_chat_message_status_id ON chat_messages(status, id)',
        'CREATE INDEX idx_chat_report_status_id ON chat_reports(status, id)',
        'CREATE INDEX idx_membership_events_created_at ON membership_events(created_at)',
        'CREATE INDEX idx_membership_events_user_created ON membership_events(username, created_at)',
        'CREATE INDEX idx_grade_alert_sub_state ON grade_alert_subscriptions(state, last_checked_at)',
        'CREATE INDEX idx_grade_alert_sub_email_hash ON grade_alert_subscriptions(email_hash)',
        'CREATE INDEX idx_grade_alert_codes_user_time ON grade_alert_verification_codes(username, created_at)',
        'CREATE INDEX idx_grade_alert_codes_email_time ON grade_alert_verification_codes(email_hash, created_at)',
        'CREATE INDEX idx_grade_alert_codes_expires ON grade_alert_verification_codes(expires_at)',
        'CREATE INDEX idx_grade_alert_courses_group ON grade_alert_courses(semester_key, course_no, course_seq)',
        'CREATE UNIQUE INDEX idx_grade_alert_delivery_uid ON grade_alert_deliveries(delivery_uid)',
        'CREATE INDEX idx_grade_alert_deliveries_status ON grade_alert_deliveries(status, next_retry_at)',
        'CREATE INDEX idx_grade_alert_deliveries_user ON grade_alert_deliveries(username, created_at)',
        'CREATE INDEX idx_grade_alert_deliveries_sending ON grade_alert_deliveries(status, sending_lease_until)',
        'CREATE INDEX idx_grade_alert_unsub_user ON grade_alert_unsubscribe_tokens(username)',
        'CREATE INDEX idx_grade_alert_unsub_expires ON grade_alert_unsubscribe_tokens(expires_at)',
        'CREATE INDEX idx_grade_alert_fanout_due ON grade_alert_fanout_tasks(status, due_at)',
    ]
    if isinstance(conn, sqlite3.Connection):
        indexes.append("CREATE INDEX idx_grade_alert_baselines_cleanup "
                       "ON grade_alert_baselines(updated_at) WHERE score<>''")
    for sql in indexes:
        _exec_ignore(conn, sql)


def _run_migrations(conn, db_type):
    if db_type == 'mysql':
        migrations = [
            'ALTER TABLE pending_requests ADD COLUMN notified TINYINT DEFAULT 0',
            'ALTER TABLE users ADD COLUMN last_auto_update VARCHAR(32)',
            "ALTER TABLE feedback_replies ADD COLUMN device_id VARCHAR(128) NOT NULL DEFAULT 'admin'",
            "ALTER TABLE feedback_replies ADD COLUMN username VARCHAR(64) NOT NULL DEFAULT '管理员'",
            'ALTER TABLE orders ADD COLUMN notify_url TEXT',
            'ALTER TABLE orders ADD COLUMN pay_url TEXT',
            'ALTER TABLE orders ADD COLUMN checkout_active TINYINT DEFAULT NULL',
            'ALTER TABLE ad_click_stats ADD COLUMN impression_count INT NOT NULL DEFAULT 0',
            'ALTER TABLE ad_click_stats ADD COLUMN copy_count INT NOT NULL DEFAULT 0',
            'ALTER TABLE ad_click_stats ADD COLUMN dismiss_count INT NOT NULL DEFAULT 0',
        ]
    else:
        migrations = [
            'ALTER TABLE pending_requests ADD COLUMN notified INTEGER DEFAULT 0',
            'ALTER TABLE users ADD COLUMN last_auto_update TEXT',
            "ALTER TABLE feedback_replies ADD COLUMN device_id TEXT NOT NULL DEFAULT 'admin'",
            "ALTER TABLE feedback_replies ADD COLUMN username TEXT NOT NULL DEFAULT '管理员'",
            'ALTER TABLE orders ADD COLUMN notify_url TEXT',
            'ALTER TABLE orders ADD COLUMN pay_url TEXT',
            'ALTER TABLE orders ADD COLUMN checkout_active TINYINT DEFAULT NULL',
            'ALTER TABLE ad_click_stats ADD COLUMN impression_count INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE ad_click_stats ADD COLUMN copy_count INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE ad_click_stats ADD COLUMN dismiss_count INTEGER NOT NULL DEFAULT 0',
        ]
    for sql in migrations:
        _exec_ignore(conn, sql)
    # 旧版只记录进入次数。用历史点击数作为最低展示分母，避免迁移后出现超过 100% 的点击率。
    _exec_ignore(
        conn,
        'UPDATE ad_click_stats SET impression_count = click_count '
        'WHERE impression_count < click_count',
    )


def _drop_removed_tables(conn):
    conn.execute('DROP TABLE IF EXISTS surveys')


def _create_binding_archive_tables(conn, db_type):
    text_type = 'LONGTEXT' if db_type == 'mysql' else 'TEXT'
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if db_type == 'mysql' else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS user_account (
        username VARCHAR(64) PRIMARY KEY,
        password {text_type} NOT NULL,
        registered_at VARCHAR(32) NOT NULL,
        last_bind_time VARCHAR(32) NOT NULL,
        archived_at VARCHAR(32) NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS binding_archive_batches (
        batch_id VARCHAR(36) PRIMARY KEY,
        archived_at VARCHAR(32) NOT NULL,
        result_json {text_type} NOT NULL
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS temporary_sessions (
        device_id VARCHAR(255) PRIMARY KEY,
        session_id VARCHAR(32) NOT NULL,
        username VARCHAR(64) NOT NULL,
        expires_at BIGINT NOT NULL
    ){suffix}''')


def _migrate_temporary_sessions(conn, db_type):
    """旧临时会话表曾保存明文密码，升级时移除这一列。"""
    try:
        conn.execute('SELECT password FROM temporary_sessions WHERE 1 = 0')
    except Exception as exc:
        message = str(exc).lower()
        if 'no such column' in message or 'unknown column' in message:
            _exec_ignore(conn, 'CREATE INDEX idx_temporary_sessions_expires ON temporary_sessions(expires_at)')
            return
        raise

    if db_type == 'mysql':
        conn.execute("UPDATE temporary_sessions SET password = ''")
        conn.execute('ALTER TABLE temporary_sessions DROP COLUMN password')
    else:
        # 通过重建表兼容不支持 DROP COLUMN 的旧版 SQLite。
        conn.execute('''CREATE TABLE temporary_sessions_without_password (
            device_id VARCHAR(255) PRIMARY KEY,
            session_id VARCHAR(32) NOT NULL,
            username VARCHAR(64) NOT NULL,
            expires_at BIGINT NOT NULL
        )''')
        conn.execute('''INSERT INTO temporary_sessions_without_password
            (device_id, session_id, username, expires_at)
            SELECT device_id, session_id, username, expires_at FROM temporary_sessions''')
        conn.execute('DROP TABLE temporary_sessions')
        conn.execute('ALTER TABLE temporary_sessions_without_password RENAME TO temporary_sessions')
    _exec_ignore(conn, 'CREATE INDEX idx_temporary_sessions_expires ON temporary_sessions(expires_at)')


def _migrate_plural_user_accounts(conn):
    """把早期版本的 user_accounts（复数）合并到新的唯一账号主表。"""
    try:
        rows = conn.execute('''SELECT legacy.username, legacy.password, legacy.registered_at,
                                      legacy.last_bind_time, legacy.archived_at
            FROM user_accounts AS legacy
            LEFT JOIN user_account AS account ON account.username = legacy.username
            WHERE account.username IS NULL''').fetchall()
    except Exception as exc:
        message = str(exc).lower()
        if 'no such table' in message or "doesn't exist" in message or 'does not exist' in message:
            return
        raise
    if rows:
        # 复制前加密，INSERT IGNORE 保证并发新增账号也不会被旧资料覆盖。
        cipher = CredentialCipher()
        values = [tuple(cipher.ensure_encrypted(row[field]) if field == 'password' else row[field]
                        for field in ACCOUNT_FIELDS) for row in rows]
        conn.executemany('''INSERT OR IGNORE INTO user_account
            (username, password, registered_at, last_bind_time, archived_at)
            VALUES (?, ?, ?, ?, ?)''', values)


def init_db(config_override=None, *, admin_username=None):
    """初始化当前配置指向的数据库表结构。"""
    db_config = get_database_config(config_override)
    with get_db({'database': db_config}, ensure_database=True) as conn:
        _create_binding_archive_tables(conn, db_config['type'])
        _migrate_temporary_sessions(conn, db_config['type'])
        if db_config['type'] == 'mysql':
            _create_schema_mysql(conn)
        else:
            _create_schema_sqlite(conn)
        _run_migrations(conn, db_config['type'])
        _drop_removed_tables(conn)
        _create_grade_alert_schema(conn, db_config['type'])
        _migrate_grade_alert_columns(conn, db_config['type'])
        _create_indexes(conn)
        _create_wechat_account_bindings(conn, db_config['type'])
        _create_lab_credentials(conn, db_config['type'])
        _create_webpage_schema(conn, db_config['type'])
        _create_paper_schema(conn, db_config['type'])
        _create_lab_upload_tasks(conn, db_config['type'])
        suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if db_config['type'] == 'mysql' else ''
        # 只保存上线后新产生的未读关系，不复制反馈正文或设备信息。
        conn.execute('''CREATE TABLE IF NOT EXISTS feedback_unread_replies (
            feedback_id INTEGER NOT NULL, reply_id INTEGER NOT NULL,
            PRIMARY KEY (feedback_id, reply_id)
        )''' + suffix)
        conn.execute('''CREATE TABLE IF NOT EXISTS admin_grants (
            request_id VARCHAR(64) PRIMARY KEY, username VARCHAR(64) NOT NULL,
            requested_type VARCHAR(16) NOT NULL, days INTEGER NOT NULL,
            final_type VARCHAR(16), expire_time VARCHAR(32)
        )''' + suffix)
        conn.execute('''CREATE TABLE IF NOT EXISTS wakeup_links (
            device_id VARCHAR(128) PRIMARY KEY,
            token_hash CHAR(64) NOT NULL UNIQUE,
            snapshot_hash CHAR(64) NOT NULL,
            expires_at BIGINT NOT NULL,
            export_scope VARCHAR(8) NOT NULL DEFAULT 'courses'
        )''' + suffix)
        if 'export_scope' not in _table_columns(conn, 'wakeup_links', db_config['type']):
            _exec_ignore(conn, "ALTER TABLE wakeup_links ADD COLUMN export_scope VARCHAR(8) NOT NULL DEFAULT 'courses'")
        _exec_ignore(conn, 'CREATE INDEX idx_wakeup_expiry ON wakeup_links(expires_at)')
        from services.personal_schedule_service import create_personal_tables
        create_personal_tables(conn, db_config['type'])
        account_collation = ' COLLATE utf8mb4_bin' if db_config['type'] == 'mysql' else ''
        conn.execute(f'''CREATE TABLE IF NOT EXISTS study_plans (
            username VARCHAR(64){account_collation} NOT NULL,
            semester_start CHAR(10) NOT NULL,
            revision BIGINT NOT NULL,
            slots_json TEXT NOT NULL,
            PRIMARY KEY (username, semester_start)
        )''' + suffix)
        _exec_ignore(conn, 'CREATE INDEX idx_temporary_sessions_session_id ON temporary_sessions(session_id)')
        # MySQL DDL 会隐式提交，凭据加密和账号提升必须放在所有 DDL 后。
        conn.execute('INSERT OR IGNORE INTO exam_paper_storage (id, used_bytes) VALUES (1, 0)')
        conn.execute('INSERT OR IGNORE INTO chat_settings (id, pinned_notice, sensitive_words, updated_at) '
                     "VALUES (1, '', '[]', ?)", (time.time_ns() // 1_000_000,))
        _migrate_urp_credentials(conn, db_config['type'])
        _migrate_plural_user_accounts(conn)
        _migrate_legacy_wechat_bindings(conn)

    if admin_username:
        # 单独提交，升级准备失败也不会回滚其他用户的初始化。
        from services.admin_session_service import prepare_admin_upgrade
        with get_db({'database': db_config}) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS admin_login_upgrades '
                         '(fingerprint VARCHAR(64) PRIMARY KEY)' + suffix)
            prepare_admin_upgrade(conn, admin_username)


def _table_columns(conn, table, db_type):
    """仅用于下面固定白名单中的表；不存在的历史表返回空集合。"""
    if db_type == 'sqlite':
        return {row['name'] for row in conn.execute(f'PRAGMA table_info({table})').fetchall()}
    return {row['name'] for row in conn.execute(
        'SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS '
        'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?', (table,)
    ).fetchall()}


def migrate_account_password(conn, username, password):
    """读取时补迁移，条件更新避免覆盖另一个设备刚提交的新密码。"""
    cipher = CredentialCipher()
    if not password or cipher.is_encrypted(password) or not cipher.configured():
        return password
    encrypted = cipher.encrypt(password)
    equality = 'password = ?' if isinstance(conn, sqlite3.Connection) else 'BINARY password = BINARY ?'
    updated = conn.execute(f'UPDATE user_account SET password = ? WHERE username = ? AND {equality}',
                           (encrypted, username, password))
    if updated.rowcount == 0:
        # MySQL RR 普通 SELECT 仍可能读到旧快照；锁定读取获取最新版本。
        locking = '' if isinstance(conn, sqlite3.Connection) else ' FOR UPDATE'
        current = conn.execute('SELECT password FROM user_account WHERE username = ?' + locking,
                               (username,)).fetchone()
        if current:
            return current['password']
    return encrypted


def _migrate_urp_credentials(conn, db_type):
    """有密钥时在同一事务内加密主表与历史副本；没有密钥仍兼容旧库读取。"""
    cipher = CredentialCipher()
    if not cipher.configured():
        return
    tables = {
        'user_account': ('username',),
        'user_accounts': ('username',),
        'users': ('device_id',),
        'user_account_archive': ('batch_id', 'device_id'),
    }
    equality = 'password = ?' if db_type == 'sqlite' else 'BINARY password = BINARY ?'
    for table, keys in tables.items():
        columns = _table_columns(conn, table, db_type)
        if not {'password', *keys} <= columns:
            continue
        for row in conn.execute(f'SELECT {", ".join(keys)}, password FROM {table} '
                                "WHERE password IS NOT NULL AND password != ''").fetchall():
            encrypted = cipher.ensure_encrypted(row['password'])
            if encrypted == row['password']:
                continue
            where = ' AND '.join(f'{key} = ?' for key in keys)
            conn.execute(f'UPDATE {table} SET password = ? WHERE {where} AND {equality}',
                         (encrypted, *(row[key] for key in keys), row['password']))

    # 早期归档还可能把完整设备记录序列化到 JSON，不能遗留第二份明文。
    table = 'binding_record_archive'
    keys = ('batch_id', 'source_table', 'record_key')
    columns = _table_columns(conn, table, db_type)
    if not {*keys, 'record_json'} <= columns:
        return
    for row in conn.execute(f'SELECT {", ".join(keys)}, record_json FROM {table}').fetchall():
        record = json.loads(row['record_json'])
        if not isinstance(record, dict) or not isinstance(record.get('password'), str):
            continue
        encrypted = cipher.ensure_encrypted(record['password'])
        if encrypted == record['password']:
            continue
        record['password'] = encrypted
        where = ' AND '.join(f'{key} = ?' for key in keys)
        equality = 'record_json = ?' if db_type == 'sqlite' else 'BINARY record_json = BINARY ?'
        conn.execute(f'UPDATE {table} SET record_json = ? WHERE {where} AND {equality}',
                     (json.dumps(record, ensure_ascii=False), *(row[key] for key in keys), row['record_json']))


def _create_lab_credentials(conn, db_type):
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if db_type == 'mysql' else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS lab_credentials (
        username VARCHAR(64) PRIMARY KEY,
        password_ciphertext TEXT NOT NULL,
        updated_at VARCHAR(32) NOT NULL
    ){suffix}''')


def _create_lab_upload_tasks(conn, db_type):
    mysql = db_type == 'mysql'
    flag = 'TINYINT' if mysql else 'INTEGER'
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if mysql else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS lab_upload_tasks (
        task_id VARCHAR(36) PRIMARY KEY,
        username VARCHAR(64) NOT NULL,
        device_id VARCHAR(128) NOT NULL,
        is_temporary {flag} NOT NULL DEFAULT 0,
        temp_session_id VARCHAR(64) NOT NULL DEFAULT '',
        semester VARCHAR(128) NOT NULL,
        mode VARCHAR(64) NOT NULL DEFAULT '',
        course VARCHAR(128),
        item_id VARCHAR(32) NOT NULL DEFAULT '',
        task_key VARCHAR(128) NOT NULL,
        task_title VARCHAR(255) NOT NULL DEFAULT '',
        kind VARCHAR(16) NOT NULL,
        report_filename VARCHAR(255) NOT NULL,
        report_size BIGINT NOT NULL DEFAULT 0,
        attachment_filename VARCHAR(255) NOT NULL DEFAULT '',
        attachment_size BIGINT NOT NULL DEFAULT 0,
        staging_relpath VARCHAR(255) NOT NULL DEFAULT '',
        status VARCHAR(24) NOT NULL,
        active_slot VARCHAR(64),
        message TEXT NOT NULL,
        error_code VARCHAR(64) NOT NULL DEFAULT '',
        error_detail TEXT NOT NULL,
        result_json TEXT NOT NULL,
        worker_host VARCHAR(128) NOT NULL DEFAULT '',
        worker_pid INTEGER,
        lease_until BIGINT,
        created_at BIGINT NOT NULL,
        started_at BIGINT,
        finished_at BIGINT,
        updated_at BIGINT NOT NULL
    ){suffix}''')
    _exec_ignore(conn, 'CREATE UNIQUE INDEX idx_lab_upload_tasks_active_slot ON lab_upload_tasks(active_slot)')
    _exec_ignore(conn, 'CREATE INDEX idx_lab_upload_tasks_user_updated ON lab_upload_tasks(username, updated_at)')
    _exec_ignore(conn, 'CREATE INDEX idx_lab_upload_tasks_status_updated ON lab_upload_tasks(status, updated_at)')
    _exec_ignore(conn, 'CREATE INDEX idx_lab_upload_claim ON lab_upload_tasks(status, worker_host, created_at)')
    if not mysql:
        _exec_ignore(conn, "CREATE INDEX idx_lab_upload_history_cleanup ON lab_upload_tasks(updated_at) "
                           "WHERE status NOT IN ('queued', 'uploading')")


def _create_wechat_account_bindings(conn, db_type):
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if db_type == 'mysql' else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS wechat_account_bindings (
        openid VARCHAR(128) PRIMARY KEY,
        username VARCHAR(64) UNIQUE,
        bind_time VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL
    ){suffix}''')


def _migrate_legacy_wechat_bindings(conn):
    # 保留解绑后的空关系作为迁移标记，避免旧设备关系在下次启动时复活。
    # 旧表没有 username 唯一约束，同一学号可能对应多个历史微信。逐行按
    # 更新时间倒序导入，才能让新表稳定地保留最近关系，而不是依赖数据库
    # 未承诺的 SELECT 返回顺序；INSERT OR IGNORE 仍会保留已有的解绑标记。
    legacy_rows = conn.execute('''SELECT w.openid, u.username, w.bind_time, w.updated_at
        FROM wechat_bindings w JOIN users u ON u.device_id = w.device_id
        JOIN user_account a ON a.username = u.username
        ORDER BY w.updated_at DESC, w.openid ASC''').fetchall()
    for row in legacy_rows:
        conn.execute('''INSERT OR IGNORE INTO wechat_account_bindings
            (openid, username, bind_time, updated_at) VALUES (?, ?, ?, ?)''',
            (row['openid'], row['username'], row['bind_time'], row['updated_at']))


def test_database_config(database_config):
    """测试并初始化一个数据库配置。成功返回 (True, message)，失败返回 (False, message)。"""
    config = {'database': database_config}
    try:
        init_db(config)
        return True, '数据库连接成功，表结构已初始化'
    except Exception as exc:
        return False, str(exc)
MIGRATION_TABLES = {
    'study_plans': ['username', 'semester_start', 'revision', 'slots_json'],
    'admin_grants': ['request_id', 'username', 'requested_type', 'days', 'final_type', 'expire_time'],
    'lab_credentials': ['username', 'password_ciphertext', 'updated_at'],
    'personal_schedule_state': ['owner_key', 'semester_key', 'revision'],
    'personal_schedule_items': ['id', 'owner_key', 'semester_key', 'kind', 'source_id', 'series_id', 'original_week', 'event_json', 'version', 'updated_at'],
    'wechat_account_bindings': ['openid', 'username', 'bind_time', 'updated_at'],
    'user_account': ['username', 'password', 'registered_at', 'last_bind_time', 'archived_at'],
    # 旧 users 是设备绑定记录；先从它提取最新绑定凭据，再导入
    # 旧复数账号表。这样“旧复数表 + 更晚 users 绑定”的数据库不会
    # 因 INSERT OR IGNORE 先占用主键而丢失最新密码。
    'users': ['device_id', 'username', 'password', 'bind_time', 'last_auto_update'],
    # 仅作为旧 SQLite 导入源，当前目标表是 user_account。它必须排在
    # users 后面：只补齐 users 没有的账号，不覆盖设备表中的较新绑定。
    'user_accounts': ['username', 'password', 'registered_at', 'last_bind_time', 'archived_at'],
    'binding_archive_batches': ['batch_id', 'archived_at', 'result_json'],
    'wechat_bindings': ['openid', 'device_id', 'unionid', 'bind_time', 'updated_at'],
    'wechat_sessions': ['token_hash', 'openid', 'expires_at', 'created_at', 'last_seen_at'],
    'pending_requests': ['request_id', 'device_id', 'old_username', 'new_username', 'reason', 'request_time', 'status', 'notified'],
    'announcements': ['id', 'title', 'content', 'create_time', 'is_active'],
    'user_read_announcements': ['device_id', 'announcement_id', 'read_time', 'never_show'],
    'feedbacks': ['id', 'device_id', 'username', 'content', 'visibility', 'create_time'],
    'feedback_replies': ['id', 'feedback_id', 'device_id', 'username', 'content', 'create_time'],
    'feedback_unread_replies': ['feedback_id', 'reply_id'],
    'ad_click_stats': ['ad_key', 'click_date', 'impression_count', 'click_count', 'copy_count', 'dismiss_count', 'updated_at'],
    'ad_copy_users': ['ad_key', 'username'],
    'memberships': ['username', 'member_type', 'expire_time', 'create_time'],
    'membership_events': ['id', 'username', 'action', 'before_expire_time', 'after_expire_time', 'created_at'],
    'invitation_links': ['username', 'token', 'create_time'],
    'invitations': ['id', 'inviter_username', 'invitee_username', 'create_time'],
    'invitation_earnings': ['id', 'username', 'order_no', 'invitee_username', 'amount', 'rate', 'create_time'],
    'invitation_reward_claims': ['id', 'username', 'invitee_username', 'order_no', 'amount', 'rate', 'create_time'],
    'invitation_milestone_rewards': ['id', 'username', 'milestone_id', 'amount', 'create_time'],
    'withdrawals': ['id', 'username', 'real_name', 'alipay_account', 'amount', 'status', 'create_time', 'review_time'],
    'orders': ['order_no', 'device_id', 'username', 'member_type', 'amount', 'pay_type', 'status', 'create_time', 'pay_time', 'notify_url', 'pay_url'],
    'admin_service_status': ['id', 'status_text', 'accepting_orders', 'updated_at'],
    'grade_alert_subscriptions': [
        'username', 'state', 'email', 'email_hash', 'include_scores', 'consent_version', 'consent_at',
        'baseline_ready', 'baseline_semester', 'baseline_source', 'baseline_updated_at', 'schedule_mtime_ns', 'schedule_semester',
        'last_checked_at', 'last_attempt_at', 'last_notified_at', 'last_sentinel_at', 'next_check_after', 'pause_reason',
        'status_message', 'bounce_count', 'last_bounce_at', 'version', 'created_at', 'updated_at',
    ],
    'grade_alert_baselines': [
        'username', 'semester', 'course_key', 'course_no', 'course_seq', 'course_name',
        'credit', 'score', 'score_hash', 'source', 'first_seen_at', 'updated_at',
    ],
    'grade_alert_courses': [
        'username', 'semester_key', 'course_key', 'course_no', 'course_seq', 'course_name', 'updated_at',
    ],
    'grade_alert_deliveries': [
        'id', 'delivery_uid', 'username', 'subscription_version', 'email', 'include_scores', 'payload_json',
        'status', 'handoff_stage', 'sending_owner', 'sending_lease_until', 'attempts', 'max_attempts',
        'next_retry_at', 'last_error', 'bounce_type', 'reconciliation_note', 'created_at', 'sent_at', 'updated_at',
    ],
    'grade_alert_notified_items': [
        'username', 'semester', 'course_key', 'score_hash', 'delivery_id', 'created_at',
    ],
    'grade_alert_fanout_tasks': [
        'id', 'username', 'semester_key', 'trigger_group_key', 'trigger_course_key',
        'status', 'attempt', 'max_attempts', 'due_at', 'created_at', 'updated_at',
    ],
}
ACCOUNT_FIELDS = ('username', 'password', 'registered_at', 'last_bind_time', 'archived_at')


def _migration_operation(table):
    """已有的账号、自习计划和出分提醒记录以目标库为准，避免重复迁移覆盖后续修改。"""
    if table in ('user_accounts', 'study_plans') or table.startswith('grade_alert_'):
        return 'INSERT OR IGNORE'
    return 'REPLACE'


def _migrate_grade_alert_columns(conn, db_type):
    """幂等补齐已有出成绩提醒表新增的版本、投递租期与对账列。"""
    migrations = [
        "ALTER TABLE grade_alert_subscriptions ADD COLUMN baseline_source VARCHAR(24) NOT NULL DEFAULT ''",
        "ALTER TABLE grade_alert_subscriptions ADD COLUMN schedule_semester VARCHAR(64) NOT NULL DEFAULT ''",
        'ALTER TABLE grade_alert_subscriptions ADD COLUMN schedule_mtime_ns BIGINT NOT NULL DEFAULT 0',
        'ALTER TABLE grade_alert_subscriptions ADD COLUMN last_attempt_at VARCHAR(32)',
        'ALTER TABLE grade_alert_subscriptions ADD COLUMN version BIGINT NOT NULL DEFAULT 1',
        "ALTER TABLE grade_alert_deliveries ADD COLUMN delivery_uid VARCHAR(64) NOT NULL DEFAULT ''",
        'ALTER TABLE grade_alert_deliveries ADD COLUMN subscription_version BIGINT NOT NULL DEFAULT 0',
        "ALTER TABLE grade_alert_deliveries ADD COLUMN handoff_stage VARCHAR(24) NOT NULL DEFAULT ''",
        "ALTER TABLE grade_alert_deliveries ADD COLUMN sending_owner VARCHAR(128) NOT NULL DEFAULT ''",
        'ALTER TABLE grade_alert_deliveries ADD COLUMN sending_lease_until BIGINT',
        "ALTER TABLE grade_alert_deliveries ADD COLUMN reconciliation_note VARCHAR(255) NOT NULL DEFAULT ''",
    ]
    for sql in migrations:
        _exec_ignore(conn, sql)
    for row in conn.execute("SELECT id FROM grade_alert_deliveries WHERE delivery_uid=''").fetchall():
        conn.execute("UPDATE grade_alert_deliveries SET delivery_uid=? WHERE id=? AND delivery_uid=''",
                     ('legacy-' + str(row['id']), row['id']))
    _scrub_imported_alerts(conn)


def _scrub_imported_alerts(conn):
    # 旧版本默认将成绩写入隐藏分数的基线与投递。升级时清除，保留正常去重指纹。
    conn.execute("UPDATE grade_alert_baselines SET score='' WHERE score<>'' AND username IN "
                 "(SELECT username FROM grade_alert_subscriptions WHERE include_scores=0)")
    rows = conn.execute("SELECT id,payload_json,include_scores FROM grade_alert_deliveries "
                        "WHERE (include_scores=0 AND payload_json LIKE ?) OR payload_json LIKE ?",
                        ('%"score"%','%"score_hash"%')).fetchall()
    for row in rows:
        try:
            data = json.loads(row['payload_json'])
            for item in data['items']:
                item.pop('score_hash', None)
                if not row['include_scores']:
                    item.pop('score', None)
                    item.pop('credit', None)
        except (KeyError, AttributeError, TypeError, ValueError):
            data = {}
        conn.execute('UPDATE grade_alert_deliveries SET payload_json=? WHERE id=? AND payload_json=?',
                     (json.dumps(data, ensure_ascii=False), row['id'], row['payload_json']))

    # 将旧短摘要按账号、学期和课程加密钥转换，重放旧副本仍使用相同去重键。
    for table in ('grade_alert_baselines', 'grade_alert_notified_items'):
        legacy = conn.execute(f"SELECT username,semester,course_key,score_hash FROM {table} "
                              "WHERE LENGTH(score_hash)=32").fetchall()
        for row in legacy:
            from services.grade_alert_service import scoped_score_hash
            key = tuple(row[col] for col in ('username', 'semester', 'course_key', 'score_hash'))
            conn.execute(f"UPDATE {table} SET score_hash=? WHERE username=? AND semester=? AND course_key=? AND score_hash=?",
                         (scoped_score_hash(*key), *key))


def _merge_alert_deliveries(target, columns, rows):
    """只有同 ID、同 UID、同账号的重放可跳过。拒绝隐式改写关联投递 ID。"""
    columns = list(columns)
    if 'delivery_uid' not in columns:
        columns.append('delivery_uid')
    sql = f"INSERT INTO grade_alert_deliveries ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})"
    suffix = '' if isinstance(target, sqlite3.Connection) else ' FOR UPDATE'
    count = 0
    for source in rows:
        row = dict(source)
        uid = row['delivery_uid'] = row.get('delivery_uid') or 'legacy-' + str(row['id'])
        matches = target.execute('SELECT id,delivery_uid,username,email,created_at FROM grade_alert_deliveries '
                                 'WHERE id=? OR delivery_uid=?' + suffix, (row['id'],uid)).fetchall()
        if matches:
            if len(matches) != 1 or any(matches[0][key] != row[key]
                                       for key in ('id','delivery_uid','username','email','created_at')):
                raise ValueError('成绩提醒投递 ID 或 UID 冲突，拒绝合并，请先核对来源和目标记录')
            continue
        target.execute(sql, tuple(row[col] for col in columns))
        count += 1
    return count


CHAT_MIGRATION_TABLES = {
    'chat_user_settings': ('username', 'show_student_id', 'anon_code', 'updated_at'),
    'chat_messages': ('id', 'room_id', 'username', 'device_id', 'sender_role', 'content', 'reply_to_id',
                      'client_msg_id', 'status', 'deleted_by', 'create_time', 'updated_at'),
    'chat_mutes': ('username', 'muted_until', 'reason', 'create_time', 'updated_at'),
    'chat_reports': ('id', 'message_id', 'reporter_username', 'reason', 'detail', 'status', 'create_time', 'handled_at'),
}
CHAT_SETTING_FIELDS = ('enabled', 'readonly', 'pinned_notice', 'max_length', 'cooldown_seconds',
                       'recall_seconds', 'sensitive_words', 'settings_version', 'history_version', 'updated_at')
CHAT_SETTINGS_DEFAULTS = (0, 0, '', 500, 3, 120, '[]', 1, 1)


def _source_columns(source_conn, table):
    rows = source_conn.execute(f'PRAGMA table_info({table})').fetchall()
    return {row['name'] for row in rows}


def _check_paper_files(source):
    """在同一 SQLite 快照中逐块核实文件，不把残缺文件或错误容量带入目标库。"""
    used = 0
    for paper in source.execute('SELECT id, status, file_size, content_sha256 FROM exam_papers'):
        digest = hashlib.sha256()
        size = 0
        chunks = source.execute('SELECT chunk_no, payload FROM exam_paper_chunks '
                                'WHERE paper_id = ? ORDER BY chunk_no', (paper['id'],))
        for number, chunk in enumerate(chunks):
            if chunk['chunk_no'] != number or not chunk['payload']:
                raise ValueError('试卷分块缺失')
            size += len(chunk['payload'])
            digest.update(chunk['payload'])
        if paper['status'] in ('pending', 'published'):
            if not size or size != paper['file_size'] or digest.hexdigest() != paper['content_sha256']:
                raise ValueError('试卷文件校验失败')
            used += size
        elif size or paper['content_sha256'] is not None:
            raise ValueError('已清除的试卷仍有关联文件')
    return used


def _migrate_webpages(source, target, result):
    # 每页可达 2 MiB，逐条复制并保留编号。冲突时回滚，避免覆盖目标库已更新的发布内容。
    columns = _source_columns(source, 'webpages')
    if not columns:
        return
    fields = 'id, title, description, filename, size_bytes, published, revision, updated_at, html'
    # 旧库不含分类时省略该列，沿用目标表的默认分类。
    if 'category' in columns:
        fields += ', category'
    placeholders = ', '.join('?' for _ in fields.split(','))
    try:
        count = 0
        for row in source.execute(f'SELECT {fields} FROM webpages'):
            target.execute(f'INSERT INTO webpages ({fields}) VALUES ({placeholders})', tuple(row))
            count += 1
        result['webpages'] = count
    except Exception as exc:
        raise ValueError('网页导入失败，请检查源数据及目标网页编号是否冲突') from exc


def _migrate_paper_tables(source, target, result):
    """试卷、分块、举报的 ID 相互引用，不能用通用 REPLACE 合并不同来源的记录。"""
    tables = {
        'exam_papers': 'id, username, title, course, exam_year, original_name, file_size, '
                       'content_sha256, status, reason, version, created_at, published_at, updated_at',
        'exam_paper_chunks': 'paper_id, chunk_no, payload',
        'exam_paper_reports': 'id, paper_id, username, reason, created_at, handled_at',
    }
    present = {name for name in tables if _source_columns(source, name)}
    if not present:
        return
    if present != set(tables):
        raise ValueError('来源数据库试卷结构不完整')
    if not any(source.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in tables):
        return
    locking = '' if isinstance(target, sqlite3.Connection) else ' FOR UPDATE'
    target.execute('SELECT used_bytes FROM exam_paper_storage WHERE id = 1' + locking).fetchone()
    if any(target.execute(f'SELECT 1 FROM {table} LIMIT 1' + locking).fetchone() for table in tables):
        raise ValueError('目标数据库已有试卷数据，已停止导入')
    try:
        used = _check_paper_files(source)
        for table, fields in tables.items():
            values = ', '.join('?' for _ in fields.split(','))
            cursor = source.execute(f'SELECT {fields} FROM {table}')
            result[table] = 0
            batch_size = 4 if table == 'exam_paper_chunks' else 500
            while rows := cursor.fetchmany(batch_size):
                target.executemany(f'INSERT INTO {table} ({fields}) VALUES ({values})',
                                   [tuple(row) for row in rows])
                result[table] += len(rows)
        target.execute('UPDATE exam_paper_storage SET used_bytes = ? WHERE id = 1', (used,))
    except Exception as exc:
        raise ValueError('试卷数据导入失败，请检查来源数据和目标数据库') from exc


def _migrate_chat_tables(source, target, result):
    if not _source_columns(source, 'chat_settings'):
        if any(_source_columns(source, table) for table in CHAT_MIGRATION_TABLES):
            raise ValueError('来源数据库聊天室结构不完整')
        return

    columns = ', '.join(CHAT_SETTING_FIELDS)
    source_settings = source.execute(f'SELECT {columns} FROM chat_settings WHERE id = 1').fetchone()
    source_has_data = False
    for table, fields in CHAT_MIGRATION_TABLES.items():
        if not set(fields) <= _source_columns(source, table):
            raise ValueError('来源数据库聊天室结构不完整')
        if source.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
            source_has_data = True
    if source_settings is None:
        raise ValueError('来源数据库缺少聊天室设置')
    if tuple(source_settings)[:-1] == CHAT_SETTINGS_DEFAULTS and not source_has_data:
        return

    # 与聊天室写操作使用同一把锁，避免空目标检查与导入提交之间有新消息写入。
    locking = '' if isinstance(target, sqlite3.Connection) else ' FOR UPDATE'
    target_settings = target.execute(f'SELECT {columns} FROM chat_settings WHERE id = 1' + locking).fetchone()
    if target_settings is None or tuple(target_settings[field] for field in CHAT_SETTING_FIELDS[:-1]) != CHAT_SETTINGS_DEFAULTS:
        raise ValueError('目标数据库已有聊天室数据或配置，已停止导入')
    if any(target.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in CHAT_MIGRATION_TABLES):
        raise ValueError('目标数据库已有聊天室数据，已停止导入')

    try:
        for table, fields in CHAT_MIGRATION_TABLES.items():
            selected = ', '.join(fields)
            values = ', '.join('?' for _ in fields)
            cursor = source.execute(f'SELECT {selected} FROM {table}')
            result[table] = 0
            # 显式插入原 ID，InnoDB 与 SQLite 均会把自增序列推进至最大 ID 之后。
            # 不使用 ALTER TABLE，以免 MySQL 在数据复制中途隐式提交。
            while rows := cursor.fetchmany(500):
                target.executemany(f'INSERT INTO {table} ({selected}) VALUES ({values})',
                                   [tuple(row) for row in rows])
                result[table] += len(rows)
        assignments = ', '.join(f'{field} = ?' for field in CHAT_SETTING_FIELDS)
        target.execute(f'UPDATE chat_settings SET {assignments} WHERE id = 1', tuple(source_settings))
        result['chat_settings'] = 1
    except Exception as exc:
        # 驱动错误可能含有重复键值，例如真实学号。由外层回滚并报告通用错误。
        raise ValueError('聊天室数据导入失败，请检查来源数据和目标数据库') from exc


def _account_rows_from_legacy_users(rows, archived_at=None):
    """从旧版 users 设备记录生成一条一学号账号资料。"""
    archived_at = archived_at or datetime.now().isoformat()
    accounts = {}
    for row in rows:
        username = str(row['username'] or '').strip()
        bind_time = str(row['bind_time'] or '').strip()
        if not username or not bind_time:
            raise ValueError('旧 users 表存在缺少学号或绑定时间的记录，已停止导入')
        password = row['password'] or ''
        current = accounts.get(username)
        if current is None:
            accounts[username] = {
                'username': username,
                'password': password,
                'registered_at': bind_time,
                'last_bind_time': bind_time,
                'archived_at': archived_at,
            }
            continue

        if bind_time < current['registered_at']:
            current['registered_at'] = bind_time
        if bind_time >= current['last_bind_time']:
            # 旧版本可能已经把设备表密码清空；空值不能覆盖有效凭据。
            if password:
                current['password'] = password
            current['last_bind_time'] = bind_time
    return list(accounts.values())


def migrate_sqlite_to_current_database(sqlite_path=None):
    """把本机 SQLite 数据导入当前配置的数据库，主要用于切换到 MySQL 后迁移历史数据。"""
    db_config = get_database_config()
    if db_config['type'] != 'mysql':
        return False, '当前数据库不是 MySQL/MariaDB，无需迁移', {}

    sqlite_path = sqlite_path or db_config.get('sqlite_path') or DB_FILE
    if not os.path.exists(sqlite_path):
        return False, f'SQLite 文件不存在: {sqlite_path}', {}

    result = {}
    try:
        init_db({'database': db_config})
        source = sqlite3.connect(sqlite_path)
        source.row_factory = sqlite3.Row
        try:
            source.execute('BEGIN')
            # 导入与建表使用同一目标，长事务不占前台连接池的名额。
            with get_db({'database': db_config}) as target:
                _migrate_chat_tables(source, target, result)
                _migrate_webpages(source, target, result)
                _migrate_paper_tables(source, target, result)
                for table, columns in MIGRATION_TABLES.items():
                    try:
                        existing_columns = _source_columns(source, table)
                        usable_columns = [col for col in columns if col in existing_columns]
                        if not usable_columns:
                            result[table] = 0
                            continue
                        select_sql = f"SELECT {', '.join(usable_columns)} FROM {table}"
                        if table in ('personal_schedule_state', 'personal_schedule_items'):
                            select_sql += " WHERE owner_key LIKE 'account:%'"
                        if table == 'users' and {'username', 'bind_time', 'device_id'} <= set(usable_columns):
                            # 同一学号、同一绑定时间存在多条设备记录时，
                            # 固定设备顺序，保证迁移结果可重复。
                            select_sql += ' ORDER BY username, bind_time, device_id'
                        rows = source.execute(select_sql).fetchall()
                        if not rows:
                            result[table] = 0
                            if table == 'users':
                                result['user_account_from_users'] = 0
                            continue
                        placeholders = ', '.join(['?'] * len(usable_columns))
                        target_table = 'user_account' if table == 'user_accounts' else table
                        operation = _migration_operation(table)
                        insert_sql = f"{operation} INTO {target_table} ({', '.join(usable_columns)}) VALUES ({placeholders})"
                        values = [tuple(row[col] for col in usable_columns) for row in rows]
                        if target_table == 'user_account' and 'password' in usable_columns:
                            password_index = usable_columns.index('password')
                            values = [tuple(CredentialCipher().ensure_encrypted(value)
                                            if index == password_index else value
                                            for index, value in enumerate(row_values))
                                      for row_values in values]
                        if table == 'lab_credentials':
                            # 目标环境需能读取原密文，验证失败时回滚，避免迁移成功后无法使用。
                            from services.lab_service import _cipher
                            try:
                                cipher = _cipher()
                                for row in rows:
                                    cipher.extract_timestamp(row['password_ciphertext'].encode())
                            except Exception:
                                raise ValueError('实验站绑定密文校验失败，请核对 LAB_CREDENTIAL_KEY 与源库是否一致') from None
                        account_rows = None
                        if table == 'users':
                            # 先从旧设备记录提取账号资料，再把兼容表中的密码
                            # 清空，确保新库的凭据只存在于 user_account。
                            account_rows = _account_rows_from_legacy_users(rows)
                            if 'password' in usable_columns:
                                password_index = usable_columns.index('password')
                                values = [
                                    tuple('' if index == password_index else value
                                          for index, value in enumerate(row_values))
                                    for row_values in values
                                ]
                        if table in ('grade_alert_baselines', 'grade_alert_notified_items') and 'score_hash' in usable_columns:
                            from services.grade_alert_service import scoped_score_hash
                            values = [
                                tuple(scoped_score_hash(row['username'], row['semester'], row['course_key'], row[col])
                                      if col == 'score_hash' and len(row[col] or '') == 32 else row[col]
                                      for col in usable_columns)
                                for row in rows
                            ]
                        if table == 'grade_alert_deliveries':
                            result[table] = _merge_alert_deliveries(target, usable_columns, rows)
                        else:
                            inserted = target.executemany(insert_sql, values)
                            result[table] = inserted.rowcount if table.startswith('grade_alert_') else len(values)
                        if account_rows is not None:
                            if account_rows:
                                target.executemany(
                                    '''INSERT OR IGNORE INTO user_account
                                       (username, password, registered_at, last_bind_time, archived_at)
                                       VALUES (?, ?, ?, ?, ?)''',
                                    [tuple(CredentialCipher().ensure_encrypted(account[field])
                                           if field == 'password' else account[field] for field in ACCOUNT_FIELDS)
                                     for account in account_rows],
                                )
                            result['user_account_from_users'] = len(account_rows)
                    except Exception as table_error:
                        result[table] = f'失败: {table_error}'
                        raise
                # init_db() 在复制源表之前运行；旧 SQLite 只有 wechat_bindings
                # 时，必须在 users/user_account 已复制完成后再提升一次旧关系，
                # 否则目标库只会有兼容表而新接口仍看不到绑定。
                _migrate_legacy_wechat_bindings(target)
                _scrub_imported_alerts(target)
        finally:
            source.close()
    except Exception as exc:
        # 任何一张表失败都让 get_db 回滚整个导入，避免前面已经提交的
        # 表造成“部分迁移却显示成功”的误导。
        return False, f'SQLite 数据导入失败，已回滚: {exc}', result

    return True, 'SQLite 数据导入完成', result
