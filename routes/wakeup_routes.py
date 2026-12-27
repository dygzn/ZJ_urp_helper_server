"""用户主动把本学期课程交给 WakeUp。公开页仅凭一次性链接读取对应课表。"""
import hashlib
import json
import re
import secrets
import time

from flask import Blueprint, Response, jsonify, render_template, request, url_for

from auth import require_binding
from database import get_db
from services.config_service import get_config
from services.personal_schedule_service import schedule_semester_key
from services.temporary_session_service import current_temporary_session
from services.urp_service import read_raw_schedule
from services.user_service import get_user_by_device
from services.wakeup_schedule import build_wakeup_rows, wakeup_csv

wakeup_bp = Blueprint('wakeup', __name__)
LINK_LIFETIME = 300


@wakeup_bp.after_request
def _private_response(response):
    response.headers.update({
        'Cache-Control': 'private, no-store',
        'Referrer-Policy': 'no-referrer',
        'X-Robots-Tag': 'noindex, nofollow, noarchive',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
                                   "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    })
    return response


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _schedule(user):
    # 只读课表文件，不触发教务登录。重读时仍使用原有的临时会话目录隔离规则。
    config = get_config()
    try:
        schedule = read_raw_schedule(user['username'], config)
    except (OSError, ValueError):
        return [], None
    rows = build_wakeup_rows(schedule)
    temporary = current_temporary_session(user['username'])
    version = temporary['session_id'] if temporary else user.get('bind_time')
    snapshot = [user['username'], bool(temporary), version, schedule_semester_key(config), rows]
    return rows, _digest(json.dumps(snapshot, ensure_ascii=False, sort_keys=True))


@wakeup_bp.get('/api/schedule/wakeup.csv')
@wakeup_bp.post('/api/schedule/wakeup/link')
@require_binding(auth_error=True)
def export_schedule(user):
    # 已打开的页面可能仍属于换绑前的账号。
    if request.headers.get('X-Export-Account') != user['username']:
        return jsonify(success=False, message='账号已切换，请刷新日程表后再导出。'), 409
    rows, snapshot = _schedule(user)
    if not rows:
        return jsonify(success=False, message='暂无本学期可导出的课程，请先更新课表。'), 409
    if request.method != 'POST':
        return Response(wakeup_csv(rows), content_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="WakeUp.csv"'})

    now = int(time.time())
    expires = min(now + LINK_LIFETIME, user.get('expires_at', now + LINK_LIFETIME))
    if expires <= now:
        return jsonify(success=False, message='登录已过期，请重新登录后再导出。'), 401
    token = secrets.token_urlsafe(32)
    with get_db() as conn:
        # 每次重新生成都替换本设备的旧授权，适用于多进程、SQLite 和 MySQL。
        conn.execute('''INSERT OR REPLACE INTO wakeup_links
            (device_id, token_hash, snapshot_hash, expires_at) VALUES (?, ?, ?, ?)''',
            (user['device_id'], _digest(token), snapshot, expires))
    return jsonify(success=True, data={
        'path': url_for('wakeup.landing') + '#' + token,
        'expires_in': expires - now, 'count': len(rows),
    })


@wakeup_bp.get('/wakeup')
def landing():
    # URL 片段不随 HTTP 请求发送。预览、预取或打开页面均不会消耗链接。
    return render_template('wakeup.html', landing=True)


def _consume(token):
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return None
    digest = _digest(token)
    with get_db() as conn:
        record = conn.execute('''SELECT device_id, snapshot_hash, expires_at FROM wakeup_links
            WHERE token_hash = ?''', (digest,)).fetchone()
        if not record:
            return None
        # 仅删除成功的请求可继续。条件中使用本次摘要，旧请求不能撤掉新链接。
        if conn.execute('DELETE FROM wakeup_links WHERE token_hash = ?', (digest,)).rowcount != 1:
            return None
    if record['expires_at'] <= time.time():
        return None
    user = get_user_by_device(record['device_id'])
    if not user:
        return None
    rows, snapshot = _schedule(user)
    if snapshot != record['snapshot_hash'] or record['expires_at'] <= time.time():
        return None
    return rows


@wakeup_bp.post('/wakeup/xkAction.do')
def show_schedule():
    # WebView 没有网站的设备绑定。只接受确认表单中的一次性凭证，不读 URL 或 Cookie。
    if request.mimetype != 'application/x-www-form-urlencoded' or not 0 < (request.content_length or 0) <= 128:
        return render_template('wakeup.html', invalid=True), 400
    rows = _consume(request.form.get('ticket', ''))
    if not rows:
        return render_template('wakeup.html', invalid=True), 410
    return render_template('wakeup.html', rows=rows)
