"""网页管理员免密凭证，随当前设备的具体登录失效。"""
import hashlib
import json
import re
import time

from flask import after_this_request, current_app, request
from itsdangerous import BadSignature, TimestampSigner

from database import get_db
from services.temporary_session_service import current_temporary_session
from services.user_service import get_device_id, get_user_by_device


_MAX_AGE = 365 * 86400
_COOKIE = 'urp_admin_login'
_COOKIE_OPTIONS = dict(path='/api/admin', secure=True, httponly=True, samesite='Strict')


# 仅迁移网页生成的随机 UUID，排除历史 IP/UA 指纹及小程序设备标识。
_WEB_DEVICE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', re.I)


def _fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts).encode('utf-8')).hexdigest()


def prepare_admin_upgrade(conn, username):
    """只在启用时记录当前管理员的旧登录，重启及多进程启动均不再发放。"""
    insert = 'INSERT OR IGNORE INTO admin_login_upgrades (fingerprint) VALUES (?)'
    if not conn.execute(insert, (_fingerprint('initialized', username),)).rowcount:
        return
    rows = conn.execute(
        '''SELECT device_id, username, bind_time AS generation, 0 AS temporary
           FROM users WHERE username = ?
           UNION ALL
           SELECT device_id, username, session_id AS generation, 1 AS temporary
           FROM temporary_sessions WHERE username = ? AND expires_at > ?''',
        (username, username, int(time.time())),
    ).fetchall()
    for row in rows:
        device = row['device_id']
        if row['username'] == username and _WEB_DEVICE.fullmatch(device):
            fingerprint = _fingerprint(device, username, bool(row['temporary']), row['generation'])
            conn.execute(insert, (fingerprint,))


def _login_fingerprint(device_id):
    """只在服务端计算，不把设备标识、学号或密钥写入 Cookie。"""
    username = current_app.config.get('ADMIN_USERNAME')
    if not username or not device_id or not current_app.secret_key:
        return None
    user = get_user_by_device(device_id)
    if not user or user['username'] != username or user['device_id'] != device_id:
        return None
    temporary = current_temporary_session(username)
    if user.get('temporary'):
        if not temporary or temporary['expires_at'] <= time.time():
            return None
        generation = temporary['session_id']
    else:
        generation = user.get('bind_time')
    if not generation:
        return None
    # 每次绑定或临时登录都有独立的签名上下文，旧凭证不能随相同学号重新生效。
    return _fingerprint(device_id, username, bool(temporary), generation)


def _signer(fingerprint):
    return TimestampSigner(current_app.secret_key, salt='admin-login-v1:' + fingerprint,
                           key_derivation='hmac', digest_method=hashlib.sha256)


def clear_admin_login(response):
    response.delete_cookie(_COOKIE, **_COOKIE_OPTIONS)
    return response


def set_admin_login(response, device_id, username, *, offline):
    if username != current_app.config.get('ADMIN_USERNAME'):
        return response
    if offline:
        return clear_admin_login(response)
    fingerprint = _login_fingerprint(device_id)
    if not fingerprint:
        return clear_admin_login(response)
    return _issue_cookie(response, fingerprint)


def _issue_cookie(response, fingerprint):
    temporary = current_temporary_session()
    max_age = max(0, temporary['expires_at'] - int(time.time())) if temporary else _MAX_AGE
    proof = _signer(fingerprint).sign(b'admin').decode('ascii')
    response.set_cookie(_COOKIE, proof, max_age=max_age, **_COOKIE_OPTIONS)
    return response


def has_admin_login():
    proof = request.cookies.get(_COOKIE, '')
    device_id = get_device_id()
    upgrade = (not proof and request.endpoint == 'admin_bp.admin_auth'
               and request.method == 'GET' and _WEB_DEVICE.fullmatch(device_id or ''))
    if not upgrade and (not proof or not proof.isascii()):
        return False
    fingerprint = _login_fingerprint(device_id)
    if not fingerprint:
        return False
    if upgrade:
        # 仅登录检查可以兑换。原子删除保证并发请求中至多一个浏览器拿到凭证。
        with get_db() as conn:
            claimed = conn.execute('DELETE FROM admin_login_upgrades WHERE fingerprint = ?',
                                   (fingerprint,)).rowcount
        if claimed != 1:
            return False
        after_this_request(lambda response: _issue_cookie(response, fingerprint))
        return True
    try:
        return _signer(fingerprint).unsign(proof, max_age=_MAX_AGE) == b'admin'
    except BadSignature:
        return False
