"""出成绩邮件提醒 API 路由与一键退订入口。

前后端契约：
- GET  /api/grade-alerts           -> {ok, state, masked_email, can_disable, last_checked_at, include_scores, message}
- POST /api/grade-alerts/send-code -> {email} -> {ok, message}
- POST /api/grade-alerts/enable    -> {email, code, consent, include_scores} -> {ok, message}
- POST /api/grade-alerts/disable   -> {} -> {ok, message}
- GET/POST /api/grade-alerts/unsubscribe -> 随机令牌退订确认与执行
"""
from html import escape
from urllib.parse import urlparse

from flask import Blueprint, Response, current_app, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from services.grade_alert_service import (
    GradeAlertError,
    lookup_unsubscribe_token,
    disable_grade_alert,
    enable_grade_alert,
    get_alert_status,
    send_verification_code,
    unsubscribe_by_token,
)
from services.user_service import get_device_id, get_user_by_device

grade_alert_bp = Blueprint('grade_alert', __name__)
_MAX_JSON_BYTES = 4096


@grade_alert_bp.after_request
def _no_store(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def _check_csrf_same_origin():
    """沿用站内 X-Device-ID + JSON 认证，同时拦截跨站 Origin/Referer 与跨站表单。"""
    sec_fetch_site = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
    if sec_fetch_site == 'cross-site':
        raise GradeAlertError('跨站请求被拒绝。', status=403, code='CSRF_REJECTED')

    expected_host = (request.host or '').strip().lower()
    origin = (request.headers.get('Origin') or '').strip()
    if origin:
        parsed = urlparse(origin)
        if parsed.scheme not in ('http', 'https') or (parsed.netloc or '').lower() != expected_host:
            raise GradeAlertError('跨站请求来源校验失败。', status=403, code='CSRF_REJECTED')
    else:
        referer = (request.headers.get('Referer') or '').strip()
        if referer:
            parsed = urlparse(referer)
            if parsed.scheme not in ('http', 'https') or (parsed.netloc or '').lower() != expected_host:
                raise GradeAlertError('请求来源校验失败。', status=403, code='CSRF_REJECTED')


def _read_json_body(*, allow_empty=False):
    if not request.is_json:
        if allow_empty and (request.content_length in (None, 0)):
            return {}
        raise GradeAlertError('请求必须使用 application/json 格式。', status=415, code='INVALID_CONTENT_TYPE')
    if request.content_length is not None and request.content_length > _MAX_JSON_BYTES:
        raise GradeAlertError('请求体过大。', status=400, code='PAYLOAD_TOO_LARGE')
    try:
        raw = request.get_data(cache=True)
    except RequestEntityTooLarge as exc:
        raise GradeAlertError('请求体过大。', status=400, code='PAYLOAD_TOO_LARGE') from exc
    if len(raw) > _MAX_JSON_BYTES:
        raise GradeAlertError('请求体过大。', status=400, code='PAYLOAD_TOO_LARGE')
    if not raw.strip() and allow_empty:
        return {}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise GradeAlertError('请求体必须为 JSON 对象。', status=400, code='INVALID_JSON')
    return data


def _current_web_user():
    device_id = get_device_id()
    if not device_id:
        return None
    return get_user_by_device(device_id)


def _error_response(exc):
    response = jsonify({'ok': False, 'message': str(exc), 'code': exc.code})
    if exc.retry_after is not None:
        response.headers['Retry-After'] = str(exc.retry_after)
    return response, exc.status


@grade_alert_bp.get('/api/grade-alerts')
def api_grade_alerts_status():
    try:
        user = _current_web_user()
        return jsonify(get_alert_status(user))
    except GradeAlertError as exc:
        return _error_response(exc)
    except Exception:
        current_app.logger.exception('读取出成绩提醒状态失败')
        return jsonify({
            'ok': False,
            'state': 'unavailable',
            'masked_email': '',
            'can_disable': False,
            'last_checked_at': None,
            'include_scores': False,
            'message': '读取提醒状态失败，请稍后重试。',
        }), 500


@grade_alert_bp.post('/api/grade-alerts/send-code')
def api_grade_alerts_send_code():
    try:
        _check_csrf_same_origin()
        body = _read_json_body()
        user = _current_web_user()
        result = send_verification_code(user, body.get('email'))
        return jsonify(result)
    except GradeAlertError as exc:
        return _error_response(exc)
    except Exception:
        current_app.logger.exception('发送出成绩提醒验证码失败')
        return jsonify({'ok': False, 'message': '发送验证码失败，请稍后重试。'}), 500


@grade_alert_bp.post('/api/grade-alerts/enable')
def api_grade_alerts_enable():
    try:
        _check_csrf_same_origin()
        body = _read_json_body()
        user = _current_web_user()
        include_scores = body.get('include_scores', False)
        result = enable_grade_alert(
            user,
            email=body.get('email'),
            code=body.get('code', ''),
            consent=body.get('consent', False),
            include_scores=include_scores,
        )
        return jsonify(result)
    except GradeAlertError as exc:
        return _error_response(exc)
    except Exception:
        current_app.logger.exception('开启或换绑出成绩提醒失败')
        return jsonify({'ok': False, 'message': '开启提醒失败，请稍后重试。'}), 500


@grade_alert_bp.post('/api/grade-alerts/disable')
def api_grade_alerts_disable():
    try:
        _check_csrf_same_origin()
        _read_json_body(allow_empty=True)
        user = _current_web_user()
        result = disable_grade_alert(user)
        return jsonify(result)
    except GradeAlertError as exc:
        return _error_response(exc)
    except Exception:
        current_app.logger.exception('关闭出成绩提醒失败')
        return jsonify({'ok': False, 'message': '关闭提醒失败，请稍后重试。'}), 500


def _render_unsubscribe_html(title, body_html, status=200):
    html = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{escape(title)}</title>'
        '<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:460px;margin:64px auto;padding:0 20px;color:#1f2937;line-height:1.6}'
        'button{background:#111827;color:#fff;border:0;border-radius:8px;padding:10px 18px;font-size:15px;cursor:pointer}'
        'p{color:#4b5563}</style></head><body>'
        f'<h2>{escape(title)}</h2>{body_html}</body></html>'
    )
    return Response(html, status=status, mimetype='text/html; charset=utf-8')


@grade_alert_bp.get('/api/grade-alerts/unsubscribe')
def api_grade_alerts_unsubscribe_confirm():
    """GET 仅展示退订确认页，避免邮件客户端预抓取误触发退订。"""
    token = (request.args.get('token') or '').strip()
    parsed = lookup_unsubscribe_token(token)
    if not parsed:
        return _render_unsubscribe_html(
            '退订链接无效',
            '<p>该退订链接无效或已过期。您可登录 URP 教务助手在成绩页直接关闭出成绩邮件提醒。</p>',
            status=400,
        )
    escaped = escape(token, quote=True)
    return _render_unsubscribe_html(
        '确认退订出成绩邮件提醒',
        '<p>点击下方按钮后，系统将立即停止向您的邮箱发送出成绩提醒邮件。</p>'
        f'<form method="post" action="/api/grade-alerts/unsubscribe">'
        f'<input type="hidden" name="token" value="{escaped}">'
        '<button type="submit">确认退订</button></form>',
        status=200,
    )


@grade_alert_bp.post('/api/grade-alerts/unsubscribe')
def api_grade_alerts_unsubscribe_execute():
    """执行退订：兼容确认页表单、JSON 及 RFC 8058 List-Unsubscribe-Post 一键退订。"""
    token = (request.args.get('token') or '').strip()
    if not token and request.is_json:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            token = str(payload.get('token') or '').strip()
    if not token:
        token = (request.form.get('token') or '').strip()

    ok, message = unsubscribe_by_token(token)
    accept = (request.headers.get('Accept') or '').lower()
    if 'application/json' in accept or request.is_json:
        return jsonify({'ok': ok, 'message': message}), (200 if ok else 400)
    return _render_unsubscribe_html(
        '退订成功' if ok else '退订失败',
        f'<p>{escape(message)}</p>',
        status=(200 if ok else 400),
    )
