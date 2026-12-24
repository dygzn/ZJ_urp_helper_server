"""
认证装饰器
"""
from functools import wraps
from urp.login import URPSessionExpiredError
import hmac
from services.admin_session_service import has_admin_login
from services.member_service import membership_status
from flask import request, jsonify
from database import get_db
from services.config_service import get_admin_key, get_config, get_current_urp_url
from services.user_service import get_device_id, get_user_by_device
from services.urp_service import check_login_status, invalidate_login_cache, mark_login_verified
from services.wechat_auth_service import get_wechat_request_session


def _expired_login_response(user, details=None):
    if isinstance(details, dict) and details.get('retryable'):
        return jsonify(success=False, retryable=True, message=details['message'])
    message = ('登录已失效，请重新输入学号和密码。'
               if user.get('temporary') else '登录已失效，请重新绑定')
    if not user.get('temporary') and isinstance(details, dict) and details.get('message'):
        message = details['message']
    return jsonify({'success': False, 'message': message})


def _run_with_urp_session(user, urp_url, action):
    username = user['username']
    password = user['password']
    is_logged_in, login_details = check_login_status(
        username,
        password,
        {},
        url=urp_url,
    )
    urp_url = getattr(login_details, 'url', None) or get_current_urp_url()
    probe_uncertain = bool(
        not is_logged_in
        and user.get('temporary')
        and isinstance(login_details, dict)
        and login_details.get('probe_uncertain')
    )
    if not is_logged_in and not probe_uncertain:
        return _expired_login_response(user, login_details)

    try:
        result = action()
        if probe_uncertain:
            mark_login_verified(username, urp_url)
        return result
    except URPSessionExpiredError as error:
        if not hasattr(error, 'cookie_version'):
            invalidate_login_cache(username, urp_url)
        if user.get('temporary'):
            return _expired_login_response(user)
        is_logged_in, login_details = check_login_status(
            username,
            password,
            {},
            url=urp_url,
        )
        if not is_logged_in:
            return _expired_login_response(user, login_details)
        urp_url = getattr(login_details, 'url', None) or get_current_urp_url()
        try:
            return action()
        except URPSessionExpiredError as error:
            if not hasattr(error, 'cookie_version'):
                invalidate_login_cache(username, urp_url)
            return _expired_login_response(user)

def require_admin(f):
    """管理员权限装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        admin_key = request.headers.get('X-Admin-Key', '')
        expected_key = get_admin_key()
        if 'X-Admin-Key' in request.headers:
            authorized = expected_key and hmac.compare_digest(
                admin_key.encode('utf-8'), expected_key.encode('utf-8')
            )
        else:
            authorized = expected_key and has_admin_login()
        if not authorized:
            response = jsonify(success=False, message='管理员身份验证失败')
            response.headers['X-Admin-Auth'] = 'denied'
            response.cache_control.no_store = True
            return response, 403
        return f(*args, **kwargs)
    return decorated_function


def require_wechat_session(f):
    """校验小程序自定义登录态，允许未绑定教务账号进入绑定接口。"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wechat_session = get_wechat_request_session()
        if not wechat_session:
            return jsonify({
                'success': False,
                'message': '微信登录已失效，请重新登录',
                'code': 'WECHAT_SESSION_REQUIRED',
            }), 401
        return f(wechat_session=wechat_session, *args, **kwargs)

    return decorated_function


def require_login(f):
    """用户登录状态检查装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        device_id = get_device_id()
        user = get_user_by_device(device_id)

        if not user:
            return jsonify({
                'success': False,
                'code': 'AUTH_EXPIRED',
                'requires_relogin': True,
                'message': '未绑定账号',
            })

        urp_url = get_current_urp_url()
        return _run_with_urp_session(
            user,
            urp_url,
            lambda: f(user=user, *args, **kwargs),
        )

    return decorated_function


def require_binding(f=None, *, auth_error=False):
    """账号绑定检查装饰器（不验证 URP 登录状态）。"""
    def decorator(handler):
        @wraps(handler)
        def decorated_function(*args, **kwargs):
            user = get_user_by_device(get_device_id())
            if not user:
                if auth_error:
                    return jsonify(success=False, code='AUTH_EXPIRED', requires_relogin=True,
                                   message='请先登录教务账号。', data=None), 401
                return jsonify({
                    'success': False,
                    'code': 'AUTH_EXPIRED',
                    'requires_relogin': True,
                    'message': '请先绑定账号后使用此功能',
                })
            return handler(user=user, *args, **kwargs)
        return decorated_function
    return decorator if f is None else decorator(f)


def require_member(level='basic'):
    """会员权限装饰器，level: 'basic' 或 'advanced'"""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            device_id = get_device_id()
            user = get_user_by_device(device_id)
            if not user:
                return jsonify({
                    'success': False,
                    'code': 'AUTH_EXPIRED',
                    'requires_relogin': True,
                    'message': '请先绑定账号后使用此功能',
                })
            allowed, error = _check_member_access(user['username'], level)
            if not allowed:
                return jsonify(error)
            return f(user=user, *args, **kwargs)
        return decorated_function
    return decorator


def _check_member_access(username, level):
    with get_db() as conn:
        row = conn.execute(
            'SELECT member_type, expire_time FROM memberships WHERE username = ?',
            (username,)
        ).fetchone()

    if not row:
        level_name = '基础会员' if level == 'basic' else '支持版'
        return False, {'success': False, 'message': f'此功能需要{level_name}，请前往会员购买页面开通', 'require_member': level}

    member_type = row['member_type']
    status = membership_status(row)
    if status['invalid_expiry']:
        return False, {'success': False, 'message': '会员到期时间异常，请联系管理员核对'}
    if not status['is_member']:
        return False, {'success': False, 'message': '您的会员已过期，请前往会员购买页面续费', 'require_member': level}

    if level == 'advanced' and member_type != 'advanced':
        return False, {'success': False, 'message': '此功能需要支持版，请前往会员购买页面升级', 'require_member': level}

    return True, None


def require_grade_login(level='basic'):
    """成绩查询权限：可由后台配置是否需要会员，同时始终检查教务登录状态。"""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            device_id = get_device_id()
            user = get_user_by_device(device_id)
            if not user:
                return jsonify({
                    'success': False,
                    'code': 'AUTH_EXPIRED',
                    'requires_relogin': True,
                    'message': '请先绑定账号后使用此功能',
                })

            username = user['username']
            urp_url = get_current_urp_url()
            config = get_config()
            if config.get('grades_require_member', True):
                ok, error = _check_member_access(username, level)
                if not ok:
                    return jsonify(error)

            from services.grade_recovery import run_grade_query
            return run_grade_query(
                user, urp_url, lambda: f(user=user, *args, **kwargs),
                check_login_status, _expired_login_response,
            )

        return decorated_function
    return decorator

def require_member_login(level='basic'):
    """会员权限 + URP 登录状态检查装饰器，level: 'basic' 或 'advanced'"""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            device_id = get_device_id()
            user = get_user_by_device(device_id)
            if not user:
                return jsonify({
                    'success': False,
                    'code': 'AUTH_EXPIRED',
                    'requires_relogin': True,
                    'message': '请先绑定账号后使用此功能',
                })

            username = user['username']
            urp_url = get_current_urp_url()
            ok, error = _check_member_access(username, level)
            if not ok:
                return jsonify(error)

            return _run_with_urp_session(
                user,
                urp_url,
                lambda: f(user=user, *args, **kwargs),
            )

        return decorated_function
    return decorator
