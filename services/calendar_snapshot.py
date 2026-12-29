"""只校验当前绑定的本地日程版本，不保存用户数据或替代设备鉴权。"""
import hashlib
import json
import os
import stat

from services import urp_service


def _file_revision(path):
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError('日程文件不可用')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def study_source_version(username):
    """检测同一次响应中，教务原件和自习核验依据是否发生过切换。"""
    try:
        return tuple(_file_revision(urp_service.user_data_file(username, name)) for name in (
            'schedule.json', 'exams.json', '.study-exams.json', '.exams.failed', 'daily_exams.json'))
    except OSError:
        return None


def calendar_version(user, kind, config):
    username = user['username']
    if (user.get('temporary') or urp_service.current_temporary_session(username)
            or not user.get('device_id') or not user.get('bind_time')):
        return None
    # 响应字段或归一化规则改变时一并升级格式版本。
    fields = ['calendar-v1', kind, username, user['device_id'], str(user['bind_time']),
              config.get('semester_start'), config.get('semester_cache_reset_at_ns')]
    if kind == 'schedule':
        fields.append(urp_service.get_schedule_period_times(username))
        names = ('schedule.json', 'schedule_reference.json', 'exams.json')
    else:
        # 考试弹窗的空表核验还依赖当日和更新标记，不能跨日或失败后沿用旧结论。
        from services.exam_cache_service import exam_today
        fields.append(exam_today().isoformat())
        names = ('exams.json', '.exams.failed', 'daily_exams.json')
    try:
        fields.extend(_file_revision(urp_service.user_data_file(username, name)) for name in names)
    except OSError:
        return None
    return hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()


def complete_calendar_read(username, data):
    """旧读取函数在 I/O 或解析失败时也返回空值，不能将这些降级结果固化。"""
    try:
        if ('schedule' in data and not data['schedule_cached'] and not data['schedule_reference']
                and _file_revision(urp_service.user_data_file(username, 'schedule_reference.json'))):
            return False
        if not data['exams']:
            if 'empty_verified' in data:
                return data['empty_verified']
            path = urp_service.user_data_file(username, 'exams.json')
            if _file_revision(path):
                with open(path, encoding='utf-8') as handle:
                    raw = json.load(handle)
                return raw == [] or (isinstance(raw, dict) and all(rows == [] for rows in raw.values()))
        return True
    except (OSError, ValueError):
        return False
