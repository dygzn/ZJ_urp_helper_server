"""只合并前台正在执行的同一份成绩页面读取。解析、鉴权、恢复和快照仍归各请求。"""
from collections import Counter
from concurrent.futures import Future, wait
from contextlib import contextmanager
import copy
import hashlib
import os
import threading
import time

from flask import has_request_context, request
import requests

from services.config_service import get_config
from services.temporary_session_service import current_temporary_session


class GradeReadBusy(requests.RequestException):
    """本机队列已超出请求预算，不应将学校线路或账号标为失效。"""


_condition = threading.Condition()
_active = Counter()
_pending = {}
_limit = max(1, int(os.environ.get('URP_GRADE_MAX_IN_FLIGHT', '8')))


@contextmanager
def _capacity(route, primary, deadline, key=None):
    """先分配线路名额，再登记共享读取。排队的辅助查询不能阻塞享有预留名额的主查询。"""
    limit = _limit if primary else max(1, _limit - 1)
    if key is None:
        key = object()
    with _condition:
        # 本地排队至多消耗一秒和调用方剩余预算的 20%，不将拥堵转嫁为线路超时。
        budget = min(1.0, (deadline - time.monotonic()) * .2)
        if not _condition.wait_for(lambda: key in _pending or _active[route] < limit, timeout=budget):
            raise GradeReadBusy('查询繁忙，请稍后重试')
        pending = _pending.get(key)
        if pending is None:
            _pending[key] = pending = Future()
            _active[route] += 1
            _condition.notify_all()
            leader = True
        else:
            leader = False
    try:
        yield pending, leader
    finally:
        if leader:
            with _condition:
                del _pending[key]
                _active[route] -= 1
                if not _active[route]:
                    del _active[route]
                _condition.notify_all()


def _cookie_state(session):
    # 同一查询的前一页可能更换了会话。只在本次调用内比较，不把 Cookie 放入共享键。
    return tuple((c.domain, c.path, c.name, c.value) for c in session.cookies)


def read_grade_page(query, method, url, options, fetch):
    """返回不可变的 (页面文本, 字节数)。显式调用点限定成绩读取，不按 HTTP 动词猜测。"""
    from urp.login import _request_timeout
    if not has_request_context() or not (
        request.path.startswith(('/api/grades/', '/api/wechat/grades/'))
        or request.path == '/api/wechat/semesters'
    ):
        return fetch()
    if not getattr(query, '_cookie_version', ''):
        return fetch()
    session = current_temporary_session(query.account)
    transport = getattr(query.x, '_urp_transport_state', {})
    config = get_config()
    if query._session_id != (session and session['session_id']):
        raise RuntimeError('查询会话已切换，请重新查询')
    before = _cookie_state(query.x)
    timeout = options.get('timeout', 10)
    deadline = time.monotonic() + _request_timeout(timeout)
    key = (query.account, session and session['session_id'], query._cookie_version,
           query.url, transport.get('mode'), transport.get('allow_v5vpn_fallback'),
           str(config.get('semester_start')), str(config.get('semester_cache_reset_at_ns')),
           hashlib.sha256(repr(before).encode()).digest(),
           method, url, tuple(sorted(options.get('params', {}).items())),
           tuple(sorted(options.get('data', {}).items())), timeout)
    primary = request.path.endswith(('/latest_summary', '/current', '/by_semester'))
    with _capacity(query.url, primary, deadline, key) as (pending, leader):
        if leader:
            shared = failure = None
            try:
                result = fetch()
                if before == _cookie_state(query.x):
                    shared = result
                return result
            except requests.RequestException as exc:
                failure = exc
                raise
            finally:
                pending.set_result((shared, failure))

        done, _ = wait([pending], timeout=deadline - time.monotonic())
        if not done:
            raise GradeReadBusy('等待成绩查询超时，请稍后重试')
        shared, failure = pending.result()
        if failure is not None:
            raise copy.copy(failure)
        if shared is not None:
            return shared

    # 响应更换了会话时，等待者必须在自己的 Session 上执行，不能复制别人的 Cookie。
    with _capacity(query.url, primary, deadline):
        remaining = deadline - time.monotonic()
        if remaining < min(.5, timeout * .5):
            raise GradeReadBusy('查询繁忙，请稍后重试')
        options['timeout'] = remaining
        return fetch()
