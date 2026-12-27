"""考试仅在对应账号、临时会话和学期仍有效时整份发布。"""

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from services.config_service import _config_file_lock, get_config
from services.temporary_session_service import current_temporary_session, get_temporary_session, user_data_file


def exam_semester(config):
    return [config.get('semester_start'), config.get('semester_cache_reset_at_ns')]


def _published(marker):
    try:
        return int(marker.read_text(encoding='ascii'))
    except (FileNotFoundError, ValueError):
        return 0


@dataclass(frozen=True)
class ExamUpdate:
    username: str
    target: Path
    semester: list
    started: int
    previous: int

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

    def publish(self, username, exams):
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
                self.marker.write_text(str(self.started), encoding='ascii')
                try:
                    os.replace(temporary, self.target)
                except OSError:
                    self.marker.write_text(str(latest), encoding='ascii')
                    raise
        finally:
            Path(temporary).unlink(missing_ok=True)


def begin_exam_update(username, semester=None):
    target = Path(user_data_file(username, 'exams.json'))
    if semester is None:
        semester = exam_semester(get_config())
    # 同机进程共享单调时钟。只比较本次查询期间发生的发布，忽略上次系统启动的旧时钟。
    # 后发请求失败或取消时，不作废此前仍在进行的有效查询。
    with _config_file_lock():
        return ExamUpdate(username, target, semester, time.monotonic_ns(),
                          _published(target.with_name('.exams.generation')))
