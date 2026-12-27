"""向 WakeUp 导出选定的课程和考试。公开页仅凭一次性链接读取对应安排。"""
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
from services.urp_service import get_exams, get_schedule_period_times, is_calendar_cache_stale, read_raw_schedule
from services.user_service import get_user_by_device
from services.wakeup_schedule import build_wakeup_exam_rows, build_wakeup_rows, wakeup_csv

wakeup_bp = Blueprint('wakeup', __name__)
LINK_LIFETIME = 300
EXPORT_SCOPES = ('courses', 'exams', 'all')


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


def _schedule(user, scope):
    # 两份缓存独立更新。只读取用户选中的数据，沿用临时会话目录隔离规则。
    config = get_config()
    username = user['username']
    courses, exams, skipped = [], [], 0
    notices = []
    if scope in ('courses', 'all'):
        try:
            courses = build_wakeup_rows(read_raw_schedule(username, config))
        except (OSError, ValueError):
            pass
        if not courses:
            notices.append('暂无本学期可导出的课程，请先更新课表。')
    if scope in ('exams', 'all'):
        if is_calendar_cache_stale(username, 'exams', config):
            notices.append('考试缓存已过期，请更新考试安排。')
        else:
            exams, skipped = build_wakeup_exam_rows(get_exams(username), get_schedule_period_times(username))
            if skipped:
                notices.append(f'{skipped} 场考试时间不完整或不在上课时段，未导出。请在考试安排中核对。')
            elif not exams:
                notices.append('暂无本学期考试，请先更新考试安排。')

    rows = courses + exams
    info = {'course_count': len(courses), 'exam_count': len(exams),
            'skipped_exams': skipped, 'notice': ''.join(notices)}
    temporary = current_temporary_session(username)
    version = temporary['session_id'] if temporary else user.get('bind_time')
    snapshot = [username, bool(temporary), version, schedule_semester_key(config), rows]
    # 旧链接只授权课程，保留其快照格式；新范围也绑定到签发时的选择。
    if scope != 'courses':
        snapshot.append(scope)
    return rows, _digest(json.dumps(snapshot, ensure_ascii=False, sort_keys=True)), info


@wakeup_bp.get('/api/schedule/wakeup.csv')
@wakeup_bp.post('/api/schedule/wakeup/link')
@require_binding(auth_error=True)
def export_schedule(user):
    # 已打开的页面可能仍属于换绑前的账号。
    if request.headers.get('X-Export-Account') != user['username']:
        return jsonify(success=False, message='账号已切换，请刷新日程表后再导出。'), 409
    scope = request.headers.get('X-WakeUp-Scope', 'courses')
    if scope not in EXPORT_SCOPES:
        return jsonify(success=False, message='请选择有效的导出内容。'), 400
    rows, snapshot, info = _schedule(user, scope)
    if not rows:
        return jsonify(success=False, message=info['notice']), 409
    now = int(time.time())
    expires = min(now + LINK_LIFETIME, user.get('expires_at', now + LINK_LIFETIME))
    if expires <= now:
        return jsonify(success=False, message='登录已过期，请重新登录后再导出。'), 401
    if request.method != 'POST':
        return Response(wakeup_csv(rows), content_type='text/csv; charset=utf-8',
                        headers={
                            'Content-Disposition': 'attachment; filename="WakeUp.csv"',
                            'X-WakeUp-Course-Count': str(info['course_count']),
                            'X-WakeUp-Exam-Count': str(info['exam_count']),
                            'X-WakeUp-Skipped-Exams': str(info['skipped_exams']),
                        })

    token = secrets.token_urlsafe(32)
    with get_db() as conn:
        # 每次重新生成都替换本设备的旧授权，适用于多进程、SQLite 和 MySQL。
        conn.execute('''INSERT OR REPLACE INTO wakeup_links
            (device_id, token_hash, snapshot_hash, expires_at, export_scope) VALUES (?, ?, ?, ?, ?)''',
            (user['device_id'], _digest(token), snapshot, expires, scope))
    return jsonify(success=True, data={
        'path': url_for('wakeup.landing') + '#' + token,
        'expires_in': expires - now, 'count': len(rows), **info,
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
        record = conn.execute('''SELECT device_id, snapshot_hash, expires_at, export_scope FROM wakeup_links
            WHERE token_hash = ?''', (digest,)).fetchone()
        if not record:
            return None
        # 仅删除成功的请求可继续。条件中使用本次摘要，旧请求不能撤掉新链接。
        if conn.execute('DELETE FROM wakeup_links WHERE token_hash = ?', (digest,)).rowcount != 1:
            return None
    if record['expires_at'] <= time.time() or record['export_scope'] not in EXPORT_SCOPES:
        return None
    user = get_user_by_device(record['device_id'])
    if not user:
        return None
    rows, snapshot, _ = _schedule(user, record['export_scope'])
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
