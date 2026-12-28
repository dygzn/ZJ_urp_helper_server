"""
用户绑定管理服务
"""
from datetime import datetime
import hmac
import sqlite3
import time
from functools import wraps
from flask import g, has_request_context, request
from database import get_db, migrate_account_password
from services.credential_service import CredentialCipher, CredentialError
from services.temporary_session_service import current_temporary_session, get_temporary_session


def get_device_id():
    """只接受显式设备标识；微信身份由 /api/wechat 专用接口校验。"""
    device_id = (request.headers.get('X-Device-ID') or '').strip()
    if not device_id or len(device_id) > 128:
        return None
    return device_id


def invalidate_request_identity():
    if has_request_context():
        request.environ.pop('urp.identity_cache', None)
        g.temporary_session = None


def _request_identity_cache(function):
    @wraps(function)
    def resolve(device_id):
        if not has_request_context():
            return function(device_id)
        cache = request.environ.setdefault('urp.identity_cache', {})
        if device_id in cache:
            user, temporary = cache[device_id]
            if not temporary or temporary['expires_at'] > time.time():
                g.temporary_session = temporary
                return dict(user) if user else None
        user = function(device_id)
        cache[device_id] = (dict(user) if user else None, getattr(g, 'temporary_session', None))
        return user
    return resolve


@_request_identity_cache
def get_user_by_device(device_id):
    """根据设备绑定获取账号主表资料。

    ``users`` 只负责证明设备绑定关系；账号密码始终来自 ``user_account``。
    """
    if not device_id:
        if has_request_context():
            g.temporary_session = None
        return None
    temporary = get_temporary_session(device_id)
    if temporary:
        if has_request_context():
            g.temporary_session = temporary
        return {
            'device_id': device_id,
            'username': temporary['username'],
            'password': None,
            'temporary': True,
            'expires_at': temporary['expires_at'],
        }
    if has_request_context():
        g.temporary_session = None
    with get_db() as conn:
        row = conn.execute(
            '''SELECT b.device_id, b.username, b.bind_time,
                      a.password, a.registered_at, a.last_bind_time
               FROM users AS b
               INNER JOIN user_account AS a ON a.username = b.username
               WHERE b.device_id = ?''',
            (device_id,)
        ).fetchone()
        if row:
            return {
                'device_id': row['device_id'],
                'username': row['username'],
                'password': migrate_account_password(conn, row['username'], row['password']),
                'bind_time': row['bind_time'],
                'registered_at': row['registered_at'],
                'last_bind_time': row['last_bind_time'],
            }
        return None


def binding_is_current(conn, user, *, lock=False):
    """在业务事务中复核登录，防止读取请求体或等锁期间设备换号、解绑或临时登录到期。"""
    suffix = ' FOR UPDATE' if lock and not isinstance(conn, sqlite3.Connection) else ''
    # 与切换至临时登录保持相同的锁顺序。
    if not user.get('temporary'):
        binding = conn.execute('SELECT username, bind_time FROM users WHERE device_id = ?' + suffix,
                               (user['device_id'],)).fetchone()
        if not binding or (binding['username'], binding['bind_time']) != (user['username'], user['bind_time']):
            return False
    session = conn.execute(
        'SELECT username, session_id, expires_at FROM temporary_sessions WHERE device_id = ?' + suffix,
        (user['device_id'],),
    ).fetchone()
    if not session or session['expires_at'] <= time.time():
        return not user.get('temporary')
    original = current_temporary_session(user['username'])
    return bool(user.get('temporary') and original and session['session_id'] == original['session_id']
                and session['username'] == user['username'])


def get_user_by_username(username):
    """根据学号获取账号主表资料，并附带当前设备绑定（如果存在）。"""
    with get_db() as conn:
        row = conn.execute(
            '''SELECT a.username, a.password, a.registered_at, a.last_bind_time,
                      b.device_id, b.bind_time
               FROM user_account AS a
               LEFT JOIN users AS b ON b.username = a.username
               WHERE a.username = ?
               ORDER BY b.bind_time DESC LIMIT 1''',
            (username,)
        ).fetchone()
        if row:
            return {
                'username': row['username'],
                'password': migrate_account_password(conn, row['username'], row['password']),
                'device_id': row['device_id'],
                'bind_time': row['bind_time'] or row['last_bind_time'],
                'registered_at': row['registered_at'],
                'last_bind_time': row['last_bind_time'],
            }
        return None


class SavedCredentialMismatch(ValueError):
    """凭据不存在、无法验证或与用户输入不符。"""


def require_saved_account_password(conn, username, password):
    """在创建绑定或会话的事务中核对最新凭据。"""
    sql = 'SELECT username, password FROM user_account WHERE username = ?'
    if isinstance(conn, sqlite3.Connection):
        if not conn.in_transaction:
            conn.execute('BEGIN IMMEDIATE')
    else:
        sql += ' FOR UPDATE'
    row = conn.execute(sql, (username,)).fetchone()
    if not row or row['username'] != username or not isinstance(password, str):
        raise SavedCredentialMismatch
    try:
        saved = CredentialCipher().decrypt(row['password'])
        matches = isinstance(saved, str) and bool(saved) and hmac.compare_digest(
            saved.encode('utf-8'), password.encode('utf-8')
        )
    except (CredentialError, UnicodeError):
        raise SavedCredentialMismatch from None
    if not matches:
        raise SavedCredentialMismatch


def lock_previous_binding(conn, identifier, *, wechat=False, new_username=None):
    """锁顺序统一为账号、绑定。等锁期间设备如已换号则回滚，避免误删或漏撤权。"""
    sqlite = isinstance(conn, sqlite3.Connection)
    if sqlite and not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    query = ('SELECT username FROM wechat_account_bindings WHERE openid = ?' if wechat
             else 'SELECT username FROM users WHERE device_id = ?')
    row = conn.execute(query, (identifier,)).fetchone()
    previous = row['username'] if row else None
    if not sqlite:
        for name in sorted({previous, new_username} - {None, ''}):
            conn.execute('SELECT username FROM user_account WHERE username = ? FOR UPDATE', (name,)).fetchone()
        current = conn.execute(query + ' FOR UPDATE', (identifier,)).fetchone()
        if (current['username'] if current else None) != previous:
            raise RuntimeError('设备绑定已变化，请重试')
    return previous


def bind_user(device_id, username, password, invitation_token=None, *, verify_saved=False):
    """更新账号主表并绑定设备；账号主表是唯一凭据来源。"""
    with get_db() as conn:
        now = datetime.now().isoformat()
        previous_username = lock_previous_binding(conn, device_id, new_username=username)
        if verify_saved:
            require_saved_account_password(conn, username, password)
        else:
            password = CredentialCipher().encrypt(password)
            # 先幂等占位，再更新最新凭据，避免并发绑定时竞争账号主键。
            conn.execute('''INSERT OR IGNORE INTO user_account
                (username, password, registered_at, last_bind_time, archived_at)
                VALUES (?, ?, ?, ?, ?)''',
                (username, password, now, now, now))
            conn.execute('''UPDATE user_account
                SET password = ?,
                    registered_at = CASE
                        WHEN registered_at IS NULL OR registered_at = '' OR registered_at > ? THEN ?
                        ELSE registered_at
                    END,
                    last_bind_time = ?, archived_at = ?
                WHERE username = ?''',
                (password, now, now, now, now, username))
        conn.execute('''
            INSERT OR REPLACE INTO users (device_id, username, password, bind_time)
            VALUES (?, ?, ?, ?)
        ''', (device_id, username, '', now))
        if not verify_saved:
            from services.grade_alert_service import account_login_restored
            account_login_restored(conn, username, now)
        if previous_username and previous_username != username:
            from services.grade_alert_service import handle_account_unbound
            handle_account_unbound(previous_username, conn=conn)
            from services.lab_upload_queue import cancel_queued_tasks
            cancel_queued_tasks(
                previous_username,
                device_id=device_id,
                non_temporary_only=True,
                error_code='ACCOUNT_UNBOUND',
                reason='设备已切换绑定账号，排队中的后台提交已取消',
                conn=conn,
            )
        invitation_bound = False
        if invitation_token:
            from services.invitation_service import bind_invitation_by_token
            invitation_bound = bind_invitation_by_token(
                conn, username, invitation_token
            )
            if invitation_bound:
                from services.member_service import ensure_invitation_earnings
                ensure_invitation_earnings(conn, invitee_username=username)
    invalidate_request_identity()
    if not verify_saved:
        from services.urp_service import invalidate_login_cache
        invalidate_login_cache(username)
    return invitation_bound


def unbind_user(device_id, conn=None):
    """解绑用户；解绑设备不影响学号名下的 API 密钥。

    管理员审批已经持有事务时可传入同一个连接，避免解绑和审批状态
    分别提交造成半完成状态。
    """
    invalidate_request_identity()

    def _delete_and_sync(connection):
        target_username = lock_previous_binding(connection, device_id)
        cursor = connection.execute(
            'DELETE FROM users WHERE device_id = ?',
            (device_id,)
        )
        removed = cursor.rowcount > 0
        if removed and target_username:
            from services.grade_alert_service import handle_account_unbound
            handle_account_unbound(target_username, conn=connection)
            from services.lab_upload_queue import cancel_queued_tasks
            cancel_queued_tasks(
                target_username,
                device_id=device_id,
                non_temporary_only=True,
                error_code='ACCOUNT_UNBOUND',
                reason='设备已解绑，排队中的后台提交已取消',
                conn=connection,
            )
        return removed

    if conn is not None:
        return _delete_and_sync(conn)

    with get_db() as owned_conn:
        return _delete_and_sync(owned_conn)
