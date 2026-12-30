"""同机按账号串行化教务写入。独立锁文件始终保留，原子替换的记录不含账号或课程明文。"""
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

from constants import DATA_DIR
from database import get_db
from services.user_service import binding_is_current
from urp.course_selection import CourseWriteUnconfirmed
from urp.login import URPSessionExpiredError

STATE_DIR = Path(DATA_DIR) / 'course-writes'
TTL = 15
# 仅同一进程、线路及会话可以复用完整列表，跨进程只共享结果标志。
_responses = {}
_response_lock = threading.Lock()
_active_request = ContextVar('academic_write_request', default=None)


class CourseSelectionInProgressError(RuntimeError):
    """请求冲突或上次写入尚未确认。"""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@contextmanager
def _account_lock(account, message='已有选课或退课请求正在进行中，请等待本次结果返回。'):
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 每次单独打开，同一进程的并发线程也不能共用文件描述符。
    with (STATE_DIR / (account + '.lock')).open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise CourseSelectionInProgressError(message) from exc
        yield


def evaluation_lock(username):
    """评教和选退课互不占用对方的锁，同一账号所有线路和会话共用一把评教锁。"""
    return _account_lock('evaluation-' + _digest(username), '评教正在进行中，请等本次评教结束后再查询。')


@contextmanager
def academic_write_scope(user, *, selection=False):
    """选课入口、筛选和选退课会改变同一个教务会话，锁覆盖预读、重登录和写入。"""
    account = _digest(user['username']) if selection else None
    with _account_lock(account) if selection else nullcontext():
        token = _active_request.set((user, account))
        try:
            yield
        finally:
            _active_request.reset(token)


def check_write_binding():
    """每一次不可撤销的请求前用新事务复核原绑定，不在网络等待期间持有数据库锁。"""
    active = _active_request.get()
    if active is None:
        return  # 非 Web 调用，例如独立 HTML 解析器
    with get_db() as conn:
        if not binding_is_current(conn, active[0]):
            raise ValueError('账号已切换或登录已失效，请重新加载网页并核对结果。')


def _storage_lock(account):
    # Web 已在登录前获取锁。直接调用服务时仍必须串行化。
    active = _active_request.get()
    return nullcontext() if active and active[1] == account else _account_lock(account)


def _save(path, records):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(records, out)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _remember(key, timestamp, result):
    with _response_lock:
        for old_key, (stamp, _) in list(_responses.items()):
            if not 0 <= timestamp - stamp < TTL:
                del _responses[old_key]
        if len(_responses) >= 512:
            del _responses[next(iter(_responses))]
        _responses[key] = timestamp, dict(result)


def _load(path):
    try:
        records = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    now = time.time()
    # 15 秒仅适用于已完成的请求。未确认的记录不能因准备耗时、进程退出或时钟回拨而失效。
    return {key: row for key, row in records.items()
            if 'ok' not in row or 0 <= now - row['at'] < TTL}


def verified_selection_read(username, read):
    """核对操作和写入共用同一把锁，禁止用写入前发出的查询解除待核对状态。"""
    account = _digest(username)
    with _storage_lock(account):
        data = read()
        if not data.get('verified'):
            raise ValueError('无法确认已选课程列表，请稍后刷新核对。')
        check_write_binding()
        path = STATE_DIR / (account + '.json')
        records = _load(path)
        if records:
            groups = {_digest(section['title']) for section in data.get('sections', [])
                      if section.get('title')}
            for row in records.values():
                if 'ok' not in row and 'drop_group' in row and row['drop_group'] not in groups:
                    raise CourseSelectionInProgressError('缺少退课时的课程分组，请稍后刷新已选课程核对。')
            for row in records.values():
                row.pop('latest', None)
                if 'ok' not in row:
                    # 只读核对不代表先前的写入成功。同编号迟到时也不能重发。
                    row.update(at=time.time(), checked=True, ok=False)
            _save(path, records)
        return data


def guarded_write(username, action, request_id, payload, perform, *, session_key):
    account = _digest(username)
    request_id = str(request_id or '').strip()
    with _storage_lock(account):
        path = STATE_DIR / (account + '.json')
        records = _load(path)
        if any('ok' not in row for row in records.values()):
            raise CourseSelectionInProgressError('上次选退课结果尚未确认，请先刷新已选课程核对。')

        key, signature = _digest([action, request_id]), _digest(payload)
        session = session_key()
        response_key = (session, key, signature)
        field = 'selected_ok' if action == 'submit' else 'dropped_ok'
        if request_id and key in records:
            record = records[key]
            if record['payload'] != signature:
                raise CourseSelectionInProgressError('请求编号已用于其他课程参数，请刷新后重试。')
            if record.get('checked'):
                raise CourseSelectionInProgressError('该请求已结束，请以最新的已选课程为准。')
            if record.get('latest') and session is not None:
                with _response_lock:
                    cached = _responses.get(response_key)
                    if cached is not None and cached[0] == record['at']:
                        return dict(cached[1])
            # 新操作或重新核对后不能拿历史响应覆盖新列表，也不跨会话传递旧表单和退课链接。
            return {field: record['ok'], 'messages': ['该请求已处理，请刷新已选课程核对最新结果。']}

        for row in records.values():
            row.pop('latest', None)
        # 写入前落盘，无编号的旧页面也要防止请求中断后直接重发。
        records[key] = {'at': time.time(), 'payload': signature}
        _save(path, records)

        def record_drop_group(title):
            # 在发出退课请求前持锁落盘，超时或进程退出后仍能按原分组核对。
            records[key]['drop_group'] = _digest(title)
            _save(path, records)

        try:
            result = perform(record_drop_group) if action == 'drop' else perform()
        except CourseWriteUnconfirmed:
            raise
        except (URPSessionExpiredError, ValueError):
            # 只有准备阶段可以报参数错误或触发通用重新登录。写入后的异常保留待核对记录。
            del records[key]
            _save(path, records)
            raise
        if result.get('needs_verification'):
            return result
        if request_id:
            records[key].update(at=time.time(), ok=bool(result.get(field)), latest=True)
        else:
            del records[key]
        _save(path, records)
        if request_id and session is not None and session_key() == session:
            _remember(response_key, records[key]['at'], result)
        return result
