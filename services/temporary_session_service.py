"""未保存设备绑定时使用的十分钟隔离会话。"""

import json
import logging
import os
import shutil
import threading
import time
import uuid

from flask import current_app, g, has_request_context

from database import get_db


TEMPORARY_SESSION_SECONDS = 600
TEMPORARY_DATA_ROOT = os.path.join('user_data', '.temporary')
_cleanup_lock = threading.Lock()
_cleanup_pid = None
_logger = logging.getLogger(__name__)


def _session_directory(session_id):
    return os.path.join(TEMPORARY_DATA_ROOT, session_id)


def _remove_session_directory(session_id):
    # session_id 只由服务端 uuid4 生成，删除范围始终限制在临时目录内。
    if session_id and len(session_id) == 32 and all(c in '0123456789abcdef' for c in session_id):
        from services.personal_schedule_service import clear_temporary_personal_schedule
        clear_temporary_personal_schedule([session_id])
        shutil.rmtree(_session_directory(session_id), ignore_errors=True)


def _forget_runtime_state(device_id, username):
    try:
        from services.lab_service import forget_temporary_lab_session

        forget_temporary_lab_session(username, device_id)
    except Exception:
        _logger.exception('清理临时登录的进程内状态失败')


def save_temporary_session(device_id, username, cookies, url=None, *, verify_password=None):
    """只保存会话标识、学号、到期时间和教务 Cookie。"""
    from services.config_service import get_current_urp_url, normalize_urp_url, urp_url_fingerprint
    from urp.session_store import _filter_user_cookies, save_user_cookies

    from services.user_service import invalidate_request_identity, lock_previous_binding, require_saved_account_password
    invalidate_request_identity()
    target_url = normalize_urp_url(url or get_current_urp_url())
    origin = urp_url_fingerprint(target_url)
    session_id = uuid.uuid4().hex
    directory = _session_directory(session_id)
    os.makedirs(directory, mode=0o700, exist_ok=False)
    try:
        if verify_password is None:
            filtered_cookies = _filter_user_cookies(cookies)
            cookie_fd = os.open(os.path.join(directory, 'cookie.json'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(cookie_fd, 'w', encoding='utf-8') as stream:
                json.dump({'url_fingerprint': origin, 'cookies': filtered_cookies},
                          stream, ensure_ascii=False)
            save_user_cookies(
                username,
                target_url,
                filtered_cookies,
                cookie_path=os.path.join(directory, 'cookies', f'{origin}.json'),
            )
        expires_at = int(time.time()) + TEMPORARY_SESSION_SECONDS
        with get_db() as conn:
            old_bound_username = lock_previous_binding(conn, device_id, new_username=username)
            if verify_password is not None:
                require_saved_account_password(conn, username, verify_password)
            old = conn.execute(
                'SELECT session_id, username FROM temporary_sessions WHERE device_id = ?',
                (device_id,),
            ).fetchone()
            # 用户选择不保存时，此设备之前的持久绑定也不能在到期后重新生效。
            deleted_bound = conn.execute('DELETE FROM users WHERE device_id = ?', (device_id,)).rowcount > 0
            if deleted_bound and old_bound_username:
                from services.grade_alert_service import handle_account_unbound
                handle_account_unbound(old_bound_username, conn=conn)
                from services.lab_upload_queue import cancel_queued_tasks
                cancel_queued_tasks(
                    old_bound_username,
                    device_id=device_id,
                    non_temporary_only=True,
                    error_code='ACCOUNT_UNBOUND',
                    reason='设备已切换为临时登录，原排队中的后台提交已取消',
                    conn=conn,
                )
            conn.execute('''INSERT OR REPLACE INTO temporary_sessions
                (device_id, session_id, username, expires_at)
                VALUES (?, ?, ?, ?)''',
                (device_id, session_id, username, expires_at),
            )
        if old:
            _remove_session_directory(old['session_id'])
            _forget_runtime_state(device_id, old['username'])
        return expires_at
    except Exception:
        _remove_session_directory(session_id)
        raise


def delete_temporary_session(device_id):
    from services.user_service import invalidate_request_identity
    invalidate_request_identity()
    with get_db() as conn:
        row = conn.execute(
            'SELECT session_id, username FROM temporary_sessions WHERE device_id = ?',
            (device_id,),
        ).fetchone()
        if row:
            deleted = conn.execute(
                'DELETE FROM temporary_sessions WHERE device_id = ? AND session_id = ?',
                (device_id, row['session_id']),
            ).rowcount > 0
        else:
            deleted = False
    if deleted:
        _remove_session_directory(row['session_id'])
        _forget_runtime_state(device_id, row['username'])
    if has_request_context():
        g.temporary_session = None


def cleanup_expired_sessions(now=None, *, scan_orphans=True):
    """删除过期记录及其独立文件；可由定时线程和请求入口重复调用。"""
    now = int(time.time()) if now is None else int(now)
    with get_db() as conn:
        rows = conn.execute(
            'SELECT device_id, session_id, username FROM temporary_sessions WHERE expires_at <= ?',
            (now,),
        ).fetchall()
        removed = [row for row in rows if conn.execute(
            'DELETE FROM temporary_sessions WHERE device_id = ? AND session_id = ? AND expires_at <= ?',
            (row['device_id'], row['session_id'], now),
        ).rowcount > 0]
        active_ids = {
            row['session_id'] for row in conn.execute(
                'SELECT session_id FROM temporary_sessions'
            ).fetchall()
        } if scan_orphans else set()
    for row in removed:
        _remove_session_directory(row['session_id'])
        _forget_runtime_state(row['device_id'], row['username'])
    if scan_orphans and os.path.isdir(TEMPORARY_DATA_ROOT):
        for session_id in os.listdir(TEMPORARY_DATA_ROOT):
            directory = _session_directory(session_id)
            if session_id in active_ids or not os.path.isdir(directory):
                continue
            try:
                # 给尚未写入数据库的新会话留出创建时间。
                if time.time() - os.path.getmtime(directory) > 60:
                    _remove_session_directory(session_id)
            except OSError:
                pass
    return len(removed)


def get_temporary_session(device_id):
    with get_db() as conn:
        row = conn.execute('''SELECT device_id, session_id, username, expires_at
            FROM temporary_sessions WHERE device_id = ?''', (device_id,)).fetchone()
    if not row:
        return None
    session = dict(row)
    if session['expires_at'] <= int(time.time()):
        # 主池持有实验站的进程内会话。读取池拒绝过期身份，但保留清理线索给主池。
        if has_request_context() and current_app.config.get('LOCAL_READ_POOL'):
            return None
        with get_db() as conn:
            deleted = conn.execute(
                'DELETE FROM temporary_sessions WHERE device_id = ? AND session_id = ? AND expires_at <= ?',
                (device_id, session['session_id'], int(time.time())),
            ).rowcount > 0
        if deleted:
            _remove_session_directory(session['session_id'])
            _forget_runtime_state(device_id, session['username'])
        return None
    return session


def current_temporary_session(username=None):
    if not has_request_context():
        return None
    session = getattr(g, 'temporary_session', None)
    if session and (username is None or session['username'] == username):
        return session
    return None


def user_data_file(username, filename):
    """当前请求的临时账号读写隔离目录；普通账号保持原有路径。"""
    session = current_temporary_session(username)
    if session:
        return os.path.join(_session_directory(session['session_id']), filename)
    return os.path.join('user_data', username, filename)


def start_temporary_session_cleanup():
    """每个服务进程启动一个守护线程，空闲时也会清理到期数据。"""
    global _cleanup_pid
    with _cleanup_lock:
        pid = os.getpid()
        if _cleanup_pid == pid:
            return
        _cleanup_pid = pid

        def worker():
            next_orphan_scan = 0
            while True:
                try:
                    now = time.monotonic()
                    scan_orphans = now >= next_orphan_scan
                    cleanup_expired_sessions(scan_orphans=scan_orphans)
                    if scan_orphans:
                        # 和链接签发分开提交，避免清理范围与其他设备的写入互相等待。
                        with get_db() as conn:
                            conn.execute('DELETE FROM wakeup_links WHERE expires_at <= ?', (int(time.time()),))
                        next_orphan_scan = now + 300
                except Exception:
                    # 临时数据库故障时，下轮继续；鉴权入口仍会检查到期时间。
                    pass
                time.sleep(15)

        threading.Thread(target=worker, name='temporary-session-cleanup', daemon=True).start()
