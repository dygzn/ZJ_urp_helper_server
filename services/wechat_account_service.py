"""微信直接关联学号；不依赖或修改网页设备关系。"""
from datetime import datetime
from flask import has_request_context, request

from database import get_db, migrate_account_password
from services.credential_service import CredentialCipher
from services.user_service import require_saved_account_password


class BindingConflict(ValueError):
    pass


def get_account(openid):
    with get_db() as conn:
        row = conn.execute('''SELECT a.username, a.password, w.bind_time
            FROM wechat_account_bindings w JOIN user_account a ON a.username = w.username
            WHERE w.openid = ?''', (openid,)).fetchone()
        if row:
            account = dict(row)
            account['password'] = migrate_account_password(conn, row['username'], row['password'])
            if has_request_context():
                request.environ['urp.wechat_username'] = account['username']
            return account
    return None


def bind_account(openid, username, password, *, verify_saved=False):
    now = datetime.now().isoformat()
    with get_db() as conn:
        # 先处理账号，再锁定微信绑定。两种登录方式按同一顺序取锁。
        if verify_saved:
            require_saved_account_password(conn, username, password)
        else:
            password = CredentialCipher().encrypt(password)
            conn.execute('''INSERT OR IGNORE INTO user_account
                (username, password, registered_at, last_bind_time, archived_at)
                VALUES (?, ?, ?, ?, ?)''', (username, password, now, now, now))
            conn.execute('''UPDATE user_account SET password = ?, last_bind_time = ?, archived_at = ?
                WHERE username = ?''', (password, now, now, username))
        conn.execute('''INSERT OR IGNORE INTO wechat_account_bindings
            (openid, username, bind_time, updated_at) VALUES (?, NULL, ?, ?)''', (openid, now, now))
        # 条件 UPDATE 防止两个并发绑定把同一微信覆盖到不同学号。
        try:
            cursor = conn.execute('''UPDATE wechat_account_bindings
                SET username = ?, bind_time = ?, updated_at = ?
                WHERE openid = ? AND (username IS NULL OR username = ?)''',
                (username, now, now, openid, username))
        except Exception as exc:
            if 'unique' in str(exc).lower() or getattr(exc, 'args', [None])[0] == 1062:
                raise BindingConflict('该学号已绑定其他微信，请先解绑') from exc
            raise
        if cursor.rowcount == 0:
            row = conn.execute('SELECT username FROM wechat_account_bindings WHERE openid = ?', (openid,)).fetchone()
            if not row or row['username'] != username:
                raise BindingConflict('请先解绑当前学号，再绑定新学号')


def unbind_account(openid):
    with get_db() as conn:
        row = conn.execute(
            'SELECT username FROM wechat_account_bindings WHERE openid = ?',
            (openid,),
        ).fetchone()
        previous_username = row['username'] if row else None
        conn.execute('''INSERT OR IGNORE INTO wechat_account_bindings
            (openid, username, bind_time, updated_at) VALUES (?, NULL, ?, ?)''',
            (openid, datetime.now().isoformat(), datetime.now().isoformat()))
        conn.execute('UPDATE wechat_account_bindings SET username = NULL, updated_at = ? WHERE openid = ?',
                     (datetime.now().isoformat(), openid))
        if previous_username:
            try:
                from services.grade_alert_service import handle_account_unbound
                handle_account_unbound(previous_username, conn=conn)
            except Exception:
                pass
