"""
教务数据相关路由
"""
import os
import json
import logging
import time
import requests
from flask import Blueprint, request, jsonify, g
from auth import require_login, require_binding, require_member, require_grade_login, require_member_login
from urp.login import URPSessionExpiredError
from urp.query import GradeAccessDeniedError, GradeEvaluationRequiredError, GradePageError
from database import get_db
from services.config_service import get_config
from services.urp_service import (
    get_urgent_event, get_schedule, get_exams, get_exams_state, is_calendar_cache_stale,
    get_unevaluated_courses, do_evaluation,
    get_semesters, get_grades_by_semester,
    get_failed_grades, get_gpa, get_current_semester_grades,
    get_latest_semester_grade_summary,
    get_exam_sessions, get_exam_scores, get_latest_makeup_grade_summary,
    CourseSelectionInProgressError,
    get_course_selection_overview, filter_course_selection_list,
    submit_course_selection_courses, get_selected_courses_readonly,
    drop_course_selection_course,
)
from services.config_service import get_current_urp_url

data_bp = Blueprint('data', __name__)


@data_bp.before_request
def _mark_exam_update_start():
    if request.endpoint == 'data.api_update_exams':
        # Session renewal may finish out of order across workers.
        g.exam_update_started_ns = time.time_ns()


def _account_mismatch(user):
    expected_account = (request.headers.get('X-Account') or '').strip()
    if expected_account and expected_account != user['username']:
        response = jsonify({
            'success': False,
            'code': 'ACCOUNT_MISMATCH',
            'account': user['username'],
            'message': '当前登录账号已变更，请重新加载。',
        })
        response.cache_control.no_store = True
        return response, 409


@data_bp.route('/api/urgent_event', methods=['GET'])
@require_binding(auth_error=True)
def api_urgent_event(user):
    mismatch = _account_mismatch(user)
    if mismatch:
        return mismatch
    try:
        event = get_urgent_event(user['username'])
        response = jsonify({'success': True, 'account': user['username'], 'event': event})
        response.cache_control.no_store = True
        return response
    except Exception as e:
        response = jsonify({'success': False, 'message': str(e)})
        response.cache_control.no_store = True
        return response


@data_bp.route('/api/schedule', methods=['GET'])
@require_binding
def api_schedule(user):
    mismatch = _account_mismatch(user)
    if mismatch:
        return mismatch
    week = request.args.get('week', type=int)
    try:
        config = get_config()
        schedule = get_schedule(user['username'], week, config, copy_schedule=False)
        schedule['cache_stale'] = is_calendar_cache_stale(user['username'], 'schedule', config)
        exams_stale = is_calendar_cache_stale(user['username'], 'exams', config)
        exams = [] if exams_stale else get_exams(user['username'])
        schedule['exams'] = [exam for exam in exams if week is None or str(exam.get('week')) == str(week)]
        schedule['exams_cache_stale'] = exams_stale
        schedule['semester_start'] = config.get('semester_start', '')
        response = jsonify({'success': True, 'data': schedule, 'account': user['username']})
        response.cache_control.no_store = True
        return response
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@data_bp.route('/api/update_schedule', methods=['POST'])
@require_login
def api_update_schedule(user):
    mismatch = _account_mismatch(user)
    if mismatch:
        return mismatch
    try:
        from urp import URP_query

        username = user['username']
        current_url = get_current_urp_url()
        urp = URP_query(current_url, username)
        schedule_data = urp.schedule_cx()

        return jsonify({'success': True, 'message': '课程表更新成功', 'data': schedule_data})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return jsonify({'success': False, 'message': f'更新失败: {str(e)}'})


@data_bp.route('/api/historical_schedule', methods=['GET'])
@require_login
def api_historical_schedule(user):
    """查询指定历史学期的完整课表网格，不覆盖当前课表缓存。"""
    try:
        from urp import URP_query

        semester = request.args.get('semester', '').strip()
        current_url = get_current_urp_url()
        urp = URP_query(current_url, user['username'])
        historical_data = urp.historical_schedule_cx(semester)
        return jsonify({'success': True, 'data': historical_data})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return jsonify({'success': False, 'message': f'历年课表查询失败: {str(e)}'})


@data_bp.route('/api/exams', methods=['GET'])
@require_binding
def api_exams(user):
    mismatch = _account_mismatch(user)
    if mismatch:
        return mismatch
    try:
        config = get_config()
        snapshot = get_exams_state(user['username'], config)
        response = jsonify({
            'success': snapshot['status'] != 'error',
            'message': snapshot['error'],
            'exams_status': snapshot['status'],
            'exams': snapshot['records'],
            'account': user['username'],
            'semester_start': config.get('semester_start', ''),
            'cache_stale': snapshot['stale'],
        })
        response.cache_control.no_store = True
        return response
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@data_bp.route('/api/update_exams', methods=['POST'])
@require_login
def api_update_exams(user):
    mismatch = _account_mismatch(user)
    if mismatch:
        return mismatch
    try:
        from urp import URP_query

        username = user['username']
        current_url = get_current_urp_url()
        urp = URP_query(current_url, username)
        exams_data = urp.exam_cx(started_ns=g.exam_update_started_ns)

        return jsonify({'success': True, 'message': '考试安排更新成功', 'data': exams_data})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return jsonify({'success': False, 'message': f'更新失败: {str(e)}'})


def _grade_query_error(error):
    if isinstance(error, (GradeAccessDeniedError, GradePageError, requests.RequestException)):
        raise error
    if isinstance(error, GradeEvaluationRequiredError):
        return jsonify(success=False, code=error.code, message=str(error))
    return jsonify(success=False, message=str(error))


@data_bp.route('/api/grades/current', methods=['GET'])
@require_grade_login('basic')
def api_grades_current(user):
    try:
        grades = get_current_semester_grades(user['username'])
        try:
            from services.grade_alert_service import record_active_grade_observation
            record_active_grade_observation(user['username'], grades, source='current')
        except Exception:
            pass
        return jsonify({'success': True, 'grades': grades})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)

@data_bp.route('/api/grades/latest_summary', methods=['GET'])
@require_grade_login('basic')
def api_grades_latest_summary(user):
    try:
        result = get_latest_semester_grade_summary(user['username'])
        try:
            from services.grade_alert_service import record_active_grade_observation
            record_active_grade_observation(
                user['username'],
                result.get('passed') or [], failed_items=(result.get('failed') or {}).get('current') or [],
                semester=result.get('semester') or '',
                source='overview',
            )
        except Exception:
            pass
        return jsonify({'success': True, **result})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)

@data_bp.route('/api/grades/semesters', methods=['GET'])
@require_grade_login('basic')
def api_grade_semesters(user):
    try:
        semesters = get_semesters(user['username'])
        return jsonify({'success': True, 'semesters': semesters})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/grades/by_semester', methods=['GET'])
@require_grade_login('basic')
def api_grades_by_semester(user):
    semester = request.args.get('semester', '')
    if not semester:
        return jsonify({'success': False, 'message': '请指定学期'})
    try:
        grades = get_grades_by_semester(user['username'], semester)
        try:
            from services.grade_alert_service import record_active_grade_observation
            record_active_grade_observation(user['username'], grades, semester=semester, source='passed')
        except Exception:
            pass
        return jsonify({'success': True, 'grades': grades, 'semester': semester})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/grades/failed', methods=['GET'])
@require_grade_login('basic')
def api_grades_failed(user):
    try:
        result = get_failed_grades(user['username'])
        return jsonify({'success': True, 'current': result['current'], 'past': result['past']})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/grades/gpa', methods=['GET'])
@require_grade_login('basic')
def api_grades_gpa(user):
    try:
        gpa = get_gpa(user['username'])
        return jsonify({'success': True, 'gpa': gpa})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/grades/exam_sessions', methods=['GET'])
@require_grade_login('basic')
def api_exam_sessions(user):
    try:
        sessions = get_exam_sessions(user['username'])
        return jsonify({'success': True, **sessions})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/grades/exam_scores', methods=['GET'])
@require_grade_login('basic')
def api_exam_scores(user):
    jxzxjh = request.args.get('jxzxjh', '')
    ksbh = request.args.get('ksbh', '')
    if not jxzxjh or not ksbh:
        return jsonify({'success': False, 'message': '请指定学期和考试名称'})
    try:
        grades = get_exam_scores(user['username'], jxzxjh, ksbh)
        return jsonify({'success': True, 'grades': grades})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/grades/latest_makeup', methods=['GET'])
@require_grade_login('basic')
def api_latest_makeup_grades(user):
    try:
        return jsonify({'success': True, **get_latest_makeup_grade_summary(user['username'])})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _grade_query_error(e)


@data_bp.route('/api/unevaluated_courses', methods=['GET'])
@require_member_login('basic')
def api_unevaluated_courses(user):
    try:
        courses = get_unevaluated_courses(user['username'])
        if courses is None:
            return jsonify({'success': False, 'message': '查询失败，请稍后重试'})
        if not courses:
            return jsonify({
                'success': True,
                'has_courses': False,
                'message': '当前没有需要评估的课程，可能尚未到评估时间或评估已结束',
                'courses': []
            })
        return jsonify({'success': True, 'has_courses': True, 'courses': courses})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return jsonify({'success': False, 'message': f'查询失败: {str(e)}'})


@data_bp.route('/api/evaluation', methods=['POST'])
@require_member_login('basic')
def api_evaluation(user):
    try:
        data = request.get_json()
        courses_data = data.get('courses', [])
        if not courses_data:
            return jsonify({'success': False, 'message': '没有课程数据'})
        success, message = do_evaluation(user['username'], courses_data)
        return jsonify({'success': success, 'message': message})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


_logger = logging.getLogger(__name__)


def _course_selection_error_response(action_label, exc, *, request_id='', is_submit=False, is_drop=False):
    _logger.warning(
        '网上选课请求异常: action=%s request_id=%s error=%s',
        action_label,
        request_id or '-',
        type(exc).__name__,
    )
    if isinstance(exc, requests.Timeout):
        if is_submit:
            message = '选课提交响应超时，请先切换到已选课程核对结果，避免重复提交。'
        elif is_drop:
            message = '退课请求响应超时，请先刷新已选课程核对是否已退课，避免重复操作。'
        else:
            message = '教务系统响应超时，请稍后重试。'
        return jsonify({'success': False, 'message': message})
    if isinstance(exc, requests.RequestException):
        return jsonify({'success': False, 'message': '暂时无法连接教务系统，请稍后重试。'})
    return jsonify({'success': False, 'message': f'{action_label}失败，请稍后重试。'})


@data_bp.route('/api/course_selection/overview', methods=['GET'])
@require_member_login('basic')
def api_course_selection_overview(user):
    fajhh = request.args.get('fajhh', '').strip()
    xdlxdm = request.args.get('xdlxdm', '').strip()
    tab_href = request.args.get('tab_href', '').strip()
    page_raw = request.args.get('page', '').strip()
    page = None
    if page_raw:
        try:
            page = int(page_raw)
        except ValueError:
            return jsonify({'success': False, 'message': '页码格式不正确'}), 400
    try:
        data = get_course_selection_overview(
            user['username'],
            fajhh=fajhh,
            xdlxdm=xdlxdm,
            tab_href=tab_href,
            page=page,
        )
        return jsonify({'success': True, 'data': data})
    except URPSessionExpiredError:
        raise
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('获取可选课程', e)


@data_bp.route('/api/course_selection/filter', methods=['POST'])
@require_member_login('basic')
def api_course_selection_filter(user):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'message': '请求格式错误'}), 400
    try:
        data = filter_course_selection_list(
            user['username'],
            fajhh=str(payload.get('fajhh') or '').strip(),
            xdlxdm=str(payload.get('xdlxdm') or '').strip(),
            tab_href=str(payload.get('tab_href') or '').strip(),
            form_values=payload.get('form_values') if isinstance(payload.get('form_values'), dict) else None,
            page=payload.get('page'),
        )
        return jsonify({'success': True, 'data': data})
    except URPSessionExpiredError:
        raise
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('筛选课程', e)


@data_bp.route('/api/course_selection/submit', methods=['POST'])
@require_member_login('basic')
def api_course_selection_submit(user):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'message': '请求格式错误'}), 400
    kc_ids = payload.get('kc_ids')
    req_id = str(payload.get('request_id') or '').strip()
    try:
        result = submit_course_selection_courses(
            user['username'],
            kc_ids,
            fajhh=str(payload.get('fajhh') or '').strip(),
            xdlxdm=str(payload.get('xdlxdm') or '').strip(),
            tab_href=str(payload.get('tab_href') or '').strip(),
            pre_action_type=str(payload.get('pre_action_type') or '').strip(),
            submit_action_type=str(payload.get('submit_action_type') or '').strip(),
            request_id=req_id,
        )
        return jsonify({
            'success': True,
            'selected_ok': bool(result.get('selected_ok')),
            'messages': result.get('messages') or [],
            'data': result.get('overview'),
        })
    except URPSessionExpiredError:
        raise
    except CourseSelectionInProgressError as e:
        return jsonify({'success': False, 'message': str(e)}), 409
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('选课提交', e, request_id=req_id, is_submit=True)


@data_bp.route('/api/course_selection/selected', methods=['GET'])
@require_member_login('basic')
def api_course_selection_selected(user):
    try:
        data = get_selected_courses_readonly(user['username'])
        return jsonify({'success': True, 'data': data})
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return _course_selection_error_response('获取已选课程', e)


@data_bp.route('/api/course_selection/drop', methods=['POST'])
@require_member_login('basic')
def api_course_selection_drop(user):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'message': '请求格式错误'}), 400
    req_id = str(payload.get('request_id') or '').strip()
    try:
        result = drop_course_selection_course(
            user['username'],
            drop_href=str(payload.get('drop_href') or '').strip(),
            course_id=str(payload.get('course_id') or '').strip(),
            request_id=req_id,
        )
        return jsonify({
            'success': True,
            'dropped_ok': bool(result.get('dropped_ok')),
            'messages': result.get('messages') or [],
            'data': result.get('selected'),
        })
    except URPSessionExpiredError:
        raise
    except CourseSelectionInProgressError as e:
        return jsonify({'success': False, 'message': str(e)}), 409
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('退课', e, request_id=req_id, is_drop=True)


@data_bp.route('/api/schedule/personal', methods=['POST'])
@data_bp.route('/api/schedule/personal/<event_id>', methods=['PATCH', 'DELETE'])
@data_bp.route('/api/schedule/overrides/<event_id>', methods=['PUT', 'DELETE'])
@data_bp.route('/api/schedule/undo', methods=['POST'])
@require_binding
def api_personal_schedule(user, event_id=None):
    from services.personal_schedule_service import mutate_schedule, ScheduleError
    from services.urp_service import read_raw_schedule, get_schedule_period_times
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success':False,'message':'请求格式错误'}),400
    payload = dict(payload)
    if event_id: payload['event_id'] = event_id
    if request.path == '/api/schedule/undo':
        action = 'undo'
    elif '/overrides/' in request.path:
        action = 'restore' if request.method == 'DELETE' else 'override'
    else:
        action = {'POST':'create','PATCH':'update','DELETE':'delete'}[request.method]
    try:
        config = get_config()
        raw = read_raw_schedule(user['username'], config)
        result = mutate_schedule(user, action, payload, raw, config, get_schedule_period_times(user['username']))
        if not any(raw.values()):
            result['notices'] = []
        message = '已撤销刚才的修改' if action=='undo' else '课程已保存' if action not in ('delete','restore') else '课表已更新'
        return jsonify({'success':True,'message':message,'data':result})
    except ScheduleError as exc:
        return jsonify({'success':False,'message':str(exc)}),exc.status
