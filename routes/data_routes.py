"""
教务数据相关路由
"""
import os
import json
import logging
from functools import wraps
from urllib.parse import unquote
import requests
from flask import Blueprint, request, jsonify
from auth import _run_with_urp_session, require_login, require_binding, require_member, require_grade_login, require_member_login
from urp.login import URPSessionExpiredError
from urp.course_selection import CourseWriteUnconfirmed
from urp.query import GradeAccessDeniedError, GradeEvaluationRequiredError, GradePageError
from database import get_db
from services.study_service import (ExamsUnverified, ScheduleUnverified, plan_calendar,
                                    verified_course_slots, study_context)
from services.calendar_snapshot import calendar_version, complete_calendar_read, study_source_version
from services.config_service import get_config
from services.urp_service import (
    get_urgent_event, get_schedule, get_exams, is_calendar_cache_stale, verified_exam_slots,
    get_unevaluated_courses, EvaluationBatch,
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
from services.course_write_guard import academic_write_scope, evaluation_lock

data_bp = Blueprint('data', __name__)


@data_bp.errorhandler(ScheduleUnverified)
def _unverified_schedule(_error):
    return jsonify(success=False, code='SCHEDULE_UNVERIFIED',
                   message='本学期课表不完整或已变化。请到日程表更新课表，核对后再试。'), 503


@data_bp.errorhandler(ExamsUnverified)
def _unverified_exams(_error):
    return jsonify(success=False, code='EXAMS_UNVERIFIED',
                   message='无法核验最新考试安排，不能保证避开考试。请稍后重试或先更新考试。'), 503


@data_bp.route('/api/urgent_event', methods=['GET'])
@require_binding
def api_urgent_event(user):
    try:
        event = get_urgent_event(user['username'])
        return jsonify({'success': True, 'event': event})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@data_bp.get('/api/classrooms')
@require_binding
def api_classrooms(user):
    from datetime import date, datetime, timedelta
    from services.classroom_service import query_classrooms
    from services.urp_service import CHINA, _parse_semester_start, campus_period_times, get_schedule_period_times

    config = get_config()
    semester = _parse_semester_start(config.get('semester_start'))
    if not semester:
        return jsonify(success=False, message='学期开始日期未配置或无效，请联系管理员。'), 503
    first = semester.date()
    last = first + timedelta(weeks=25, days=-1)
    now = datetime.now(CHINA)
    periods = get_schedule_period_times(user['username'])
    current = next((i for i, (_, stop) in periods.items() if stop > (now.hour, now.minute)), None)
    default_date = now.date() if current else now.date() + timedelta(days=1)
    once = request.args.get('mode') == 'once'
    try:
        if once and set(request.args) - {'mode', 'date', 'period'}:
            raise ValueError
        if once and ('date' in request.args or 'period' in request.args):
            target = date.fromisoformat(request.args['date'])
            start = end = int(request.args['period'])
        elif request.args and not once:
            target = date.fromisoformat(request.args['date'])
            start = int(request.args['start'])
            end = int(request.args['end'])
        else:
            target = min(last, max(first, default_date))
            start = end = current if target == now.date() and current else 1
        if not (first <= target <= last and 1 <= start <= end <= 10):
            raise ValueError
    except (KeyError, ValueError):
        if once:
            return jsonify(success=False, message='请选择本学期内的日期和有效节次。'), 400
        return jsonify(success=False, message='请选择本学期内的日期和有效的起止节次。'), 400

    week = (target - first).days // 7 + 1
    try:
        if once:
            ctx = study_context(config, user['username'])
            times = [[h * 60 + m for h, m in pair] for pair in periods.values()]
            data = dict(date=target.isoformat(), week=week, day=target.isoweekday(),
                        first=first.isoformat(), last=last.isoformat(), today=now.date().isoformat(),
                        period=start, periods=times, campuses=ctx.campuses, buildings=ctx.buildings,
                        total=ctx.total, updated_at=ctx.updated_at,
                        default_campus='高淳' if times[0][0] == 480 else '仙林')
            if 'period' in request.args:
                data['rooms'] = ctx.room_statuses(week, target.isoweekday(), *times[start - 1])
            else:
                data['rooms'] = ctx.room_catalog()
                data['campus_periods'] = {
                    label: [[h * 60 + m for h, m in pair] for pair in campus_period_times(gaochun).values()]
                    for label, gaochun in [('高淳', True), ('仙林', False)]
                }
            return jsonify(success=True, data=data, account=user['username']), 200, {'Cache-Control': 'no-store'}
        data = query_classrooms(config, week, target.isoweekday(), start, end)
    except Exception:
        logging.exception('空教室汇总读取失败')
        return jsonify(success=False, message='暂时无法读取教室安排，请稍后重试。'), 503
    return jsonify(success=True, data={
        **data, 'date': target.isoformat(), 'week': week, 'day': target.isoweekday(),
        'start': start, 'end': end, 'first': first.isoformat(), 'last': last.isoformat(),
    })


@data_bp.post('/api/classrooms/find')
@require_binding(auth_error=True)
def api_find_study_rooms(user):
    """只读推荐。客户端决定采用哪间教室，写入仍由计划接口复核。"""
    from datetime import date, datetime, timedelta
    from services.study_finder import find_rooms
    from services.urp_service import CHINA, _parse_semester_start

    payload = request.get_json(silent=True)
    config = get_config()
    semester = _parse_semester_start(config.get('semester_start'))
    if not semester:
        return jsonify(success=False, message='学期开始日期未配置或无效，请联系管理员。'), 503
    first = semester.date()
    if not isinstance(payload, dict):
        return jsonify(success=False, message='请检查筛选条件。'), 400
    if payload.get('first') != first.isoformat() or payload.get('account') != user['username']:
        return jsonify(success=False, message='账号或学期已更换，请重新进入空教室查询。'), 409
    try:
        target = date.fromisoformat(payload['date'])
        weekly = payload.get('weekly', False)
        if type(weekly) is not bool or not 0 <= (target - first).days < 175:
            raise ValueError
        options = _finder_options(payload)
    except (KeyError, TypeError, ValueError):
        return jsonify(success=False, message='请检查日期、查询时段和地点。'), 400
    now = datetime.now(CHINA)
    week = (target - first).days // 7 + 1
    monday = first + timedelta(weeks=week - 1)
    days = range(1, 8) if weekly else [target.isoweekday()]
    days = [day for day in days if monday + timedelta(days=day - 1) >= now.date()]
    if not days:
        return jsonify(success=False, message='所选日期已过，请换一天。'), 400
    try:
        ctx = study_context(config, user['username'], *plan_calendar(user, config))
        if options['campus'] not in ctx.campuses:
            return jsonify(success=False, message='所选校区暂无教室数据。'), 400
        results = find_rooms(ctx, week, days, options)
    except (ExamsUnverified, ScheduleUnverified):
        raise
    except Exception:
        logging.exception('查找自习教室失败')
        return jsonify(success=False, message='暂时无法查找自习教室，请稍后重试。'), 503
    return jsonify(success=True, account=user['username'], data=dict(
        days=results, week=week, monday=monday.isoformat(), updated_at=ctx.updated_at,
        unchecked=not ctx.has_courses,
    )), 200, {'Cache-Control': 'no-store'}


def _finder_options(payload):
    import re
    start, end, campus, _ = _study_slot(payload)
    floor, ceiling = payload.get('floor', 0), payload.get('maxFloor', 0)
    origin, dorm = payload.get('origin', 'auto'), payload.get('dorm', '')
    prefs, buildings = payload.get('preferences', []), payload.get('buildings', [])
    allowed = {'previous', 'next', 'walk', 'low', 'long', 'meals', 'return', 'fixed', 'dorm'}
    if (not campus
            or any(type(n) is not int or not 0 <= n <= 99 for n in (floor, ceiling)) or (floor and ceiling)
            or origin not in ('auto', 'dorm', 'previous', 'A', 'B', 'C')
            or not isinstance(dorm, str) or (dorm and not re.fullmatch(r'[A-D](?:[1-9][0-9]?)?', dorm))
            or not isinstance(prefs, list) or len(prefs) > len(allowed)
            or any(not isinstance(p, str) or p not in allowed for p in prefs)
            or not isinstance(buildings, list) or len(buildings) > 64
            or any(not isinstance(b, str) or not 1 <= len(b) <= 60 for b in buildings)):
        raise ValueError
    if '仙林' not in campus or '高淳' in campus:
        origin, dorm = 'auto', ''
        prefs = [p for p in prefs if p not in ('previous', 'next', 'walk', 'return', 'dorm')]
    # 旧页面的时长和饭点偏好不再改变查询区间。
    prefs = [p for p in prefs if p not in ('long', 'meals')]
    return dict(start=start, end=end, campus=campus, buildings=buildings,
                origin=origin, dorm=dorm, floor=floor, maxFloor=ceiling, preferences=prefs)


def _plan_week(user, config, plan, week, *, payload=None, save=False):
    from services.study_plan_service import (
        change_study_session, merge_legacy_week, remaining_slots, save_plan, validate_slots,
    )
    from services.study_service import resolve_study_week

    username = user['username']
    weeks = plan.pop('weeks', {})
    confirmed = str(week) in weeks or bool(plan['slots'])
    previous = weeks.get(str(week), plan['slots'])
    editing = save and ('change' in payload or 'changes' in payload)
    adding = save and 'additions' in payload
    generate = payload is not None and not save and 'slots' not in payload and (
        not confirmed or payload.get('replace') is True)
    slots = preserve = previous
    changed = []
    if editing:
        multiple = 'changes' in payload
        preserve, changed = change_study_session(
            previous, payload['changes' if multiple else 'change'], multiple=multiple)
        slots = validate_slots(preserve + changed)
    elif adding:
        changed = validate_slots(payload['additions'])
        if not changed:
            raise ValueError('请选择要加入日程表的自习。')
    elif generate:
        bounds = validate_slots([dict(payload, day=1)])[0]
    elif payload is not None and ('slots' in payload or save):
        slots = validate_slots(payload.get('slots'))
        changed = [slot for slot in slots if slot not in previous]
    # 只看计划或只取消旧时段时不必访问教务。无法核验的旧时段仅保留在列表中。
    if generate or changed:
        exams, courses = plan_calendar(user, config)
    else:
        exams = verified_exam_slots(username, config)
        courses = verified_course_slots(username, config)
    checked = exams is not None and courses is not None
    if checked and (generate or adding or slots):
        ctx = study_context(config, username, exams, courses)
        if generate:
            slots = ctx.generate(week, bounds['start'], bounds['end'], bounds['campus'], bounds['building'])
        if adding:
            # 先复核选中的教室，只从原计划中扣除真正能加入的分钟。
            accepted = resolve_study_week(ctx, week, changed)['slots']
            if not accepted:
                return dict(week=week, first=plan['first'], revision=plan['revision'], not_saved=True)
            preserve = remaining_slots(previous, accepted)
            slots = validate_slots(preserve + accepted)
        details = resolve_study_week(ctx, week, slots, preserve=preserve)
        if adding and accepted != changed:
            details['adjusted'] = True
    else:
        reason = '尚未核对本学期课表' if courses is None else '尚未核对最新考试'
        details = dict(week=week, entries=[], skipped=[
            dict(day=s['day'], start=s['start'], end=s['end'], reason=reason) for s in slots])
    # 所有候选都被占用时，不把本次请求误当成主动清空计划。
    kept = details.pop('slots', slots)
    lost_replacement = False
    if editing:
        # 任一调整预览后若时间又变了，保留整组原安排，交给用户重新确认。
        lost_replacement = any(s not in kept for s in changed)
    elif save and not adding:
        # 整周预览后被完全占用的替代时段不能导致同日原有记录意外丢失。
        removed_days = {s['day'] for s in previous if s not in slots}
        lost_replacement = any(
            item['day'] in removed_days and any(s['day'] == item['day'] and s['start'] == item['start'] for s in changed)
            for item in details['skipped']
        )
    if save and slots and (not kept or lost_replacement):
        details['not_saved'] = True
        confirmed = False
    elif save:
        # 增量变更不把其他自习因课程、考试而临时缩短的展示结果写回。
        stored = slots if editing or adding else kept
        if checked and previous and kept and not (editing or adding or payload.get('replace')):
            # 旧版只提交可见列表。仅扣除消失的可见区间和实际新增的分钟，
            # 未修改的原时段保持连续。显式空列表仍按旧约定清空整周。
            visible = resolve_study_week(ctx, week, previous, preserve=previous)['slots']
            stored = merge_legacy_week(previous, visible, kept)
            if stored != kept:
                details = resolve_study_week(ctx, week, stored, preserve=stored)
                kept = details.pop('slots')
        plan = save_plan(username, config, plan['first'], plan['revision'], stored, week=week,
                         verified_exams=exams if checked and kept else None, verified_courses=courses)
        confirmed = True
    elif generate or payload is not None and 'slots' in payload:
        confirmed = False
    plan.update(details, slots=kept, confirmed=confirmed, exams_verified=exams is not None,
                schedule_verified=courses is not None)
    return plan


@data_bp.post('/api/study-plan/preview')
@data_bp.route('/api/study-plan', methods=['GET', 'PUT'])
@require_binding(auth_error=True)
def api_study_plan(user):
    """仅 PUT 提交计划。预览与读取均不修改已确认的记录。"""
    from services.study_plan_service import PlanConflict, read_plan, save_plan, validate_slots

    config = get_config()
    username = user['username']
    try:
        reading = request.method == 'GET'
        saving = request.method == 'PUT'
        payload = request.args if reading else request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError('自习计划格式错误。')
        if not reading and payload.get('account') != username:
            raise PlanConflict('登录账号已更换，请重新打开自习计划。')
        if 'replace' in payload and type(payload['replace']) is not bool:
            raise ValueError('请确认是否替换整周计划。')
        partial = {'change', 'changes', 'additions'}.intersection(payload)
        if partial and (not saving or 'week' not in payload or 'slots' in payload
                        or 'replace' in payload or len(partial) != 1):
            raise ValueError('添加自习、单次变更与整周计划请分开保存。')
        if saving and 'week' not in payload:
            # 兼容旧版重复计划；不能覆盖已单独确认的周。
            exams = courses = None
            slots = validate_slots(payload.get('slots'), limit=21)
            # 重复偏好按各周实际课程与考试分别拆分，某周有课不影响其他周。
            if slots:
                exams, courses = plan_calendar(user, config)
            plan = save_plan(username, config, payload.get('first'), payload.get('revision'), slots,
                             verified_exams=exams, verified_courses=courses)
        else:
            plan = read_plan(username, config)
            if not reading or 'week' in payload:
                week = payload.get('week', type=int) if reading else payload.get('week')
                if type(week) is not int or not 1 <= week <= 25:
                    raise ValueError('请选择有效教学周。')
                if payload.get('first') != plan['first']:
                    raise PlanConflict('学期已切换，请重新进入日程表。')
                if not reading and (type(payload.get('revision')) is not int
                                    or payload['revision'] != plan['revision']):
                    raise PlanConflict('计划已在其他设备更新，请刷新计划。')
                plan = _plan_week(user, config, plan, week, payload=None if reading else payload, save=saving)
            else:
                plan.pop('weeks', None)
    except ValueError as err:
        return jsonify(success=False, message=str(err)), 400
    except PlanConflict as err:
        return jsonify(success=False, message=str(err)), 409
    except (ExamsUnverified, ScheduleUnverified):
        raise
    except Exception:
        logging.exception('处理自习计划失败')
        return jsonify(success=False, message='暂时无法同步自习计划，请稍后重试。'), 503
    return jsonify(success=True, account=username, data=plan), 200, {'Cache-Control': 'no-store'}


def _study_slot(item):
    if not isinstance(item, dict):
        raise ValueError
    start, end = item.get('start'), item.get('end')
    campus, building = item.get('campus', ''), item.get('building', '')
    if (type(start) is not int or type(end) is not int or not 360 <= start < end <= 1380
            or any(not isinstance(label, str) or len(label) > 60 for label in (campus, building))):
        raise ValueError
    return start, end, campus, building


@data_bp.post('/api/classrooms/study')
@require_binding
def api_study_rooms(user):
    """按分钟查询单日方案，或为指定教学周预览自习偏好。"""
    from datetime import date, datetime, timedelta
    from services.study_service import resolve_study_week
    from services.urp_service import CHINA, _parse_semester_start, get_schedule_period_times

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, message='请检查自习时间设置。'), 400
    config = get_config()
    semester = _parse_semester_start(config.get('semester_start'))
    if not semester:
        return jsonify(success=False, message='学期开始日期未配置或无效，请联系管理员。'), 503
    first = semester.date()
    last = first + timedelta(days=174)
    username = user['username']
    now = datetime.now(CHINA)
    periods = [[h * 60 + m for h, m in pair] for pair in get_schedule_period_times(username).values()]
    weekly = 'slots' in payload
    try:
        if weekly:
            week, slots = payload.get('week'), payload['slots']
            if (type(week) is not int or not 1 <= week <= 25 or payload.get('first') != first.isoformat()
                    or not isinstance(slots, list) or not 1 <= len(slots) <= 21):
                raise ValueError
            requests_by_day = []
            for item in slots:
                args = _study_slot(item)
                day = item.get('day')
                if type(day) is not int or not 1 <= day <= 7:
                    raise ValueError
                requests_by_day.append((day, *args))
        else:
            if not payload:
                minute = now.hour * 60 + now.minute
                tomorrow = minute >= periods[-1][1]
                target = min(last, max(first, now.date() + timedelta(days=int(tomorrow))))
                index = next((i for i, (_, stop) in enumerate(periods) if minute < stop), 0)
                if target != now.date():
                    index = 0
                start = periods[index][0]
                end = periods[min(index + (1 - index % 2), len(periods) - 1)][1]
                campus = building = ''
            else:
                target = date.fromisoformat(payload['date'])
                start, end, campus, building = _study_slot(payload)
            if not first <= target <= last:
                raise ValueError
            week = (target - first).days // 7 + 1
    except (ValueError, KeyError, TypeError):
        return jsonify(success=False, message='请检查学期、日期和时间，结束时间须晚于开始时间。'), 400

    try:
        ctx = study_context(config, username, *plan_calendar(user, config))
        if weekly:
            preview = [dict(day=d, start=a, end=b, campus=c, building=building)
                       for d, a, b, c, building in sorted(requests_by_day)]
            data = resolve_study_week(ctx, week, preview)
            for segment in data['entries']:
                segment.pop('week')  # 预览接口在外层提供周次
        else:
            data = ctx.plan(week, target.isoweekday(), start, end, campus, building)
            data.update(date=target.isoformat(), week=week, day=target.isoweekday(), start=start, end=end,
                        first=first.isoformat(), last=last.isoformat(), today=now.date().isoformat(),
                        campuses=ctx.campuses, buildings=ctx.buildings, periods=periods,
                        total=ctx.total, updated_at=ctx.updated_at)
    except (ExamsUnverified, ScheduleUnverified):
        raise
    except Exception:
        logging.exception('自习教室匹配失败')
        return jsonify(success=False, message='暂时无法匹配自习教室，请稍后重试。'), 503
    return jsonify(success=True, data=data, account=username), 200, {'Cache-Control': 'no-store'}


def _calendar_response(user, kind, read):
    """仅在绑定检查之后处理可选校验头。导出、按周请求仍返回完整结果。"""
    try:
        config = get_config()
        requested = request.headers.get('X-Calendar-Version')
        version = None
        if requested and not request.args and request.headers.get('X-Include-Study') != '1':
            version = calendar_version(user, kind, config)
        unchanged = bool(version and requested == version)
        if unchanged:
            payload = dict(success=True, unchanged=True, account=user['username'])
        else:
            payload = read(config)
            if isinstance(payload, tuple):  # 导出自习失败，保留原错误状态码。
                return payload
        if version:
            # 课表和考试核验都涉及多个文件。并发发布或切换学期时重读一次，不签发可复用版本。
            complete = unchanged or complete_calendar_read(user['username'], payload.get('data', payload))
            latest = get_config(fresh=True)
            if version != calendar_version(user, kind, latest):
                payload = read(latest)
            elif complete:
                payload['version'] = version
        response = jsonify(payload)
        if requested:
            response.headers['Cache-Control'] = 'private, no-store'
        return response
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@data_bp.route('/api/schedule', methods=['GET'])
@require_binding
def api_schedule(user):
    week = request.args.get('week', type=int)

    def read(config):
        include_study = request.headers.get('X-Include-Study') == '1'
        version = study_source_version(user['username']) if include_study else None
        schedule = get_schedule(user['username'], week, config, copy_schedule=False)
        schedule['cache_stale'] = is_calendar_cache_stale(user['username'], 'schedule', config)
        exams = get_exams(user['username'])
        schedule['exams'] = [exam for exam in exams if week is None or str(exam.get('week')) == str(week)]
        schedule['exams_cache_stale'] = is_calendar_cache_stale(user['username'], 'exams', config)
        schedule['semester_start'] = config.get('semester_start', '')
        if include_study:
            from services.study_service import saved_study_entries
            try:
                schedule['study_entries'] = saved_study_entries(
                    user['username'], config, week if week is not None else 1, week if week is not None else 25)
                if schedule['study_entries'] and (version is None or version != study_source_version(user['username'])):
                    return jsonify(success=False, message='课表或考试安排已更新，请重新打开导出窗口。'), 409
            except Exception:
                logging.exception('读取导出所需的自习计划失败')
                return jsonify(success=False, message='暂时无法读取自习安排，请稍后重试导出。'), 503

        return {'success': True, 'data': schedule, 'account': user['username']}

    return _calendar_response(user, 'schedule', read)


@data_bp.route('/api/update_schedule', methods=['POST'])
@require_login
def api_update_schedule(user):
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
    def read(config):
        exams = get_exams(user['username'], verify_empty=config)
        payload = {
            'success': True,
            'exams': exams or [],
            'account': user['username'],
            'semester_start': config.get('semester_start', ''),
            'cache_stale': is_calendar_cache_stale(user['username'], 'exams', config),
        }
        if not exams:
            payload['empty_verified'] = exams is not None and not payload['cache_stale']
        return payload

    return _calendar_response(user, 'exams', read)


@data_bp.route('/api/update_exams', methods=['POST'])
@require_login
def api_update_exams(user):
    try:
        from urp import URP_query

        username = user['username']
        current_url = get_current_urp_url()
        urp = URP_query(current_url, username)
        exams_data = urp.exam_cx()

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


def _academic_account_matches(user):
    """识别仍显示上个账号的旧页面。账号身份仅以服务端的设备绑定为准。"""
    expected = request.headers.get('X-Academic-Account')
    return expected is None or unquote(expected) == user['username']


@data_bp.route('/api/unevaluated_courses', methods=['GET'])
@require_member_login('basic', verify_on_return=False)
def api_unevaluated_courses(user):
    if not _academic_account_matches(user):
        return jsonify(success=False, message='账号已切换，请重新加载网页后再查询。'), 409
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
@require_member('basic')
def api_evaluation(user):
    if not _academic_account_matches(user):
        return jsonify(success=False, message='账号已切换，请重新加载网页并核对待评课程。'), 409
    data = request.get_json(silent=True)
    courses = data.get('courses') if isinstance(data, dict) else None
    try:
        batch = EvaluationBatch(courses)
    except ValueError as error:
        return jsonify(success=False, message=str(error))

    # 重登录及续办期间同样持锁，避免另一个页面在两次尝试之间启动第二个批次。
    username = user['username']
    try:
        with evaluation_lock(username), academic_write_scope(user):
            result = _run_with_urp_session(
                user, get_current_urp_url(), lambda: batch.submit(username), verify_on_return=False,
            )
    except CourseSelectionInProgressError as error:
        return jsonify(success=False, message=str(error), completed=0, total=len(courses)), 409
    if isinstance(result, tuple):
        success, message = result
        payload = dict(success=success, message=message)
    else:
        # 登录失败时保留认证层的提示及可重试标记。
        payload = result.get_json()
    if batch.completed and not payload['success']:
        payload['message'] = f"已完成 {batch.completed}/{len(courses)} 门课程。{payload['message']}"
    return jsonify(**payload, completed=batch.completed, total=len(courses))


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
        return jsonify(success=False, message=message, needs_verification=is_submit or is_drop)
    if is_submit or is_drop:
        operation = '选课' if is_submit else '退课'
        return jsonify(success=False, needs_verification=True,
                       message=f'{operation}结果尚未确认，请先刷新已选课程核对，避免重复操作。')
    if isinstance(exc, requests.RequestException):
        return jsonify({'success': False, 'message': '暂时无法连接教务系统，请稍后重试。'})
    return jsonify({'success': False, 'message': f'{action_label}失败，请稍后重试。'})


def _course_session(view):
    """同一账号在整个教务选课会话内互斥，重登录时不能插入第二个请求。"""
    @require_member('basic')
    @wraps(view)
    def wrapped(user):
        if not _academic_account_matches(user):
            return jsonify(success=False, message='账号已切换，请重新加载网页后核对已选课程。'), 409
        try:
            with academic_write_scope(user, selection=True):
                return _run_with_urp_session(user, get_current_urp_url(), lambda: view(user),
                                             verify_on_return=False)
        except CourseSelectionInProgressError as exc:
            return jsonify(success=False, message=str(exc), needs_verification=True), 409
    return wrapped


@data_bp.route('/api/course_selection/overview', methods=['GET'])
@_course_session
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
    except (URPSessionExpiredError, CourseSelectionInProgressError):
        raise
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('获取可选课程', e)


@data_bp.route('/api/course_selection/filter', methods=['POST'])
@_course_session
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
    except (URPSessionExpiredError, CourseSelectionInProgressError):
        raise
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('筛选课程', e)


@data_bp.route('/api/course_selection/submit', methods=['POST'])
@_course_session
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
            form_values=payload.get('form_values') if isinstance(payload.get('form_values'), dict) else None,
            page=payload.get('page'),
            request_id=req_id,
        )
        return jsonify({
            'success': True,
            'selected_ok': bool(result.get('selected_ok')),
            'needs_verification': bool(result.get('needs_verification')),
            'messages': result.get('messages') or [],
            'data': result.get('overview'),
        })
    except (URPSessionExpiredError, CourseSelectionInProgressError):
        raise
    except CourseWriteUnconfirmed as e:
        return jsonify(success=False, message=str(e), needs_verification=True)
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('选课提交', e, request_id=req_id, is_submit=True)


@data_bp.route('/api/course_selection/selected', methods=['GET'])
@_course_session
def api_course_selection_selected(user):
    try:
        data = get_selected_courses_readonly(user['username'])
        return jsonify({'success': True, 'data': data})
    except (URPSessionExpiredError, CourseSelectionInProgressError):
        raise
    except ValueError:
        return jsonify(success=False, message='无法确认已选课程列表，请稍后刷新核对。')
    except Exception as e:
        return _course_selection_error_response('获取已选课程', e)


@data_bp.route('/api/course_selection/drop', methods=['POST'])
@_course_session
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
            course_seq=str(payload.get('course_seq') or '').strip(),
            request_id=req_id,
        )
        return jsonify({
            'success': True,
            'dropped_ok': bool(result.get('dropped_ok')),
            'needs_verification': bool(result.get('needs_verification')),
            'messages': result.get('messages') or [],
            'data': result.get('selected'),
        })
    except (URPSessionExpiredError, CourseSelectionInProgressError):
        raise
    except CourseWriteUnconfirmed as e:
        return jsonify(success=False, message=str(e), needs_verification=True)
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        return _course_selection_error_response('退课', e, request_id=req_id, is_drop=True)
