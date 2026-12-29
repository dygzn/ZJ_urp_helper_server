"""考试仅在对应账号、临时会话和学期仍有效时整份发布。"""

import hashlib
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from services.config_service import _config_file_lock, get_config
from services.personal_schedule_service import CHINA
from services.temporary_session_service import current_temporary_session, get_temporary_session, user_data_file


def exam_semester(config):
    return [config.get('semester_start'), config.get('semester_cache_reset_at_ns')]


def _published(marker):
    try:
        return int(marker.read_text(encoding='ascii'))
    except (FileNotFoundError, ValueError):
        return 0


def _study_key(target, semester, day):
    from services.calendar_snapshot import _file_revision

    # 路径已按账号和临时会话隔离；原件或更新状态变动后，旧核验立即失效。
    sources = ('exams.json', '.exams.generation', '.exams.failed', 'daily_exams.json')
    key = [os.path.abspath(target), semester, day, *(_file_revision(target.with_name(n)) for n in sources)]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _complete_slots(data):
    from services.classroom_service import exam_slots

    groups = list(data.values()) if isinstance(data, dict) else [data]
    if not all(isinstance(group, list) for group in groups):
        return None
    slots = list(exam_slots(data, strict=True))
    # 有记录但时间、星期或周次待定时不视为空表。
    return slots if len(slots) == sum(map(len, groups)) else None


def _study_snapshot(exams, key):
    # 只缓存核验所需的时段与地点，不重复持久化考试名称、科目或座位。
    slots = _complete_slots(exams)
    if slots is None:
        raise ValueError('考试安排尚未完整，无法核对自习时段。')
    rows = []
    for week, day, start, end, room in slots:
        row = dict(week=week, day=day,
                   time=f'{start//60:02}:{start%60:02}-{end//60:02}:{end%60:02}')
        if room:
            row.update(campus=room[0], building=room[1], room=room[2])
        rows.append(row)
    return {'key': key, 'exams': rows}


def _valid_markers(target, stat, semester, *, expected_day=None):
    for name in ('daily_exams.json', '.exams.failed'):
        marker = target.with_name(name)
        try:
            if marker.stat().st_mtime_ns < stat.st_mtime_ns:
                continue
            if name == '.exams.failed':
                return False
            previous = json.loads(marker.read_text(encoding='utf-8'))
            if not isinstance(previous, dict) or previous.get('semester') != semester:
                return False
            if 'retry_at' in previous:
                # 日更先写入旧文件编号，手动发布的新文件不继承上一代的失败。
                before = previous.get('before', stat.st_ino)
                if before == stat.st_ino:
                    return False
                if expected_day is not None:
                    retry = previous['retry_at']
                    if ('date' in previous or type(retry) not in (float, int)
                            or not 0 < retry < math.inf
                            or (before is not None and (type(before) is not int or before <= 0))):
                        return False
            elif expected_day is not None and previous.get('date') != expected_day:
                return False
        except FileNotFoundError:
            continue
        except ValueError:
            return False
    return True


def exam_today():
    return datetime.now(CHINA).date()


def current_empty_cache(stream, config):
    """核对已解析的空表对应的同一个文件，不借用自习专用快照。"""
    stat = os.fstat(stream.fileno())
    today = exam_today()
    return (stat.st_mtime_ns >= int(config.get('semester_cache_reset_at_ns') or 0)
            and datetime.fromtimestamp(stat.st_mtime, CHINA).date() == today
            and _valid_markers(Path(stream.name), stat, exam_semester(config), expected_day=today.isoformat())
            and os.path.samestat(stat, os.stat(stream.name)))


def verified_slots(target, config, now):
    """只读核对；调用方在提交自习事务时可能已持有配置文件锁。"""
    target = Path(target)
    semester = exam_semester(config)
    day = now.date().isoformat()
    key = _study_key(target, semester, day)
    known = []
    try:
        with target.open(encoding='utf-8') as stream:
            stat = os.fstat(stream.fileno())
            if stat.st_mtime_ns >= int(config.get('semester_cache_reset_at_ns') or 0):
                data = json.load(stream)
                slots = _complete_slots(data)
                if (slots is not None and datetime.fromtimestamp(stat.st_mtime, now.tzinfo).date() == now.date()
                        and _valid_markers(target, stat, semester)):
                    return slots if key == _study_key(target, semester, day) else None
                # 原记录有待定或多个时段时，不能靠一次空响应解禁。
                if slots is None:
                    return None
                known = slots
    except FileNotFoundError:
        pass

    # 本次空响应不能抹掉日程表上仍然存在的本学期考试。
    with target.with_name('.study-exams.json').open(encoding='utf-8') as stream:
        snapshot = json.load(stream)
    if not isinstance(snapshot, dict) or snapshot.get('key') != key:
        return None
    slots = _complete_slots(snapshot.get('exams'))
    if slots is None or key != _study_key(target, semester, day):
        return None
    return list(dict.fromkeys(known + slots))


@dataclass(frozen=True)
class ExamUpdate:
    username: str
    target: Path
    semester: list
    started: int
    previous: int
    study_day: str = ''
    study_key: str = ''

    @property
    def marker(self):
        return self.target.with_name('.exams.generation')

    def check_session(self, username):
        if self.username != username or self.target != Path(user_data_file(username, 'exams.json')):
            raise RuntimeError('考试查询账号或会话已变更，请重新查询。')
        session = current_temporary_session(username)
        if session:
            # 请求上下文中的副本可能已失效，提交时再次核实设备当前的临时会话。
            if session.get('device_id'):
                active = get_temporary_session(session['device_id'])
                if not active or active['session_id'] != session['session_id'] or active['username'] != username:
                    raise RuntimeError('临时会话已失效，请重新登录。')
            if session.get('expires_at', float('inf')) <= time.time():
                raise RuntimeError('临时会话已失效，请重新登录。')

    def record_failure(self):
        if self.study_day:
            return  # 自习有独立退避记录，不更改普通考试查询状态。
        # 只标记本次请求看到的版本。慢请求失败不能作废已经发布的新结果。
        try:
            with _config_file_lock():
                if self.target.parent.is_dir() and _published(self.marker) == self.previous:
                    self.target.with_name('.exams.failed').touch()
        except OSError:
            pass  # 不能遮蔽原始查询异常。

    def publish(self, username, exams):
        if self.study_day:
            exams = _study_snapshot(exams, self.study_key)
        # 不创建父目录，临时用户在抓取中途退出时不能恢复旧会话目录。
        try:
            fd, temporary = tempfile.mkstemp(dir=self.target.parent, prefix='.exams-', suffix='.tmp')
        except FileNotFoundError:
            self.check_session(username)
            raise
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(exams, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            # 先完成可能较慢的落盘和会话查询，避免持全局锁等待数据库。
            self.check_session(username)
            # 与后台切换学期使用同一把跨进程锁，仅保护代次、学期检查及替换。
            with _config_file_lock():
                latest = _published(self.marker)
                if latest != self.previous and latest >= self.started:
                    raise RuntimeError('已有更新的考试查询，请刷新查看。')
                if exam_semester(get_config(fresh=True)) != self.semester:
                    raise RuntimeError('学期已变更，请重新更新考试安排。')
                if self.study_day:
                    if _study_key(self.target, self.semester, self.study_day) != self.study_key:
                        raise RuntimeError('考试已变更，请重新核对自习计划。')
                    os.replace(temporary, self.target.with_name('.study-exams.json'))
                    return
                self.marker.write_text(str(self.started), encoding='ascii')
                try:
                    os.replace(temporary, self.target)
                    try:
                        self.target.with_name('.exams.failed').unlink(missing_ok=True)
                    except OSError:
                        pass
                except OSError:
                    self.marker.write_text(str(latest), encoding='ascii')
                    raise
        finally:
            Path(temporary).unlink(missing_ok=True)


def begin_exam_update(username, semester=None, *, study_day=''):
    target = Path(user_data_file(username, 'exams.json'))
    if semester is None:
        semester = exam_semester(get_config())
    # 同机进程共享单调时钟。只比较本次查询期间发生的发布，忽略上次系统启动的旧时钟。
    # 后发请求失败或取消时，不作废此前仍在进行的有效查询。
    with _config_file_lock():
        return ExamUpdate(username, target, semester, time.monotonic_ns(),
                          _published(target.with_name('.exams.generation')), study_day,
                          _study_key(target, semester, study_day) if study_day else '')
