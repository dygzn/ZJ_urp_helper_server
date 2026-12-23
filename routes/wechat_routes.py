"""微信小程序登录、独立绑定及专用数据接口。"""
import re
from flask import Blueprint, jsonify, request, current_app
from auth import require_wechat_session, require_admin
from database import get_db
from services.urp_service import AllLoginRoutesUnavailable, OFFLINE_LOGIN_MESSAGE, urp_login
from services.credential_service import CredentialCipher, CredentialError
from services.user_service import SavedCredentialMismatch
from services.wechat_auth_service import WechatAuthError, code_to_session, create_session
from services.wechat_account_service import get_account, bind_account, unbind_account, BindingConflict
from services.wechat_access import require_wechat_account
from services import urp_service as urp
from services.ad_config_service import get_ad_config
from services.member_service import membership_status
from services.ad_service import EVENT_COLUMNS, record_ad_event
from services.config_service import get_current_urp_url
from services.login_rate_limit_service import begin_login_attempt, login_limit_response
from services.grade_recovery import run_wechat_grade_recovery
from urp.login import LOGIN_CREDENTIALS_ERROR
from urp.query import GradeEvaluationRequiredError

wechat_bp = Blueprint('wechat', __name__)


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def membership_summary(username):
    if not username:
        return membership_status(None)
    with get_db() as conn:
        row = conn.execute(
            'SELECT member_type, expire_time FROM memberships WHERE username = ?',
            (username,),
        ).fetchone()
    return membership_status(row)


@wechat_bp.post('/api/wechat/session')
def create_wechat_session():
    code = body().get('code')
    if not isinstance(code, str) or not code.strip():
        return jsonify(success=False, message='缺少微信登录凭证'), 400
    try:
        identity = code_to_session(code)
        token = create_session(identity['openid'])
        account = get_account(identity['openid'])
        result = dict(success=True, token=token, bound=bool(account))
        if account:
            result['username'] = account['username']
        return jsonify(result)
    except WechatAuthError as exc:
        return jsonify(success=False, message=str(exc)), 400
    except Exception:
        current_app.logger.exception('微信登录失败')
        return jsonify(success=False, message='微信登录失败，请稍后重试'), 500


@wechat_bp.get('/api/wechat/account')
@require_wechat_session
def account_status(wechat_session):
    account = get_account(wechat_session['openid'])
    username = account['username'] if account else ''
    return jsonify(success=True, bound=bool(account), username=username, membership=membership_summary(username))


@wechat_bp.post('/api/wechat/bind')
@require_wechat_session
def bind_wechat_account(wechat_session):
    data = body()
    username, password = data.get('username', ''), data.get('password', '')
    if not isinstance(username, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', username.strip()):
        return jsonify(success=False, message='请输入有效学号'), 400
    username = username.strip()
    if not isinstance(password, str) or not password or len(password) > 256:
        return jsonify(success=False, message='请输入教务密码'), 400
    try:
        CredentialCipher().validate_configuration()
    except CredentialError:
        current_app.logger.exception('微信教务账号绑定的密码加密配置不可用')
        # 与网页端一致，预期的绑定失败使用业务 JSON，不触发维护页。
        return jsonify(
            success=False, code='ACCOUNT_STORAGE_UNAVAILABLE',
            message='当前无法保存教务账号，请联系管理员稍后再试。',
        )
    existing = get_account(wechat_session['openid'])
    if existing and existing['username'] != username:
        return jsonify(success=False, message='请先解绑当前学号'), 409
    attempt = begin_login_attempt(username)
    if attempt.retry_after:
        return login_limit_response(attempt)
    success, message, _ = urp_login(username, password)
    offline = not success and isinstance(message, AllLoginRoutesUnavailable)
    if not success and not offline:
        attempt.finish(False, message)
        return jsonify(success=False, message=message or '教务验证失败'), 400
    try:
        bind_account(wechat_session['openid'], username, password, verify_saved=offline)
    except SavedCredentialMismatch:
        attempt.finish(False, LOGIN_CREDENTIALS_ERROR)
        return jsonify(success=False, message=LOGIN_CREDENTIALS_ERROR), 400
    except BindingConflict as exc:
        attempt.finish(False, str(exc))
        return jsonify(success=False, message=str(exc)), 409
    attempt.finish(True, message)
    request.environ['urp.wechat_username'] = username
    result = {'success': True, 'bound': True, 'username': username, 'message': '学号绑定成功'}
    if offline:
        result.update(offline=True, message=OFFLINE_LOGIN_MESSAGE)
    return jsonify(result)


@wechat_bp.delete('/api/wechat/binding')
@require_wechat_session
def unbind_wechat_account(wechat_session):
    unbind_account(wechat_session['openid'])
    return jsonify(success=True, bound=False, message='已解绑学号')


@wechat_bp.get('/api/wechat/urgent_event')
@require_wechat_account()
def urgent_event(account):
    return jsonify(success=True, event=urp.get_urgent_event(account['username']))


def wechat_schedule_data(username, week=None):
    """同一次响应返回课程、考试和各自的学期缓存标记。"""
    config = urp.get_config()
    data = urp.get_schedule(username, week, config, copy_schedule=False)
    data['cache_stale'] = urp.is_calendar_cache_stale(username, 'schedule', config)
    data['exams'] = [exam for exam in urp.get_exams(username)
                     if week is None or str(exam.get('week')) == str(week)]
    data['exams_cache_stale'] = urp.is_calendar_cache_stale(username, 'exams', config)
    return data


@wechat_bp.get('/api/wechat/schedule')
@require_wechat_account()
def schedule(account):
    week = request.args.get('week', type=int)
    if 'week' in request.args and (week is None or not 1 <= week <= 60):
        return jsonify(success=False, message='周次必须在 1 至 60 之间'), 400
    return jsonify(success=True, data=wechat_schedule_data(account['username'], week))


@wechat_bp.post('/api/wechat/update_schedule')
@require_wechat_account(login=True)
def update_schedule(account):
    from urp import URP_query
    query = URP_query(get_current_urp_url(), account['username'])
    query.schedule_cx()
    return jsonify(success=True, data=wechat_schedule_data(account['username']), message='课表已更新')


@wechat_bp.post('/api/wechat/refresh_events')
@require_wechat_account(login=True)
def refresh_events(account):
    from urp import URP_query
    query = URP_query(get_current_urp_url(), account['username'])
    query.schedule_cx()
    query.exam_cx()
    return jsonify(success=True, event=urp.get_urgent_event(account['username']))


@wechat_bp.get('/api/wechat/exams')
@require_wechat_account()
def exams(account):
    return _exam_response(account['username'])


def _exam_response(username, message=''):
    stale = urp.is_calendar_cache_stale(username, 'exams')
    return jsonify(success=True, exams=[] if stale else urp.get_exams(username),
                   cache_stale=stale, message='学期已变更，请更新考试安排' if stale else message)


@wechat_bp.post('/api/wechat/update_exams')
@require_wechat_account(login=True)
def update_exams(account):
    from urp import URP_query
    query = URP_query(get_current_urp_url(), account['username'])
    query.exam_cx()
    return _exam_response(account['username'], '考试安排已更新')


@wechat_bp.get('/api/wechat/historical_schedule')
@require_wechat_account(login=True)
def historical_schedule(account):
    from urp import URP_query
    semester = request.args.get('semester', '').strip()
    if len(semester) > 100:
        return jsonify(success=False, message='请选择学期'), 400
    query = URP_query(get_current_urp_url(), account['username'])
    return jsonify(success=True, data=query.historical_schedule_cx(semester))


@wechat_bp.get('/api/wechat/semesters')
@require_wechat_account(login=True)
def semesters(account):
    try:
        result, error_response = run_wechat_grade_recovery(
            account,
            lambda: urp.get_semesters(account['username']),
            check_login=urp.check_login_status,
        )
        if error_response is not None:
            return error_response
    except GradeEvaluationRequiredError as error:
        return jsonify(success=False, code=error.code, message=str(error)), 409
    except Exception:
        current_app.logger.exception('微信学期查询失败')
        return jsonify(success=False, message='教务查询失败，请稍后重试'), 502
    return jsonify(success=True, semesters=result)


@wechat_bp.get('/api/wechat/grades/<kind>')
@require_wechat_account(login=True, grades=True)
def grades(account, kind):
    username = account['username']
    if kind == 'by_semester':
        semester = request.args.get('semester', '').strip()
        if not semester:
            return jsonify(success=False, message='请选择学期'), 400
        fetch = lambda: {'grades': urp.get_grades_by_semester(username, semester)}
    elif kind == 'exam_scores':
        term, exam = request.args.get('jxzxjh', ''), request.args.get('ksbh', '')
        if not term or not exam:
            return jsonify(success=False, message='请选择考试'), 400
        fetch = lambda: {'grades': urp.get_exam_scores(username, term, exam)}
    elif kind == 'current':
        fetch = lambda: {'grades': urp.get_current_semester_grades(username)}
    elif kind == 'latest_summary':
        fetch = lambda: urp.get_latest_semester_grade_summary(username)
    elif kind == 'semesters':
        fetch = lambda: {'semesters': urp.get_semesters(username)}
    elif kind == 'failed':
        fetch = lambda: urp.get_failed_grades(username)
    elif kind == 'gpa':
        fetch = lambda: {'gpa': urp.get_gpa(username)}
    elif kind == 'exam_sessions':
        fetch = lambda: urp.get_exam_sessions(username)
    else:
        return jsonify(success=False, message='查询类型不存在'), 404
    try:
        result, error_response = run_wechat_grade_recovery(
            account,
            fetch,
            check_login=urp.check_login_status,
        )
        if error_response is not None:
            return error_response
    except GradeEvaluationRequiredError as error:
        return jsonify(success=False, code=error.code, message=str(error)), 409
    except Exception:
        current_app.logger.exception('微信成绩查询失败')
        return jsonify(success=False, message='教务查询失败，请稍后重试'), 502
    try:
        from services.grade_alert_service import record_active_grade_observation
        if kind == 'current':
            record_active_grade_observation(username, result.get('grades'), source='current')
        elif kind == 'by_semester':
            record_active_grade_observation(
                username, result.get('grades'), semester=request.args.get('semester', '').strip(), source='passed',
            )
        elif kind == 'latest_summary':
            combined = list(result.get('passed') or []) + list((result.get('failed') or {}).get('current') or [])
            record_active_grade_observation(
                username, combined, semester=result.get('semester') or '', source='overview',
            )
    except Exception:
        pass
    return jsonify(success=True, **result)


@wechat_bp.get('/api/wechat/unevaluated_courses')
@require_wechat_account(login=True, member=True)
def unevaluated_courses(account):
    courses = urp.get_unevaluated_courses(account['username'])
    if courses is None:
        return jsonify(success=False, message='教务查询失败，请稍后重试'), 502
    return jsonify(success=True, courses=courses)


@wechat_bp.post('/api/wechat/evaluation')
@require_wechat_account(login=True, member=True)
def evaluation(account):
    if body().get('confirmed') is not True:
        return jsonify(success=False, message='请先确认提交评教'), 400
    courses = urp.get_unevaluated_courses(account['username'])
    if courses is None:
        return jsonify(success=False, message='教务查询失败，请重试'), 502
    if body().get('courses') != courses:
        return jsonify(success=False, message='待评课程已变化，请刷新后重新确认'), 409
    if not courses:
        return jsonify(success=True, message='当前没有待评课程')
    success, message = urp.do_evaluation(account['username'], courses)
    return jsonify(success=success, message=message)


@wechat_bp.get('/api/wechat/advertisement')
def advertisement():
    ad = get_ad_config()
    return jsonify(success=True, data=ad if ad['enabled'] else {'enabled': False})


@wechat_bp.post('/api/wechat/ad/event')
@require_wechat_session
def ad_event(wechat_session):
    event = body().get('event')
    if not isinstance(event, str) or event not in EVENT_COLUMNS:
        return jsonify(success=False, message='无效的广告事件'), 400
    if get_ad_config()['enabled']:
        account = get_account(wechat_session['openid'])
        record_ad_event(event, username=account['username'] if account else None)
    return jsonify(success=True)


@wechat_bp.get('/api/admin/wechat/bindings')
@require_admin
def admin_bindings():
    page = max(1, request.args.get('page', 1, type=int))
    username = request.args.get('username', '').strip()
    where = 'username IS NOT NULL' + (' AND username = ?' if username else '')
    params = (username,) if username else ()
    with get_db() as conn:
        rows = conn.execute(f'SELECT openid, username, bind_time, updated_at FROM wechat_account_bindings WHERE {where} ORDER BY updated_at DESC LIMIT 50 OFFSET ?', (*params, (page - 1) * 50)).fetchall()
        count = conn.execute(f'SELECT COUNT(*) AS n FROM wechat_account_bindings WHERE {where}', params).fetchone()['n']
    return jsonify(success=True, data=[dict(row) for row in rows], total=count, page=page)


@wechat_bp.delete('/api/admin/wechat/bindings/<openid>')
@require_admin
def admin_unbind(openid):
    unbind_account(openid)
    return jsonify(success=True, message='微信绑定已解除')


@wechat_bp.errorhandler(Exception)
def api_error(error):
    from werkzeug.exceptions import HTTPException
    if isinstance(error, HTTPException):
        return jsonify(success=False, message=error.description), error.code
    current_app.logger.exception('小程序接口失败')
    return jsonify(success=False, message='服务暂时不可用，请稍后重试'), 500
