"""
URP 教务系统交互服务
"""
import copy
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import requests
from concurrent.futures import Future, wait
from contextvars import ContextVar
from weakref import WeakValueDictionary
from contextlib import contextmanager
from datetime import datetime, timedelta
from flask import current_app, g, has_request_context, request
from services.personal_schedule_service import school_schedule, decode_school_schedule, parse_time, CHINA
from database import get_db
from services.config_service import (
    get_config, get_current_urp_url, get_urp_routing, load_json_file, normalize_urp_url,
    set_request_urp_url, urp_login_candidates, urp_url_fingerprint, use_config_snapshot,
)
from services import urp_routing_store
from services.temporary_session_service import current_temporary_session, get_temporary_session, user_data_file
from urp.session_store import (
    delete_user_cookies, save_user_cookies,
    user_cookie_exists, user_cookie_path, user_cookie_version,
)
from urp.login import (
    URPSessionExpiredError, UpstreamUnavailableMessage,
    _LOGIN_FAILURE_MESSAGES, _limit_login_deadline,
    _request_timeout, _with_login_budget,
)

OFFLINE_LOGIN_MESSAGE = '已登录教务助手。教务系统暂不可用，实时查询和更新请稍后重试。'
INTERACTIVE_LOGIN_TIMEOUT = 3.0
_interactive_login_slots = threading.BoundedSemaphore(4)
_LOGIN_TIMEOUT_MESSAGE = '学校教务系统响应超时，请稍后重试。'
_NO_LOGIN_ROUTE = UpstreamUnavailableMessage('当前没有可用的教务线路，请稍后重试。')


class AllLoginRoutesUnavailable(UpstreamUnavailableMessage):
    """当前模式下所有启用线路已确认不可用，允许核对已保存凭据。"""

# 登录状态按学号及 URL 隔离；临时会话不共享持久登录缓存。
_login_cache = {}
# 持有者和等待者保留锁的强引用；最后一个请求结束后回收锁及其键。
_login_locks = WeakValueDictionary()
_login_locks_guard = threading.Lock()
_login_failures = {}
LOGIN_SHORT_TTL = 30
LOGIN_FAILURE_TTL = 5
LOGIN_CACHE_LIMIT = 4096
LOGIN_CACHE_TTL = 120
_auto_update_state_lock = threading.Lock()
_auto_update_running = set()
_auto_update_next = {}
AUTO_UPDATE_MAX_WORKERS = 4
_auto_update_context = threading.local()
_BACKGROUND_URP_ISOLATED = ContextVar('urp_background_urp_isolated', default=False)


@contextmanager
def isolate_background_urp_traffic():
    """隔离后台轮询流量，避免偶发超时误触发前台教务线路隔离。"""
    token = _BACKGROUND_URP_ISOLATED.set(True)
    try:
        yield
    finally:
        _BACKGROUND_URP_ISOLATED.reset(token)


class _LoginDetails(dict):
    def __init__(self, cookies=None, relogged=False, url=None):
        super().__init__(cookies or {})
        self.relogged = relogged
        self.url = url


def _login_key(username, url):
    return username, urp_url_fingerprint(url)


def _status_key(username, url):
    key = _login_key(username, url)
    temporary = current_temporary_session(username)
    return key + (temporary['session_id'],) if temporary else key


def _get_login_lock(key):
    with _login_locks_guard:
        lock = _login_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _login_locks[key] = lock
        return lock


@contextmanager
def _hold_login_lock(key):
    # 本地强引用覆盖持有和等待阶段；闲置锁由弱引用注册表自动回收。
    lock = _get_login_lock(key)
    acquired = lock.acquire(timeout=8)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def invalidate_login_cache(username, url=None, *, failed_version=None):
    if failed_version is not None and user_cookie_version(username, url) != failed_version:
        return
    fingerprint = urp_url_fingerprint(url) if url is not None else None
    with _login_locks_guard:
        for cache in (_login_cache, _login_failures):
            for key in list(cache):
                if key[0] == username and (fingerprint is None or key[1] == fingerprint):
                    cache.pop(key, None)
    if url is not None:
        flag_grade_session(username, url, failed_version=failed_version)


def mark_login_verified(username, url=None):
    target_url = normalize_urp_url(url or get_current_urp_url())
    key = _status_key(username, target_url)
    now = time.time()
    _remember_login(key, now)
    _record_session_verified(username, target_url, now)
    with _login_locks_guard:
        _login_failures.pop(key, None)


def _remember_login(key, value, failure=False):
    now = time.time()
    with _login_locks_guard:
        cache = _login_failures if failure else _login_cache
        ttl = LOGIN_FAILURE_TTL if failure else LOGIN_CACHE_TTL
        for old_key, old in list(cache.items()):
            timestamp = old[0] if failure else old
            if now - timestamp >= ttl or now < timestamp:
                cache.pop(old_key, None)
        if len(cache) >= LOGIN_CACHE_LIMIT:
            cache.pop(next(iter(cache)))
        cache[key] = value


def _session_state_path(username, url):
    return user_cookie_path(username, url).with_suffix('.state.json')


def _read_session_state(username, url):
    try:
        payload = json.loads(_session_state_path(username, url).read_text(encoding='utf-8'))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_session_state(username, url, payload):
    path = _session_state_path(username, url)
    if not path.parent.is_dir():
        return
    descriptor = None
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix='.state-',
            suffix='.tmp',
            dir=str(path.parent),
            text=True,
        )
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            descriptor = None
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
        os.replace(temporary, path)
        temporary = None
    except OSError:
        logging.getLogger(__name__).warning('无法写入教务会话共享状态')
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                os.remove(temporary)
            except OSError:
                pass


def _record_session_verified(username, url, verified_at=None):
    version = user_cookie_version(username, url)
    if not version:
        return
    timestamp = time.time() if verified_at is None else verified_at
    _write_session_state(username, url, {
        'cookie_version': version,
        'verified_at': timestamp,
        'invalidated_version': '',
        'invalidated_at': 0,
    })


def flag_grade_session(username, url, *, failed_version=None):
    """拒绝跨进程复用异常页面对应的会话缓存，绝不误伤其他进程已写入的新 Cookie。"""
    key = _status_key(username, url)
    current_version = user_cookie_version(username, url)
    if not current_version:
        return
    # 若另一进程已完成重登并写入新版 Cookie，不能让迟到的旧异常把新版 Cookie 标废。
    if failed_version is not None and current_version != failed_version:
        return
    with _login_locks_guard:
        _login_cache.pop(key, None)
    now = time.time()
    state = _read_session_state(username, url)
    if state.get('invalidated_version') == current_version and state.get('invalidated_at', 0) >= now - 1:
        return
    _write_session_state(username, url, {
        'cookie_version': state.get('cookie_version', ''),
        'verified_at': state.get('verified_at', 0),
        'invalidated_version': current_version,
        'invalidated_at': now,
    })


def _has_fresh_login_cache(username, url, now):
    if not user_cookie_exists(username, url):
        return False
    ttl = LOGIN_SHORT_TTL if current_temporary_session(username) else LOGIN_CACHE_TTL
    disk_version = user_cookie_version(username, url)
    state = _read_session_state(username, url) if disk_version else {}
    if disk_version and state:
        if state.get('invalidated_version') == disk_version:
            return False
        shared_ts = state.get('verified_at')
        if (
            state.get('cookie_version') == disk_version
            and isinstance(shared_ts, (int, float))
            and 0 <= now - shared_ts < ttl
            and shared_ts >= state.get('invalidated_at', 0)
        ):
            _remember_login(_status_key(username, url), shared_ts)
            return True
    timestamp = _login_cache.get(_status_key(username, url))
    if timestamp is None or not 0 <= now - timestamp < ttl:
        return False
    if state and state.get('invalidated_at', 0) >= timestamp:
        return False
    return True


@contextmanager
def _hold_session_lock(username, url, key):
    """同账号的慢速探测和自动重登串行，锁内重新读取线路与磁盘 Cookie。"""
    with _hold_login_lock(key) as acquired:
        if not acquired or os.name != 'posix' or current_temporary_session(username):
            yield acquired
            return
        import fcntl
        # 只为持久账号加跨进程目录锁，避免在临时登录清理后重建目录。
        directory = user_cookie_path(username, url).parent.parent
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            try:
                if (
                    username
                    and not username.startswith('.')
                    and not any(c in username for c in '/\\:\0')
                    and directory.parent.is_dir()
                ):
                    directory.mkdir(mode=0o700, exist_ok=True)
                    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                else:
                    yield True
                    return
            except OSError:
                yield True
                return
        except OSError:
            yield False
            return
        try:
            try:
                wait_budget = _request_timeout(8)
            except requests.Timeout:
                yield False
                return
            until = time.monotonic() + wait_budget
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        yield False
                        return
                    time.sleep(0.05)
            yield True
        finally:
            os.close(fd)


def _login_failure(key, message, retryable=False, probe_uncertain=False):
    details = {'message': message}
    if retryable:
        details['retryable'] = True
    if probe_uncertain:
        details['probe_uncertain'] = True
    _remember_login(key, (time.time(), details), failure=True)
    return False, details


def _clear_session_cookies(urp):
    session = getattr(urp, 'x', None)
    cookies = getattr(session, 'cookies', None)
    if cookies is None:
        return
    for cookie in list(cookies):
        try:
            cookies.clear(cookie.domain, cookie.path, cookie.name)
        except KeyError:
            pass


def _reserve_login_route(candidates, tracked, source):
    if not candidates:
        return None, None
    if not tracked:
        return candidates[0], None
    try:
        lease = urp_routing_store.reserve_login(candidates, source=source)
        if lease:
            return lease.url, lease
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning('教务线路调度状态不可用')
    return None, None


def _settle_login_route(lease, success, message, *, release=True, transport=None):
    if lease is None:
        return
    if success:
        outcome = 'success'
    elif isinstance(message, UpstreamUnavailableMessage):
        outcome = 'timeout' if message.reason == 'timeout' else 'unavailable'
    elif message in (_LOGIN_FAILURE_MESSAGES['credentials'], _LOGIN_FAILURE_MESSAGES['captcha'], _LOGIN_FAILURE_MESSAGES['locked']):
        outcome = 'rejected'
    else:
        outcome = 'internal'
    try:
        urp_routing_store.settle_login(lease, outcome, release=release, transport=transport)
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning('无法结算教务线路统计')


def _release_login_route(lease):
    if lease is not None:
        try:
            urp_routing_store.release_login(lease)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning('无法释放教务线路占用，等待自动过期')


def mark_urp_query_route_unavailable(url, started_at, *, transport=None):
    if _BACKGROUND_URP_ISOLATED.get():
        return
    try:
        urp_routing_store.mark_route_unavailable(normalize_urp_url(url), started_at, transport=transport)
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning('无法记录教务数据查询的线路故障')


def _remember_login_route(username, lease):
    if lease is not None:
        try:
            urp_routing_store.remember_affinity(username, lease.url, lease.started_at)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning('无法保存教务会话线路')


def _session_urp_url(username, temporary, candidates, preferred):
    """探测已有会话时沿用产生 Cookie 的线路，真正重登时再分配。"""
    default = preferred if preferred in candidates else candidates[0]
    if len(candidates) == 1:
        return default
    if temporary:
        data = load_json_file(user_data_file(username, 'cookie.json'))
        origin = data.get('url_fingerprint') if isinstance(data, dict) else None
        return next((line for line in candidates if urp_url_fingerprint(line) == origin), default)
    try:
        line = urp_routing_store.get_affinity(username)
        if line in candidates:
            return line
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning('无法读取教务会话线路')
    if not user_cookie_exists(username, default):
        return next((line for line in candidates if user_cookie_exists(username, line)), default)
    return default


def _close_urp_session(urp):
    session = getattr(urp, 'x', None)
    close = getattr(session, 'close', None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


@contextmanager
def _lease_transport_context(target_url, lease, config=None):
    """按租约与当前非隔离通道集合配置传输层，禁止回退到隔离中的备用线路。"""
    from services.urp_transport import use_allowed_transports, use_forced_transport
    routing_cfg = (config.get('urp_routing') if isinstance(config, dict) else None) or get_urp_routing()
    mode = routing_cfg.get('transport', 'zerotier')
    forced = None
    allowed = None
    if mode in ('zerotier', 'v5vpn'):
        forced = mode
        allowed = (mode,)
    elif mode == 'auto':
        if lease is not None and lease.transport == 'v5vpn':
            forced = 'v5vpn'
            allowed = ('v5vpn',)
        else:
            try:
                available = urp_routing_store.get_available_transports(target_url, mode='auto')
            except (OSError, sqlite3.Error):
                available = ('zerotier', 'v5vpn')
            if lease is not None and lease.transport == 'zerotier':
                allowed = ('zerotier', 'v5vpn') if 'v5vpn' in available else ('zerotier',)
            elif available == ('v5vpn',):
                forced = 'v5vpn'
                allowed = ('v5vpn',)
            else:
                # 严格保留空集合 ()，禁止在无可用通道时隐式回退为 ('zerotier',)
                allowed = available
    with use_forced_transport(forced), use_allowed_transports(allowed):
        yield


def _actual_session_transport(urp, lease):
    from services.urp_transport import get_session_transport
    default = getattr(lease, 'transport', 'zerotier')
    session = getattr(urp, 'x', None)
    if session is None:
        return getattr(lease, 'transport', None)
    return get_session_transport(session, default=default)


def _try_interactive_login(username, password, candidates, tracked, source, deadline, config):
    from urp import URP_login
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _interactive_login_slots.acquire(timeout=remaining):
        return (False, _LOGIN_TIMEOUT_MESSAGE, None), None, None

    target_url, lease = _reserve_login_route(candidates, tracked, source)
    if not target_url:
        _interactive_login_slots.release()
        return (False, _NO_LOGIN_ROUTE, None), None, None

    pending = Future()
    helper = None

    def worker():
        nonlocal helper
        try:
            if time.monotonic() >= deadline:
                result = (False, _LOGIN_TIMEOUT_MESSAGE, None)
            else:
                with _limit_login_deadline(deadline), use_config_snapshot(config), _lease_transport_context(target_url, lease, config):
                    helper = URP_login(target_url, username, password, persist_cookies=False)
                    try:
                        result = helper.login()
                    finally:
                        helper.x.close()
        except Exception as exc:
            pending.set_exception(exc)
        else:
            pending.set_result(result)
        finally:
            _interactive_login_slots.release()

    generic_error = (False, '登录服务暂时出现异常，请稍后重试或联系管理员。', None)
    try:
        threading.Thread(target=worker, daemon=True, name='urp-interactive-login').start()
    except Exception:
        _interactive_login_slots.release()
        _settle_login_route(lease, False, None)
        logging.getLogger(__name__).warning('教务登录服务异常')
        return generic_error, target_url, lease

    done, _ = wait((pending,), timeout=max(0, deadline - time.monotonic()))
    if not done:
        message = _LOGIN_TIMEOUT_MESSAGE
        if (getattr(helper, 'waiting_for_upstream', False) is True
                or getattr(helper, 'upstream_timed_out', False) is True):
            message = UpstreamUnavailableMessage(message, reason='timeout')
        actual_transport = _actual_session_transport(helper, lease)
        _settle_login_route(lease, False, message, release=False, transport=actual_transport)
        pending.add_done_callback(lambda _: _release_login_route(lease))
        return (False, message, None), target_url, lease

    try:
        result = pending.result()
        if result[0] and time.monotonic() >= deadline:
            result = (False, _LOGIN_TIMEOUT_MESSAGE, None)
    except Exception:
        logging.getLogger(__name__).warning('教务登录服务异常')
        result = generic_error
    actual_transport = _actual_session_transport(helper, lease)
    _settle_login_route(lease, result[0], result[1], transport=actual_transport)
    return result, target_url, lease


def urp_login(username, password, persist_cookies=True, url=None):
    """在同一个截止时间内选线，仅在全部启用线路已确认故障时允许回退。"""
    deadline = time.monotonic() + INTERACTIVE_LOGIN_TIMEOUT
    preferred = normalize_urp_url(url or get_current_urp_url())
    candidates, tracked = urp_login_candidates(preferred)
    config = get_config()
    source = 'miniprogram' if has_request_context() and request.path.startswith('/api/wechat/') else 'web'
    remaining = list(candidates)
    message = _NO_LOGIN_ROUTE

    while remaining:
        result, target_url, lease = _try_interactive_login(
            username, password, remaining, tracked, source, deadline, config,
        )
        success, message, cookies = result
        if success:
            try:
                invalidate_login_cache(username, target_url)
                if persist_cookies:
                    save_user_cookies(username, target_url, cookies)
                    _remember_login_route(username, lease)
                    _record_session_verified(username, target_url)
                set_request_urp_url(target_url)
            except Exception:
                logging.getLogger(__name__).warning('无法保存教务登录会话')
                return False, '登录服务暂时出现异常，请稍后重试或联系管理员。', None
            return result
        if target_url is None:
            break
        if not isinstance(message, UpstreamUnavailableMessage):
            return result
        remaining.remove(target_url)
        if not message.retry_other_route or time.monotonic() >= deadline:
            break

    # 在本次请求中没有证实故障的线路，只能用仍有效的冷却记录补充确认。
    all_unavailable = bool(candidates) and not remaining
    if not all_unavailable and tracked and remaining:
        try:
            all_unavailable = urp_routing_store.all_routes_in_cooldown(remaining)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning('无法确认全部教务线路状态')
    if all_unavailable:
        return False, AllLoginRoutesUnavailable(str(message), reason=getattr(message, 'reason', 'unavailable')), None
    return False, message, None


@_with_login_budget
def check_login_status(username, password, cookies=None, url=None, *, failed_route=None, expired_cookie_version=None):
    """
    检查登录状态，如果未登录则重新登录
    返回: (is_logged_in: bool, cookies: dict)
    """
    from urp import URP_login

    preferred = normalize_urp_url(url or get_current_urp_url())
    candidates, tracked = urp_login_candidates(preferred)
    if not candidates:
        return False, {'message': _NO_LOGIN_ROUTE, 'retryable': True}
    temporary = current_temporary_session(username)
    target_url = _session_urp_url(username, temporary, candidates, preferred)
    set_request_urp_url(target_url)
    # 登录探测页可用不代表成绩接口可用。仅持久直连会话能换到其他受管线路。
    alternatives = [line for line in candidates if line != failed_route]
    switch = bool(failed_route == target_url and alternatives and not temporary
                  and password)
    key = _status_key(username, target_url)
    if not switch and _has_fresh_login_cache(username, target_url, time.time()):
        return True, _LoginDetails(url=target_url)

    with _hold_session_lock(username, target_url, key) as acquired:
        if not acquired:
            return False, {'retryable': True, 'message': '登录检查进行中，请稍后重试。'}
        if len(candidates) > 1:
            target_url = _session_urp_url(username, temporary, candidates, preferred)
            set_request_urp_url(target_url)
            key = _status_key(username, target_url)
        switch = switch and target_url == failed_route
        now = time.time()
        if not switch and _has_fresh_login_cache(username, target_url, now):
            return True, _LoginDetails(url=target_url)
        failed = _login_failures.get(key)
        if failed and 0 <= now - failed[0] < LOGIN_FAILURE_TTL:
            return False, dict(failed[1])

        current_version = user_cookie_version(username, target_url)
        skip_probe = bool(expired_cookie_version and current_version and current_version == expired_cookie_version)
        login_url, lease = _reserve_login_route(alternatives, tracked, 'automatic') if switch else (None, None)
        target_blocked = False
        if not login_url and get_urp_routing().get('transport') == 'auto':
            try:
                target_blocked = len(urp_routing_store.get_available_transports(target_url, mode='auto')) == 0
            except (OSError, sqlite3.Error):
                target_blocked = False
        urp = None
        if not login_url and not target_blocked:
            with _lease_transport_context(target_url, None):
                urp = URP_login(target_url, username, password, stored_password=True)
        if not login_url and not target_blocked and not skip_probe and urp.is_logined():
            verified_at = time.time()
            _remember_login(key, verified_at)
            _record_session_verified(username, target_url, verified_at)
            _login_failures.pop(key, None)
            cookies_dict = urp.x.cookies.get_dict()
            _close_urp_session(urp)
            return True, _LoginDetails(cookies_dict, url=target_url)

        if target_blocked:
            uncertain = True
        else:
            uncertain = False if skip_probe else (getattr(urp, 'login_check_uncertain', False) is True)
        if uncertain and temporary:
            probe_uncertain = True if target_blocked else bool(getattr(urp, 'probe_uncertain', False))
            _close_urp_session(urp)
            return _login_failure(
                key,
                '教务连接暂不可用，请稍后重试。',
                retryable=True,
                probe_uncertain=probe_uncertain,
            )
        if temporary:
            _close_urp_session(urp)
            return False, {}

        if not login_url:
            login_url, lease = _reserve_login_route(candidates, tracked, 'automatic')
            if not login_url:
                _close_urp_session(urp)
                return _login_failure(key, _NO_LOGIN_ROUTE, retryable=True)
            invalidate_login_cache(username, target_url)
            # 仅在明确失效时清理 Cookie。切换成绩线路不代表原登录失效。
            if not uncertain:
                delete_user_cookies(username, target_url)
        relogin_urp = None
        try:
            _close_urp_session(urp)
            with _lease_transport_context(login_url, lease):
                relogin_urp = URP_login(login_url, username, password, stored_password=True)
                _clear_session_cookies(relogin_urp)
                success, message, new_cookies = relogin_urp.login()
        except Exception:
            actual_transport = _actual_session_transport(relogin_urp, lease)
            _close_urp_session(relogin_urp)
            _settle_login_route(lease, False, None, transport=actual_transport)
            logging.getLogger(__name__).warning('教务重新登录异常')
            return _login_failure(key, '登录服务暂时出现异常，请稍后重试或联系管理员。', retryable=True)
        actual_transport = _actual_session_transport(relogin_urp, lease)
        final_cookies = new_cookies or relogin_urp.x.cookies.get_dict()
        _close_urp_session(relogin_urp)
        _settle_login_route(lease, success, message, transport=actual_transport)
        if not success:
            rejected = message in (
                _LOGIN_FAILURE_MESSAGES['credentials'],
                _LOGIN_FAILURE_MESSAGES['locked'],
            )
            retryable = (not rejected) and (uncertain or isinstance(message, UpstreamUnavailableMessage))
            return _login_failure(key, message, retryable=retryable)

        _remember_login_route(username, lease)
        set_request_urp_url(login_url)
        verified_at = time.time()
        _remember_login(_status_key(username, login_url), verified_at)
        _record_session_verified(username, login_url, verified_at)
        return True, _LoginDetails(final_cookies, relogged=True, url=login_url)


def _get_freshman_year():
    """返回当前最新一届新生的入学年份（4位整数）。
    每年 8 月份起换届：
      - 1–7 月：上一学年入学的新生（如 2026-03 → 2025）
      - 8–12 月：当年入学的新生（如 2026-09 → 2026）
    """
    now = datetime.now()
    return now.year if now.month >= 8 else now.year - 1


def _is_freshman(username):
    """判断用户是否属于最新一届新生（使用不同校区作息）。
    学号格式为 YY + 系科代码 + 流水号，前两位即入学年份（如 2415108133 → 24届）。
    """
    year = _get_freshman_year()
    if len(username) >= 2 and username[:2].isdigit():
        return int(username[:2]) == year % 100
    return False


def _parse_semester_start(value):
    """解析管理员配置的学期首周星期一，非法值返回 None。"""
    try:
        parsed = datetime.strptime(str(value or '').strip(), '%Y-%m-%d')
    except (TypeError, ValueError):
        return None
    return parsed if parsed.weekday() == 0 else None


def _home_event(kind, title, location, week, day, start, end, now):
    """用同一组左闭右开时间边界计算首页状态。已结束的安排只保留到当天午夜。"""
    if start > now:
        status = 'upcoming'
    elif end is None:
        # 仅知道开考时间时，不推测考试时长。
        return None
    elif now < end:
        status = 'current'
    elif end.date() == now.date():
        status = 'completed'
    else:
        return None
    return {
        'type': kind,
        'title': title,
        'location': location,
        'time': f'{start:%H:%M}-{end:%H:%M}' if end else f'{start:%H:%M}',
        'date': start.strftime('%Y-%m-%d'),
        'day': day,
        'week': week,
        'status': status,
        'countdown': max(0, math.ceil((start - now).total_seconds() / 60)),
        'remaining': max(0, math.ceil((end - now).total_seconds() / 60)) if end else None,
        'start_at': start.isoformat(),
        'end_at': end.isoformat() if end else None,
    }


def _build_upcoming_classes(schedule, semester_start, now, period_times, current_week=1, study_entries=()):
    """在展示层合并课程与已匹配的自习，保留精确的换室时刻。"""
    if not isinstance(schedule, dict):
        return {
            'courses': [],
            'completed': [],
            'label': '今日安排',
            'date': None,
            'current': None,
            'next': None,
            'next_time': None,
        }

    def week_number(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 10 ** 9

    def location_of(course):
        location = course.get('位置')
        if location:
            return str(location)
        return ''.join(str(course.get(key, '') or '') for key in ('校区', '教学楼', '教室')).strip()

    today = now.date()
    tomorrow = today + timedelta(days=1)
    entries = []
    tomorrow_classes = []
    completed = []

    def add_event(kind, title, location, week, day, start, end):
        if end <= start:
            return
        item = _home_event(kind, title, location, week, day, start, end, now)
        if not item:
            return
        if item['status'] == 'completed':
            completed.append(item)
        else:
            item['_start_dt'] = start
            if kind == 'class' and start.date() == tomorrow:
                tomorrow_classes.append(item)
            else:
                entries.append(item)

    for segment in study_entries:
        week, day = segment['week'], segment['day']
        date = semester_start + timedelta(days=(week - 1) * 7 + day - 1)
        add_event('study', '自习', segment['name'], week, day,
                  date + timedelta(minutes=segment['start']), date + timedelta(minutes=segment['end']))

    # 只需读到明天所在的教学周。保留先前周次里跨日、跨周的课程。
    last_relevant_week = max(current_week, (tomorrow - semester_start.date()).days // 7 + 1)
    for week_key in sorted(schedule.keys(), key=week_number):
        week = week_number(week_key)
        if week > last_relevant_week:
            break
        seen = set()
        for course in schedule.get(week_key) or []:
            if not isinstance(course, dict):
                continue
            if course.get('start_at') and course.get('end_at'):
                try:
                    course_start, course_end = parse_time(course['start_at']), parse_time(course['end_at'])
                except ValueError:
                    continue
                day = course_start.isoweekday()
                if now.tzinfo is None:
                    course_start = course_start.replace(tzinfo=None)
                    course_end = course_end.replace(tzinfo=None)
            else:
                try:
                    day = int(course.get('星期'))
                    period = int(course.get('节次'))
                    duration = max(1, int(course.get('节数', 1)))
                except (TypeError, ValueError):
                    continue
                if period not in period_times or not 1 <= day <= 7:
                    continue
                end_period = min(period + duration - 1, max(period_times))
                course_date = semester_start + timedelta(days=(week-1)*7+day-1)
                start_h, start_m = period_times[period][0]
                end_h, end_m = period_times[end_period][1]
                course_start = course_date.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
                course_end = course_date.replace(hour=end_h, minute=end_m, second=0, microsecond=0)

            if course_start.date() > tomorrow:
                continue
            location = location_of(course)
            dedup_key = course.get('event_id') or (
                course_start, course_end, course.get('课程名'), course.get('教师'), location)
            if dedup_key in seen or course_end <= course_start:
                continue
            seen.add(dedup_key)

            add_event('class', str(course.get('课程名') or '课程'), location,
                      week, day, course_start, course_end)

    # 上课中和课间都只看今天。先确定课程范围，再选 next，避免最后一节课中预告明天。
    if not any(item['type'] == 'class' for item in entries):
        entries.extend(tomorrow_classes)

    entries.sort(key=lambda item: item['_start_dt'])
    current_entries = [item for item in entries if item['status'] == 'current']
    current = max(current_entries, key=lambda item: item['_start_dt']) if current_entries else None
    future_entries = [item for item in entries if item['status'] == 'upcoming']
    next_class = future_entries[0] if future_entries else None

    today_entries = [item for item in entries if item['_start_dt'].date() == today or item['status'] == 'current']
    if today_entries:
        target_date = today
        label = '今日安排'
    else:
        future_dates = sorted({item['_start_dt'].date() for item in entries if item['_start_dt'].date() > today})
        target_date = future_dates[0] if future_dates else None
        label = '明日安排' if target_date == tomorrow else (
            f'{target_date.month}月{target_date.day}日安排' if target_date else '今日安排'
        )

    def public(item):
        if not item:
            return None
        return {key: value for key, value in item.items() if not key.startswith('_')}

    # 今天仍有自习时，也保留已经可以预告的全部明日课程。
    courses = [public(item) for item in entries
               if item['type'] == 'class' or item['_start_dt'].date() == target_date or item['status'] == 'current']
    public_next = public(next_class)
    if public_next:
        public_next['time_range'] = public_next['time']
        public_next['time'] = f"{public_next['date']} {public_next['time'].split('-')[0]}"

    return {
        'courses': courses,
        'completed': completed,
        'label': label,
        'date': target_date.isoformat() if target_date else None,
        'current': public(current),
        'next': public_next,
        'next_time': next_class['_start_dt'] if next_class else None,
    }


def get_schedule_period_times(username):
    return campus_period_times(_is_freshman(username))


def campus_period_times(gaochun):
    # 最新一届新生（另一校区）：45分钟/节，课间10分钟，大课间（2-3、6-7）15分钟
    # 上午 08:00 起，下午 13:30 起，晚上 18:30 起
    if gaochun:
        period_times = {
            1: ((8,  0),  (8, 45)),  2: ((8, 55),  (9, 40)),
            3: ((9, 55),  (10, 40)), 4: ((10, 50), (11, 35)),
            5: ((13, 30), (14, 15)), 6: ((14, 25), (15, 10)),
            7: ((15, 25), (16, 10)), 8: ((16, 20), (17, 5)),
            9: ((18, 30), (19, 15)), 10: ((19, 25), (20, 10)),
        }
    else:
        period_times = {
            1: ((8, 20), (9, 5)),   2: ((9, 15), (10, 0)),
            3: ((10, 15), (11, 0)), 4: ((11, 10), (11, 55)),
            5: ((14, 10), (14, 55)), 6: ((15, 5), (15, 50)),
            7: ((16, 5), (16, 50)), 8: ((17, 0), (17, 45)),
            9: ((19, 0), (19, 45)), 10: ((19, 55), (20, 40)),
        }

    return period_times


_HOME_EXAM_TIME = re.compile(
    r'([01]?\d|2[0-3])[:：]([0-5]\d)(?:\s*[-—–~～至]\s*([01]?\d|2[0-3])[:：]([0-5]\d))?'
)


def _home_exam_events(exams, semester_start, now, current_week):
    """读取按周缓存或旧版列表。仅返回今天和未来两周内有明确开始时间的场次。"""
    groups = exams.items() if isinstance(exams, dict) else [(None, exams)]
    horizon = now + timedelta(days=14)
    for group, records in groups:
        if not isinstance(records, list):
            continue
        for exam in records:
            if not isinstance(exam, dict):
                continue
            try:
                week = int(group if group is not None else exam.get('week') or exam.get('考试周次'))
                day = int(exam.get('考试星期') or exam.get('day'))
                if week < max(1, current_week) or not 1 <= day <= 7:
                    continue
                date = semester_start + timedelta(days=(week - 1) * 7 + day - 1)
            except (TypeError, ValueError, OverflowError):
                continue
            clock = str(exam.get('考试时间') or exam.get('time') or '').strip()
            match = _HOME_EXAM_TIME.fullmatch(clock)
            if not match:
                continue
            start = date.replace(hour=int(match[1]), minute=int(match[2]))
            end = date.replace(hour=int(match[3]), minute=int(match[4])) if match[3] else None
            if start > horizon or (end and end <= start):
                continue
            location = exam.get('位置') or exam.get('location') or ''.join(
                str(exam.get(zh) or exam.get(en) or '')
                for zh, en in [('校区', 'campus'), ('教学楼', 'building'), ('教室', 'room')])
            event = _home_event('exam', exam.get('课程') or exam.get('course') or '考试',
                                location, week, day, start, end, now)
            if event:
                seat = exam.get('座位号', exam.get('seat'))
                event['seat'] = str(seat) if seat is not None else ''
                event['time_range'] = event['time']
                event['time'] = f"{event['date']} {clock}"
                yield start, event


def get_urgent_event(username):
    """按北京时间汇总今日安排、下一项提醒及两周内的考试。"""
    from services.calendar_snapshot import study_source_version
    from services.study_service import ExamsUnverified, ScheduleUnverified, saved_study_entries

    source_version = study_source_version(username)
    exams_file = user_data_file(username, 'exams.json')
    config = get_config()
    schedule_cache_stale = is_calendar_cache_stale(username, 'schedule', config)
    exams_cache_stale = is_calendar_cache_stale(username, 'exams', config)
    semester_start_str = config.get('semester_start', '2026-03-02')
    semester_start = _parse_semester_start(semester_start_str)
    now = datetime.now(CHINA).replace(microsecond=0)
    if semester_start: semester_start = semester_start.replace(tzinfo=now.tzinfo)

    if semester_start:
        days_passed = (now - semester_start).days
        current_week = max(1, (days_passed // 7) + 1) if days_passed >= 0 else 0
    else:
        current_week = 0

    period_times = get_schedule_period_times(username)

    content = b'{}' if schedule_cache_stale else _read_schedule_content(username)
    has_courses, schedule = school_schedule(username, content, config, period_times)
    study_entries = []
    study_unavailable = study_unchecked = study_exams_unverified = False
    if semester_start and current_week <= 25:
        first_week = max(1, current_week)
        try:
            study_entries = saved_study_entries(
                username, config, first_week, 25,
                next_after=(current_week, now.isoweekday(), now.hour * 60 + now.minute))
        except ScheduleUnverified:
            study_unchecked = True
        except ExamsUnverified:
            study_exams_unverified = True
        except Exception:
            logging.getLogger(__name__).warning('自习提醒读取失败，继续显示教务安排')
            study_unavailable = True
    exams = load_json_file(exams_file) if semester_start and not exams_cache_stale else {}
    if study_entries and (source_version is None or source_version != study_source_version(username)):
        study_entries = []
        study_unavailable = True
    upcoming_info = _build_upcoming_classes(
        schedule,
        semester_start,
        now,
        period_times,
        current_week=current_week,
        study_entries=study_entries,
    ) if semester_start else {
        'courses': [],
        'completed': [],
        'label': '今日安排',
        'date': None,
        'current': None,
        'next': None,
        'next_time': None,
    }
    current_class = upcoming_info['current']
    next_class = upcoming_info['next']
    next_class_time = upcoming_info['next_time']

    completed = upcoming_info['completed']
    current_exams = []
    upcoming_exams = []
    next_exam = None
    next_exam_time = None

    if exams:
        for exam_time, exam_event in _home_exam_events(exams, semester_start, now, current_week):
            if exam_event['status'] == 'completed':
                completed.append(exam_event)
            elif exam_event['status'] == 'current':
                current_exams.append(exam_event)
            else:
                upcoming_exams.append(exam_event)
                if next_exam_time is None or exam_time < next_exam_time:
                    next_exam_time = exam_time
                    next_exam = exam_event

    for events in (completed, current_exams, upcoming_exams):
        events.sort(key=lambda event: event['start_at'])
    next_event = None
    if next_class and next_exam:
        next_event = next_class if next_class_time < next_exam_time else next_exam
    elif next_class:
        next_event = next_class
    elif next_exam:
        next_event = next_exam

    def cached_at(filename):
        try:
            modified = os.stat(user_data_file(username, filename)).st_mtime
            return datetime.fromtimestamp(modified, CHINA).isoformat(timespec='minutes')
        except OSError:
            return None

    return {
        'schedule_cached_at': None if schedule_cache_stale else cached_at('schedule.json'),
        'exams_cached_at': None if exams_cache_stale else cached_at('exams.json'),
        'current': current_class,
        'current_exams': current_exams,
        'completed': completed,
        'next': next_event,
        'study_unavailable': study_unavailable,
        'study_exams_unverified': study_exams_unverified,
        'study_unchecked': study_unchecked or bool(study_entries and not has_courses),
        'upcoming': upcoming_info['courses'],
        'upcoming_exams': upcoming_exams,
        'upcoming_label': upcoming_info['label'],
        'upcoming_date': upcoming_info['date'],
        'current_week': current_week if semester_start else None,
        'is_freshman': _is_freshman(username),
        'semester_start_invalid': semester_start is None,
        'schedule_cache_stale': schedule_cache_stale,
        'exams_cache_stale': exams_cache_stale,
    }


def _daily_exam_deferred(previous, now, semester):
    if not isinstance(previous, dict):
        return False
    if previous.get('semester', semester) != semester:
        return False
    if previous.get('date') == now.date().isoformat() and previous.get('semester') == semester:
        return True
    retry_at = previous.get('retry_at')
    return isinstance(retry_at, (int, float)) and now.timestamp() < retry_at


def verified_exam_slots(username, config):
    """返回今日已核验的考试时段。空列表表示确认无考试，None 表示无法核验。"""
    from services.exam_cache_service import verified_slots
    try:
        return verified_slots(user_data_file(username, 'exams.json'), config, datetime.now(CHINA))
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def update_daily_exams(user, *, ensure_cache=False):
    """刷新当日考试缓存，维持账号和临时会话之间的数据隔离。"""
    from services.exam_cache_service import begin_exam_update, exam_semester

    username = user['username']
    temporary = current_temporary_session(username)
    if user.get('temporary') and not temporary:
        return
    marker = user_data_file(username, 'daily_exams.json')
    retry = user_data_file(username, '.study-exams.retry')
    lock = user_data_file(username, '.daily-exams.lock')
    try:
        # 设备临时会话目录由登录流程创建，后台任务不能在退出后重新创建。
        if not temporary or not temporary.get('device_id'):
            os.makedirs(os.path.dirname(marker), exist_ok=True)
        # 进程内锁合并线程，文件锁合并同机 Gunicorn worker；不持有数据库连接。
        with _hold_login_lock(('daily-exams', marker)) as acquired:
            if not acquired:
                return
            descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, 'r+', encoding='utf-8') as handle:
                if os.name == 'nt':
                    import msvcrt
                    if not os.fstat(handle.fileno()).st_size:
                        handle.write(' ')
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                now = datetime.now(CHINA)
                today = now.date().isoformat()
                previous = load_json_file(marker)
                config = get_config(fresh=True)
                semester = exam_semester(config)
                if ensure_cache:
                    if verified_exam_slots(username, config) is not None:
                        return
                    # 正常更新刚失败时同样退避。成功日期不能掩盖丢失的考试文件。
                    daily_failed = _daily_exam_deferred(previous, now, semester) and 'retry_at' in previous
                    if daily_failed or _daily_exam_deferred(load_json_file(retry), now, semester):
                        return
                elif _daily_exam_deferred(previous, now, semester):
                    return

                def save(value):
                    # 不为已退出的临时账号重新建立目录。
                    path = retry if ensure_cache else marker
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                        json.dump(value, stream)

                try:
                    before = os.stat(user_data_file(username, 'exams.json')).st_ino
                except FileNotFoundError:
                    before = None
                save({'retry_at': now.timestamp() + 60, 'semester': semester, 'before': before})
                update = begin_exam_update(username, semester, study_day=today if ensure_cache else '')
                url = normalize_urp_url(get_current_urp_url())
                logged_in, details = check_login_status(username, user.get('password'), {}, url=url)
                if not logged_in and not (
                    user.get('temporary')
                    and isinstance(details, dict)
                    and details.get('probe_uncertain')
                ):
                    return
                from urp import URP_query
                url = getattr(details, 'url', None) or get_current_urp_url()
                URP_query(url, username).exam_cx(update=update)
                if ensure_cache and verified_exam_slots(username, config) is None:
                    return
                if not logged_in:
                    mark_login_verified(username, url)
                if ensure_cache:
                    os.unlink(retry)
                else:
                    save({'date': today, 'semester': semester})
    except Exception:
        logging.getLogger(__name__).warning('每日考试安排更新失败，保留已有缓存')


def start_daily_exam_update(user):
    """独立刷新考试缓存，避免把教务数据请求算进登录等待。"""
    from services.exam_cache_service import exam_semester

    app = current_app._get_current_object()
    temporary = current_temporary_session(user['username'])
    if user.get('temporary') and not temporary:
        return
    # 无锁读取只用于跳过已完成或退避中的任务；缺失/半写标记交给后台加锁复查。
    marker = user_data_file(user['username'], 'daily_exams.json')
    previous = load_json_file(marker)
    if previous and _daily_exam_deferred(previous, datetime.now(CHINA), exam_semester(get_config())):
        return
    key = ('daily-exams', user['username'], temporary and temporary['session_id'])
    if not _try_start_auto_update(key):
        return

    def worker():
        try:
            with app.test_request_context():
                if temporary:
                    active = get_temporary_session(temporary['device_id'])
                    if not active or active['session_id'] != temporary['session_id']:
                        return
                    g.temporary_session = active
                update_daily_exams(user)
        except Exception:
            logging.getLogger(__name__).warning('每日考试安排后台更新失败')
        finally:
            _finish_auto_update(key)

    try:
        threading.Thread(target=worker, daemon=True, name='urp-daily-exams').start()
    except Exception:
        _finish_auto_update(key)
        logging.getLogger(__name__).warning('每日考试安排更新任务启动失败')


def is_auto_update_running(username):
    """返回指定用户是否已有自动更新任务在执行。"""
    with _auto_update_state_lock:
        return username in _auto_update_running


def _try_start_auto_update(username):
    with _auto_update_state_lock:
        if (username in _auto_update_running
                or len(_auto_update_running) >= AUTO_UPDATE_MAX_WORKERS
                or time.monotonic() < _auto_update_next.get(username, 0)):
            return False
        _auto_update_running.add(username)
        return True


def _finish_auto_update(username):
    with _auto_update_state_lock:
        _auto_update_running.discard(username)


def start_auto_update(username, password, url=None):
    """异步启动每日更新；同一用户已有任务时直接跳过。"""
    target_url = normalize_urp_url(url or get_current_urp_url())
    if not _try_start_auto_update(username):
        return False

    def worker():
        _auto_update_context.slot_acquired = True
        try:
            check_and_auto_update(username, password, url=target_url)
        finally:
            _auto_update_context.slot_acquired = False
            _finish_auto_update(username)

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception:
        _finish_auto_update(username)
        raise
    return True


def check_and_auto_update(username, password, url=None):
    """检查是否需要自动更新课表和考试表（每日首次访问）。"""
    slot_acquired = getattr(_auto_update_context, 'slot_acquired', False)
    if not slot_acquired and not _try_start_auto_update(username):
        return False, '更新进行中'

    try:
        result = _perform_auto_update(username, password, url=url)
        delay = 300 if result[0] or result[1] == '今日已更新' else 60
        with _auto_update_state_lock:
            if len(_auto_update_next) >= 4096:
                _auto_update_next.clear()
            _auto_update_next[username] = time.monotonic() + delay
        return result
    finally:
        if not slot_acquired:
            _finish_auto_update(username)


def _perform_auto_update(username, password, url=None):
    """执行一次自动更新；网络请求期间不持有数据库连接。"""
    from datetime import date
    target_url = normalize_urp_url(url or get_current_urp_url())
    today = date.today().isoformat()

    with get_db() as conn:
        cursor = conn.execute(
            'SELECT last_auto_update FROM users WHERE username = ?',
            (username,)
        )
        row = cursor.fetchone()

        if row is None:
            return False, '用户不存在'

        # SQLite 测试替身可能返回元组，而 MySQL DictCursor 返回字典；
        # 优先按列名读取，兼容两种连接实现。
        try:
            last_update = row['last_auto_update']
        except (KeyError, IndexError, TypeError):
            last_update = row[0]
        if last_update == today:
            return False, '今日已更新'

    try:
        from urp import URP_query
        logged_in, details = check_login_status(username, password, {}, url=target_url)
        if not logged_in:
            return False, '自动更新失败：教务登录不可用'

        query = URP_query(getattr(details, 'url', None) or target_url, username)
        query.schedule_cx()
        query.exam_cx()

        with get_db() as conn:
            conn.execute(
                'UPDATE users SET last_auto_update = ? WHERE username = ?',
                (today, username)
            )

        return True, '自动更新成功'

    except Exception as e:
        return False, f'自动更新失败: {str(e)}'


def _read_schedule_content(username):
    path = user_data_file(username, 'schedule.json')
    try:
        with open(path, 'rb') as handle:
            return handle.read()
    except FileNotFoundError:
        return b'{}'


def read_raw_schedule(username, config=None):
    if is_calendar_cache_stale(username, 'schedule', config):
        return {}
    return decode_school_schedule(_read_schedule_content(username))


def get_schedule(username, week=None, config=None, *, copy_schedule=True):
    """读取课表。直接序列化响应时可借用只读课表，避免复制所有课程。"""
    config = config if config is not None else get_config()
    content = b'{}' if is_calendar_cache_stale(username, 'schedule', config) else _read_schedule_content(username)
    cached, schedule = school_schedule(username, content, config, get_schedule_period_times(username))
    reference = None
    if not cached and not is_calendar_cache_stale(username, 'schedule_reference', config):
        reference = load_json_file(user_data_file(username, 'schedule_reference.json')) or None
    if week is not None:
        week_key = str(week)
        schedule = {week_key: schedule[week_key]} if week_key in schedule else {}
    if copy_schedule:
        schedule = copy.deepcopy(schedule)
    return {
        'week': week, 'schedule': schedule, 'schedule_cached': cached, 'schedule_reference': reference,
        'semester_start': config.get('semester_start', '2026-03-02'), 'is_freshman': _is_freshman(username),
    }


def is_calendar_cache_stale(username, kind, config=None):
    """管理员切换学期后，阻止把旧缓存按新日期解释。"""
    if kind not in ('schedule', 'schedule_reference', 'exams'):
        raise ValueError('未知的教务缓存类型')
    marker = (config if config is not None else get_config()).get('semester_cache_reset_at_ns')
    try:
        marker_ns = int(marker)
        if marker_ns <= 0:
            return False
        cache_path = user_data_file(username, f'{kind}.json')
        return os.stat(cache_path).st_mtime_ns < marker_ns
    except (TypeError, ValueError, OSError):
        return False


def get_exams(username, *, verify_empty=None):
    """传入学期配置时，只有已核验的空表才返回 []，无法确认时返回 None。"""
    exams_file = user_data_file(username, 'exams.json')
    unavailable = None if verify_empty is not None else []

    try:
        with open(exams_file, 'r', encoding='utf-8') as f:
            exams_data = json.load(f)
            if verify_empty is not None and (exams_data == [] or (
                    isinstance(exams_data, dict) and all(rows == [] and re.fullmatch(r'[1-9][0-9]*', week)
                                                        for week, rows in exams_data.items()))):
                from services.exam_cache_service import current_empty_cache
                return [] if current_empty_cache(f, verify_empty) else None

        result = []
        if isinstance(exams_data, dict):
            for week, exams in exams_data.items():
                if isinstance(exams, list):
                    for exam in exams:
                        if not isinstance(exam, dict) or (verify_empty is not None and not exam):
                            continue
                        result.append({
                            'exam_name': exam.get('考试名', ''),
                            'course': exam.get('课程', ''),
                            'time': exam.get('考试时间', ''),
                            'week': exam.get('考试周次') or week,
                            'day': exam.get('考试星期', ''),
                            'location': exam.get('位置', ''),
                            'campus': exam.get('校区', ''),
                            'building': exam.get('教学楼', ''),
                            'room': exam.get('教室', ''),
                            'seat': exam.get('座位号', '')
                        })
            return result or unavailable

        if isinstance(exams_data, list):
            if verify_empty is not None:
                return [exam for exam in exams_data if isinstance(exam, dict) and exam] or None
            return exams_data

        return unavailable
    except FileNotFoundError:
        return unavailable
    except Exception as e:
        print(f"读取考试安排失败: {str(e)}")
        return unavailable


def get_semesters(username):
    """获取所有学期列表"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    return urp_query.get_semesters()


def get_current_semester_grades(username):
    """获取本学期成绩"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    courses = urp_query.score_current_semester()
    result = []
    for c in courses:
        item = {
            'course': c.get('课程名', ''),
            'credit': c.get('学分', ''),
            'score': c.get('成绩', ''),
        }
        if 'course_no' in c:
            item['course_no'] = '' if c['course_no'] is None else str(c['course_no'])
        if 'course_seq' in c:
            item['course_seq'] = '' if c['course_seq'] is None else str(c['course_seq'])
        result.append(item)
    return result


def get_grades_by_semester(username, semester):
    """获取指定学期的及格成绩"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    courses = urp_query.score_by_semester(semester)
    return _format_grade_courses(courses)


def _format_grade_courses(courses, include_failed_fields=False):
    result = []
    for c in courses:
        item = {
            'course': c.get('\u8bfe\u7a0b\u540d', ''),
            'score': c.get('\u6210\u7ee9', ''),
        }
        if '学分' in c:
            item['credit'] = c['学分']
        if 'course_no' in c:
            item['course_no'] = '' if c['course_no'] is None else str(c['course_no'])
        if 'course_seq' in c:
            item['course_seq'] = '' if c['course_seq'] is None else str(c['course_seq'])
        if include_failed_fields:
            item.update({
                'credit': c.get('\u5b66\u5206', ''),
                'exam_time': c.get('\u8003\u8bd5\u65f6\u95f4', ''),
            })
        result.append(item)
    return result


def _semester_sort_key(semester, fallback_index):
    text = str(semester or '')
    years = [int(y) for y in re.findall(r'(?:19|20)\d{2}', text)]
    if years:
        year_key = max(years)
    else:
        short_years = [int(y) for y in re.findall(r'(?<!\d)\d{2}(?!\d)', text)]
        year_key = 2000 + max(short_years) if short_years else -1

    term_key = 0
    term_match = re.search(r'第\s*([一二三四五六七八九十\d]+)\s*学期', text)
    if term_match:
        raw = term_match.group(1)
        cn_terms = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
        term_key = int(raw) if raw.isdigit() else cn_terms.get(raw, 0)
    elif '下' in text:
        term_key = 2
    elif '上' in text:
        term_key = 1
    elif '春' in text:
        term_key = 2
    elif '秋' in text:
        term_key = 1
    else:
        numeric_term = re.search(r'(?:19|20)\d{2}-(?:19|20)\d{2}-([1-4])(?:-|$)', text)
        if numeric_term:
            term_key = int(numeric_term.group(1))

    return (year_key, term_key, fallback_index)


def get_latest_semester_grade_summary(username):
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)

    semesters = [s for s in urp_query.get_semesters() if s]
    latest_semester = max(
        enumerate(semesters),
        key=lambda item: _semester_sort_key(item[1], item[0])
    )[1] if semesters else ''

    passed = urp_query.score_by_semester(latest_semester) if latest_semester else []
    failed = urp_query.score_failed()
    return {
        'semester': latest_semester,
        'passed': _format_grade_courses(passed),
        'failed': {
            'current': _format_grade_courses(failed.get('current', []), True),
            'past': _format_grade_courses(failed.get('past', []), True),
        }
    }

def get_failed_grades(username):
    """获取不及格成绩，分为尚不及格和曾不及格"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    result = urp_query.score_failed()
    def fmt(courses):
        return [{'course': c.get('课程名', ''), 'score': c.get('成绩', ''), 'credit': c.get('学分', ''), 'exam_time': c.get('考试时间', '')} for c in courses]
    return {'current': fmt(result.get('current', [])), 'past': fmt(result.get('past', []))}


def get_gpa(username):
    """获取学分绩点和学位绩点"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    return urp_query.score_gpa()


def get_exam_sessions(username):
    """获取考试成绩查询的所有学期和考试名称列表"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    return urp_query.get_exam_sessions()


def get_exam_scores(username, jxzxjh, ksbh):
    """查询指定考试的成绩"""
    from urp import URP_query
    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    courses = urp_query.score_resit(jxzxjh, ksbh)
    return [{'course': c.get('课程名', ''), 'credit': c.get('学分', ''), 'score': c.get('成绩', '')} for c in courses]


_MAKEUP_TERM_NUMBERS = {
    '一': 1, '二': 2, '三': 3, '四': 4,
    '1': 1, '2': 2, '3': 3, '4': 4,
}


def _makeup_period_from_exam(name, fallback_semester=''):
    """从补考场次名称提取实际学期，名称无法识别时才使用接口学期。"""
    text = str(name or '').strip()
    year_range = re.search(r'((?:19|20)\d{2})\s*[-至]\s*((?:19|20)\d{2})', text)
    explicit_term = re.search(r'第\s*([一二三四1-4])\s*学期', text)
    season = re.search(r'((?:19|20)\d{2})\s*年?\s*([春秋])', text)

    if year_range:
        start, end = int(year_range.group(1)), int(year_range.group(2))
        if explicit_term:
            term = _MAKEUP_TERM_NUMBERS.get(explicit_term.group(1), 0)
        elif '秋' in text:
            term = 1
        elif '春' in text:
            term = 2
        else:
            term = 0
        if term:
            return start, end, term

    if season:
        year = int(season.group(1))
        if season.group(2) == '秋':
            return year, year + 1, 1
        return year - 1, year, 2

    fallback = re.search(r'((?:19|20)\d{2})-((?:19|20)\d{2})-([1-4])', str(fallback_semester or ''))
    if fallback:
        return int(fallback.group(1)), int(fallback.group(2)), int(fallback.group(3))
    return 0, 0, 0


def _makeup_period_label(period):
    start, end, term = period
    term_label = '秋' if term == 1 else '春' if term == 2 else f'第{term}'
    return f'{start}-{end}学年{term_label}学期'


def _clean_makeup_rows(rows, session_name):
    cleaned = []
    for row in rows or []:
        course = str(row.get('课程名') or '').strip()
        credit = str(row.get('学分') if row.get('学分') is not None else '').strip()
        score = str(row.get('成绩') if row.get('成绩') is not None else '').strip()
        if not course or course in {'课序号', '课程名称', '课程名'}:
            continue
        cleaned.append({
            'course': course,
            'credit': credit,
            'score': score,
            'session': session_name,
        })
    return cleaned


def _merge_makeup_results(rows, include_pending=False):
    merged = {}
    for row in rows:
        if not row['score'] and not include_pending:
            continue
        key = (row['course'], row['credit'], row['score'])
        if key not in merged:
            merged[key] = {
                'course': row['course'],
                'credit': row['credit'],
                'score': row['score'],
                'sessions': [],
            }
        if row['session'] not in merged[key]['sessions']:
            merged[key]['sessions'].append(row['session'])
    return list(merged.values())


def get_latest_makeup_grade_summary(username, max_periods=6):
    """返回最新补考场次状态与最近一次已发布的补考成绩。"""
    from urp import URP_query
    from urp.query import GradeAccessDeniedError, GradeEvaluationRequiredError, GradePageError

    url = get_current_urp_url()
    urp_query = URP_query(url, username)
    deadline = time.monotonic() + 20
    sessions = urp_query.get_exam_sessions(timeout=6)
    groups = {}
    seen = set()
    for exam in sessions.get('exams', []):
        name = str(exam.get('name', '')).strip()
        if '补考' not in name:
            continue
        identity = (exam.get('jxzxjh'), exam.get('ksbh'))
        if not all(identity) or identity in seen:
            continue
        seen.add(identity)
        period = _makeup_period_from_exam(name, exam.get('jxzxjh', ''))
        groups.setdefault(period, []).append(exam)

    periods = sorted(groups, reverse=True)
    latest_session = None
    latest_published = None
    checked_periods = 0
    errors = []
    queried_sessions = 0
    succeeded_sessions = 0
    first_recoverable_error = None
    truncated = False
    evaluation_error = None
    for period in periods[:max(1, int(max_periods or 1))]:
        checked_periods += 1
        exams = groups[period]
        rows = []
        group_errors = []
        for exam in exams:
            remaining = deadline - time.monotonic()
            name = str(exam.get('name', '')).strip()
            if remaining <= 0 or queried_sessions >= 16:
                truncated = True
                group_errors.append({'session': name, 'message': '查询达到时间或场次数量上限'})
                break
            queried_sessions += 1
            try:
                rows.extend(_clean_makeup_rows(
                    urp_query.score_resit(exam['jxzxjh'], exam['ksbh'], timeout=min(6, remaining)),
                    name,
                ))
                succeeded_sessions += 1
            except (URPSessionExpiredError, GradeAccessDeniedError):
                raise
            except GradeEvaluationRequiredError as error:
                evaluation_error = error
                group_errors.append({'session': name, 'code': error.code, 'message': str(error)})
                break
            except GradePageError as error:
                if error.session_expired:
                    raise
                if first_recoverable_error is None:
                    first_recoverable_error = error
                group_errors.append({'session': name, 'message': '该场次查询失败，请稍后重试'})
                if succeeded_sessions == 0 and len(group_errors) >= 2:
                    raise first_recoverable_error
            except requests.RequestException as error:
                if getattr(getattr(error, 'response', None), 'status_code', None) in (401, 403):
                    raise
                if first_recoverable_error is None:
                    first_recoverable_error = error
                group_errors.append({'session': name, 'message': '该场次查询失败，请稍后重试'})
                if succeeded_sessions == 0 and len(group_errors) >= 2:
                    raise first_recoverable_error
            except Exception:
                group_errors.append({'session': name, 'message': '该场次查询失败，请稍后重试'})
        if succeeded_sessions == 0 and first_recoverable_error is not None and evaluation_error is None:
            raise first_recoverable_error
        errors.extend(group_errors)
        published = _merge_makeup_results(rows)
        if latest_session is None:
            latest_session = {
                'period': f'{period[0]}-{period[1]}-{period[2]}',
                'label': _makeup_period_label(period) if period[0] else '学期未标明',
                'sessions': [str(exam.get('name', '')).strip() for exam in exams],
                'status': ('partial' if published or rows else 'error') if group_errors
                    else 'published' if published else 'pending' if rows else 'no_results',
            }
            pending_count = sum(1 for row in rows if not row['score'])
            if pending_count:
                latest_session['pending_count'] = pending_count
                latest_session['pending_results'] = _merge_makeup_results(
                    [row for row in rows if not row['score']], include_pending=True,
                )
        if published:
            latest_published = {
                'period': f'{period[0]}-{period[1]}-{period[2]}',
                'label': _makeup_period_label(period) if period[0] else '学期未标明',
                'results': published,
            }
            break
        if evaluation_error is not None or truncated:
            break

    if evaluation_error is not None and latest_published is None and not (
        latest_session and latest_session.get('pending_count')
    ):
        raise evaluation_error

    return {
        'latest_session': latest_session,
        'latest_published': latest_published,
        'checked_periods': checked_periods,
        'errors': errors,
        'truncated': truncated or (latest_published is None and checked_periods < len(periods)),
    }


def get_unevaluated_courses(username):
    """获取未评估的课程列表"""
    try:
        from urp import URP_query
        urp_url = get_current_urp_url()
        query = URP_query(urp_url, username)
        return query.check_evaluation()
    except URPSessionExpiredError:
        raise
    except Exception as e:
        print(f"获取未评估课程失败: {str(e)}")
        return None


def do_evaluation(username, courses_data):
    """执行教务评价"""
    try:
        from urp import URP_query
        urp_url = get_current_urp_url()
        urp = URP_query(urp_url, username)
        success, message = urp.do_evaluation(courses_data)
        if success:
            return True, f"成功评价 {len(courses_data)} 门课程"
        else:
            return False, message
    except URPSessionExpiredError:
        raise
    except Exception as e:
        return False, f"评价失败: {str(e)}"


# ==================== 网上选课（不含退课） ====================

_course_selection_locks = WeakValueDictionary()
_course_selection_guard = threading.Lock()
_course_selection_idempotency = {}
_COURSE_SELECTION_IDEMPOTENCY_TTL = 15
_COURSE_SELECTION_IDEMPOTENCY_LIMIT = 512


class CourseSelectionInProgressError(RuntimeError):
    """同一账号已有选课提交在进行中。"""


def _get_course_selection_lock(username, url):
    key = _status_key(username, url)
    with _course_selection_guard:
        lock = _course_selection_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _course_selection_locks[key] = lock
        return lock


def _prune_course_selection_idempotency(now):
    for key, entry in list(_course_selection_idempotency.items()):
        if now - entry[0] >= _COURSE_SELECTION_IDEMPOTENCY_TTL or now < entry[0]:
            _course_selection_idempotency.pop(key, None)
    while len(_course_selection_idempotency) >= _COURSE_SELECTION_IDEMPOTENCY_LIMIT:
        _course_selection_idempotency.pop(next(iter(_course_selection_idempotency)))


def get_course_selection_overview(username, *, fajhh='', xdlxdm='', tab_href='', page=None):
    """动态加载当前开放的网上选课默认页或指定方案/分类。"""
    from urp import URP_query
    urp_url = get_current_urp_url()
    query = URP_query(urp_url, username)
    return query.course_selection_overview(
        fajhh=fajhh,
        xdlxdm=xdlxdm,
        tab_href=tab_href,
        page=page,
    )


def filter_course_selection_list(username, *, fajhh='', xdlxdm='', tab_href='', form_values=None, page=None):
    """按页面动态提供的筛选表单或页码查询可选课程。"""
    from urp import URP_query
    urp_url = get_current_urp_url()
    query = URP_query(urp_url, username)
    return query.course_selection_filter(
        fajhh=fajhh,
        xdlxdm=xdlxdm,
        tab_href=tab_href,
        form_values=form_values,
        page=page,
    )


def submit_course_selection_courses(
    username,
    kc_ids,
    *,
    fajhh='',
    xdlxdm='',
    tab_href='',
    pre_action_type='',
    submit_action_type='',
    request_id='',
):
    """提交选课，提供同账号并发互斥与短窗口幂等去重。"""
    from urp import URP_query
    urp_url = get_current_urp_url()
    clean_req_id = str(request_id or '').strip()[:64]
    idem_key = (_status_key(username, urp_url), 'submit', clean_req_id) if clean_req_id else None

    if idem_key is not None:
        now = time.monotonic()
        with _course_selection_guard:
            _prune_course_selection_idempotency(now)
            cached = _course_selection_idempotency.get(idem_key)
            if cached is not None:
                return dict(cached[1])

    lock = _get_course_selection_lock(username, urp_url)
    if not lock.acquire(blocking=False):
        raise CourseSelectionInProgressError('已有选课请求正在提交中，请等待本次结果返回。')

    try:
        if idem_key is not None:
            now = time.monotonic()
            with _course_selection_guard:
                _prune_course_selection_idempotency(now)
                cached = _course_selection_idempotency.get(idem_key)
                if cached is not None:
                    return dict(cached[1])

        query = URP_query(urp_url, username)
        result = query.course_selection_submit(
            kc_ids,
            fajhh=fajhh,
            xdlxdm=xdlxdm,
            tab_href=tab_href,
            pre_action_type=pre_action_type,
            submit_action_type=submit_action_type,
        )
        if idem_key is not None:
            now = time.monotonic()
            with _course_selection_guard:
                _prune_course_selection_idempotency(now)
                _course_selection_idempotency[idem_key] = (now, dict(result))
        return result
    finally:
        lock.release()


def get_selected_courses_readonly(username):
    """查询当前已选课程、志愿课程、可退标识与总学分。"""
    from urp import URP_query
    urp_url = get_current_urp_url()
    query = URP_query(urp_url, username)
    return query.course_selection_selected()


def drop_course_selection_course(username, *, drop_href='', course_id='', request_id=''):
    """退选指定已选课程，提供同账号并发互斥与短窗口幂等去重。"""
    from urp import URP_query
    urp_url = get_current_urp_url()
    clean_req_id = str(request_id or '').strip()[:64]
    idem_key = (_status_key(username, urp_url), 'drop', clean_req_id) if clean_req_id else None

    if idem_key is not None:
        now = time.monotonic()
        with _course_selection_guard:
            _prune_course_selection_idempotency(now)
            cached = _course_selection_idempotency.get(idem_key)
            if cached is not None:
                return dict(cached[1])

    lock = _get_course_selection_lock(username, urp_url)
    if not lock.acquire(blocking=False):
        raise CourseSelectionInProgressError('已有选课或退课请求正在进行中，请等待本次结果返回。')

    try:
        if idem_key is not None:
            now = time.monotonic()
            with _course_selection_guard:
                _prune_course_selection_idempotency(now)
                cached = _course_selection_idempotency.get(idem_key)
                if cached is not None:
                    return dict(cached[1])

        query = URP_query(urp_url, username)
        result = query.course_selection_drop(drop_href=drop_href, course_id=course_id)
        if idem_key is not None:
            now = time.monotonic()
            with _course_selection_guard:
                _prune_course_selection_idempotency(now)
                _course_selection_idempotency[idem_key] = (now, dict(result))
        return result
    finally:
        lock.release()
