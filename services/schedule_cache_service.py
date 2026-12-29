"""按请求顺序发布当前课表和历年参考课表。"""

import json
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from services.config_service import _config_file_lock
from services.temporary_session_service import current_temporary_session, get_temporary_session


def _published(marker):
    try:
        value = int(marker.read_text(encoding='ascii'))
        return value if value > 0 else None
    except FileNotFoundError:
        return 0
    except ValueError:
        return None  # 已损坏与首次查询不同，阻止仍在抓取的旧请求当成无发布。


@contextmanager
def _staged_json(directory, data):
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.schedule-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        yield temporary
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class ScheduleUpdate:
    username: str
    session_id: Optional[str]
    target: Path
    semester: dict
    started: int
    previous: Optional[int]

    @property
    def marker(self):
        return self.target.with_name('.schedule.generation')

    def _check_session(self, username):
        session = current_temporary_session(username)
        if username != self.username or self.session_id != (session and session['session_id']):
            raise RuntimeError('课表查询账号或会话已变更，请重新查询。')
        if session and session.get('device_id'):
            # 请求上下文可能仍保留已退出或被替换的会话。查库时不能持配置锁。
            session = get_temporary_session(session['device_id'])
            if not session or session['session_id'] != self.session_id or session['username'] != username:
                raise RuntimeError('临时会话已失效，请重新登录。')
        if session and session.get('expires_at', float('inf')) <= time.time():
            raise RuntimeError('临时会话已失效，请重新登录。')
        return session

    def publish(self, username, data, *, reference=False, only_if_empty=False):
        target = self.target.with_name('schedule_reference.json') if reference else self.target
        # 临时会话退出时目录会被清理，不能用迟到的响应重建目录。
        if self.session_id is None:
            target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _staged_json(target.parent, data) as temporary, _staged_json(target.parent, self.started) as generation:
                session = self._check_session(username)
                # 与学期切换、自习提交共用跨进程锁。抓取、序列化和查库均在锁外。
                with _config_file_lock():
                    self._commit(target, temporary, generation, session, only_if_empty)
        except FileNotFoundError:
            self._check_session(username)
            raise

    def _commit(self, target, temporary, generation, session, only_if_empty):
        from services.urp_service import get_config, read_raw_schedule

        latest = _published(self.marker)
        if latest != self.previous and (not latest or latest >= self.started):
            raise RuntimeError('已有更新的课表查询，请刷新查看。')
        config = get_config(fresh=True)
        if any(config.get(key) != value for key, value in self.semester.items()):
            raise RuntimeError('学期已变更，请重新更新课表。')
        if only_if_empty and latest != self.previous and any(read_raw_schedule(self.username, config).values()):
            raise RuntimeError('已有完整课表，请刷新查看。')
        if session and session.get('expires_at', float('inf')) <= time.time():
            raise RuntimeError('临时会话已失效，请重新登录。')
        # 先原子替换代次。写满磁盘时仍保留上一次成功的标记，不能让迟到请求越过它。
        os.replace(generation, self.marker)
        try:
            os.replace(temporary, target)
        except OSError:
            if latest:
                with _staged_json(target.parent, latest) as rollback:
                    os.replace(rollback, self.marker)
            else:
                self.marker.unlink(missing_ok=True)
            raise


def begin_schedule_update(username, session_id, path):
    from services.urp_service import get_config

    session = current_temporary_session(username)
    if session_id != (session and session['session_id']):
        raise RuntimeError('课表查询账号或会话已变更，请重新查询。')
    target = Path(path)
    # 仅记录已发布的代次，后发请求失败时仍允许先发请求成功。
    # 上次启动留下的单调时钟值仅用于识别本次查询期间是否有发布。
    with _config_file_lock():
        started = time.monotonic_ns()
        config = get_config()
        semester = {key: config.get(key) for key in ('semester_start', 'semester_cache_reset_at_ns')}
        previous = _published(target.with_name('.schedule.generation'))
        return ScheduleUpdate(username, session_id, target, semester, started, previous)
