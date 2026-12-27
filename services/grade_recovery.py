"""成绩只读请求的会话恢复、脱敏诊断日志与历史快照降级。调用方已验证设备和会员权限。"""
import json
import logging
import time
from urllib.parse import urlparse

import requests
from flask import jsonify, request

from services.config_service import get_current_urp_url, normalize_urp_url, urp_url_fingerprint
from services.grade_cache import load_grade_snapshot, save_grade_snapshot
from services.grade_reads import GradeReadBusy
from services.urp_service import check_login_status, flag_grade_session, mark_login_verified
from urp.login import URPSessionExpiredError, _limit_login_deadline
from urp.query import GradeAccessDeniedError, GradePageError
from urp.session_store import user_cookie_version

_log = logging.getLogger(__name__)
_RETRYABLE = (GradePageError, requests.Timeout,
              requests.ConnectionError, requests.exceptions.ChunkedEncodingError)


def _snapshot_key():
    name = request.path.rsplit('/', 1)[-1]
    fields = {'by_semester': ('semester',), 'exam_scores': ('jxzxjh', 'ksbh')}
    return json.dumps([name, *(request.args.get(field) for field in fields.get(name, ()))])


def _desensitize_route(url):
    """仅保留线路模式、端口与短指纹，绝不记录主机名、内网 IP、路径或参数。"""
    normalized = normalize_urp_url(url)
    if not normalized:
        return 'unknown'
    fingerprint = urp_url_fingerprint(normalized)[:8]
    parsed = urlparse(normalized)
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    return f'direct:{port}#{fingerprint}'


def _classify_error(error, status):
    if isinstance(error, GradePageError):
        return error.page_type
    if isinstance(error, URPSessionExpiredError):
        return 'login_page'
    if isinstance(error, requests.Timeout):
        return 'timeout'
    if isinstance(error, requests.ConnectionError):
        return 'connection_error'
    if status is not None:
        return f'http_{status}'
    return type(error).__name__


def _error_body_bytes(error):
    if isinstance(error, GradePageError) and error.body_bytes is not None:
        return error.body_bytes
    response = getattr(error, 'response', None)
    content = getattr(response, 'content', None)
    if isinstance(content, (bytes, bytearray)):
        return len(content)
    return None


def _no_store(response):
    if hasattr(response, 'cache_control'):
        response.cache_control.no_store = True
    return response


def _access_denied():
    error = GradeAccessDeniedError()
    return _no_store(jsonify(success=False, code=error.code, message=str(error), retryable=False))


def _unavailable(username, key, *, fallback_message=None):
    previous = load_grade_snapshot(username, key)
    if previous:
        return _no_store(jsonify(previous)), True
    message = fallback_message or '教务系统暂未返回有效成绩，请稍后重试。'
    return _no_store(jsonify(success=False, retryable=True, message=message)), False


def run_grade_query(user, url, action, check_login, expired):
    """最多两次读取。异常页面或会话失效时跨进程标废并重试一次；拒绝、评教和合法空结果原样返回。"""
    username = user['username']
    key = _snapshot_key()
    start = time.monotonic()
    deadline = start + (40 if request.path.endswith('/latest_makeup') else 30)
    failed_route = None
    expired_cookie_version = None
    verified = False
    with _limit_login_deadline(deadline):
        for attempt in range(2):
            options = {}
            if failed_route:
                options['failed_route'] = failed_route
            if expired_cookie_version:
                options['expired_cookie_version'] = expired_cookie_version
            valid, details = check_login(username, user['password'], {}, url=url, **options)
            url = getattr(details, 'url', None) or get_current_urp_url()
            relogged = bool(getattr(details, 'relogged', False))
            uncertain = (not valid and user.get('temporary') and isinstance(details, dict)
                         and details.get('probe_uncertain'))
            if not valid and not uncertain:
                retryable = isinstance(details, dict) and bool(details.get('retryable'))
                if retryable and (verified or not user.get('temporary')):
                    response, used_snapshot = _unavailable(
                        username, key, fallback_message=details.get('message'),
                    )
                    _log.warning(
                        'grades_unavailable endpoint=%s attempt=%d stage=login_check route=%s fallback=%s elapsed_ms=%d',
                        request.endpoint, attempt + 1, _desensitize_route(url),
                        'snapshot' if used_snapshot else 'error',
                        int((time.monotonic() - start) * 1000),
                    )
                    return response
                return _no_store(expired(user, details))
            verified = valid
            observed_version = user_cookie_version(username, url)
            try:
                response = action()
            except GradeReadBusy as error:
                # 等待本机名额超时不标废 Cookie、不触发换线重登。
                if verified:
                    return _unavailable(username, key, fallback_message=str(error))[0]
                return _no_store(jsonify(success=False, retryable=True, message=str(error)))
            except (GradeAccessDeniedError, GradePageError, requests.RequestException) as error:
                status = getattr(getattr(error, 'response', None), 'status_code', None)
                if isinstance(error, GradeAccessDeniedError) or status == 403:
                    return _access_denied()
                page_type = _classify_error(error, status)
                body_bytes = _error_body_bytes(error)
                session_expired = (
                    isinstance(error, URPSessionExpiredError)
                    or status == 401
                    or (isinstance(error, GradePageError) and error.session_expired)
                )
                transport = (isinstance(error, _RETRYABLE) or status in (502, 503, 504, 500, 408))
                _log.warning(
                    'grades_anomaly endpoint=%s attempt=%d page_type=%s error=%s status=%s '
                    'body_bytes=%s route=%s relogged=%s elapsed_ms=%d',
                    request.endpoint, attempt + 1, page_type, type(error).__name__, status,
                    body_bytes, _desensitize_route(url), relogged,
                    int((time.monotonic() - start) * 1000),
                )
                if not session_expired and not transport:
                    return _no_store(jsonify(success=False, message='教务系统未允许本次查询，请稍后重试。'))
                observed_version = getattr(error, 'cookie_version', observed_version)
                flag_grade_session(username, url, failed_version=observed_version)
                if session_expired:
                    verified = False
                    if user.get('temporary') or attempt:
                        return _no_store(expired(user))
                    expired_cookie_version = observed_version or None
                else:
                    expired_cookie_version = None
                if not attempt and time.monotonic() < deadline - 1:
                    if transport and not isinstance(error, GradePageError):
                        failed_route = url
                    continue
                break

            data = response.get_json(silent=True) or {}
            if data.get('success') and not data.get('errors'):
                if uncertain:
                    mark_login_verified(username, url)
                save_grade_snapshot(username, key, data)
            if attempt > 0:
                _log.info(
                    'grades_recovered endpoint=%s attempt=%d route=%s relogged=%s elapsed_ms=%d',
                    request.endpoint, attempt + 1, _desensitize_route(url), relogged,
                    int((time.monotonic() - start) * 1000),
                )
            return _no_store(response)

    if verified:
        response, used_snapshot = _unavailable(username, key)
        _log.warning(
            'grades_unavailable endpoint=%s attempt=2 stage=query route=%s fallback=%s elapsed_ms=%d',
            request.endpoint, _desensitize_route(url),
            'snapshot' if used_snapshot else 'error',
            int((time.monotonic() - start) * 1000),
        )
        return response
    return _no_store(jsonify(success=False, retryable=True, message='教务连接暂不可用，请稍后重试。'))


def run_wechat_grade_recovery(account, action, *, check_login=None):
    """小程序成绩与学期接口：发现异常页面或登录失效时自动验证重登并重试一次，不返回历史快照。"""
    username = account['username']
    checker = check_login or check_login_status
    start = time.monotonic()
    deadline = start + 30
    url = get_current_urp_url()
    relogged = False
    with _limit_login_deadline(deadline):
        for attempt in range(2):
            observed_version = user_cookie_version(username, url)
            try:
                result = action()
                if attempt > 0:
                    _log.info(
                        'grades_recovered endpoint=%s attempt=%d route=%s relogged=%s elapsed_ms=%d',
                        request.endpoint, attempt + 1, _desensitize_route(url), relogged,
                        int((time.monotonic() - start) * 1000),
                    )
                return result, None
            except GradeReadBusy as error:
                return None, (jsonify(success=False, code='URP_UNAVAILABLE', retryable=True,
                                      message=str(error)), 503)
            except (GradeAccessDeniedError, GradePageError, requests.RequestException) as error:
                status = getattr(getattr(error, 'response', None), 'status_code', None)
                if isinstance(error, GradeAccessDeniedError) or status == 403:
                    return None, (_access_denied(), 403)
                page_type = _classify_error(error, status)
                body_bytes = _error_body_bytes(error)
                session_expired = (
                    isinstance(error, URPSessionExpiredError)
                    or status == 401
                    or (isinstance(error, GradePageError) and error.session_expired)
                )
                transport = (isinstance(error, _RETRYABLE) or status in (502, 503, 504, 500, 408))
                _log.warning(
                    'grades_anomaly endpoint=%s attempt=%d page_type=%s error=%s status=%s '
                    'body_bytes=%s route=%s relogged=%s elapsed_ms=%d',
                    request.endpoint, attempt + 1, page_type, type(error).__name__, status,
                    body_bytes, _desensitize_route(url), relogged,
                    int((time.monotonic() - start) * 1000),
                )
                if not session_expired and not transport:
                    return None, (jsonify(success=False, message='教务查询失败，请稍后重试'), 502)
                observed_version = getattr(error, 'cookie_version', observed_version)
                flag_grade_session(username, url, failed_version=observed_version)
                if attempt or time.monotonic() >= deadline - 1:
                    if session_expired:
                        return None, (
                            jsonify(success=False, code='URP_LOGIN_REQUIRED',
                                    message='教务登录失效，请解绑后重新验证学号和密码'),
                            409,
                        )
                    return None, (jsonify(success=False, message='教务查询失败，请稍后重试'), 502)
                options = {}
                if session_expired and observed_version:
                    options['expired_cookie_version'] = observed_version
                elif transport and not isinstance(error, GradePageError):
                    options['failed_route'] = url
                valid, details = checker(username, account.get('password'), {}, url=url, **options)
                url = getattr(details, 'url', None) or get_current_urp_url()
                relogged = bool(getattr(details, 'relogged', False))
                if not valid:
                    if isinstance(details, dict) and details.get('retryable'):
                        return None, (
                            jsonify(success=False, code='URP_UNAVAILABLE', retryable=True,
                                    message=details['message']),
                            503,
                        )
                    return None, (
                        jsonify(success=False, code='URP_LOGIN_REQUIRED',
                                message='教务登录失效，请解绑后重新验证学号和密码'),
                        409,
                    )
    return None, (jsonify(success=False, message='教务查询失败，请稍后重试'), 502)
