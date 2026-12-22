import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

from services.config_service import urp_url_fingerprint


USER_DATA_DIR = Path('user_data')
# 旧缓存可能夹带网关 Cookie，禁止随教务请求发出。
_LEGACY_COOKIE_PREFIX = 'VSG_'


def _filter_user_cookies(cookies):
    if not isinstance(cookies, Mapping):
        return {}
    return {
        str(name): value
        for name, value in cookies.items()
        if not str(name).upper().startswith(_LEGACY_COOKIE_PREFIX)
    }


def _account_directory(account):
    from services.temporary_session_service import current_temporary_session, user_data_file
    if current_temporary_session(account):
        return Path(user_data_file(account, 'cookie.json')).parent
    return Path(USER_DATA_DIR) / str(account)


def user_cookie_path(account, url):
    return (
        _account_directory(account)
        / 'cookies'
        / f'{urp_url_fingerprint(url)}.json'
    )


def legacy_cookie_path(account):
    return _account_directory(account) / 'cookie.json'


def _cookie_bytes(path):
    # 文件由 os.replace 原子替换，版本和内容必须来自同一个打开的文件。
    with path.open('rb') as stream:
        content = stream.read()
        modified = os.fstat(stream.fileno()).st_mtime_ns
    digest = hashlib.sha256(content).hexdigest()[:16]
    return content, f'{modified}:{digest}'


def _read_cookie_file(path, origin=None, *, with_version=False):
    try:
        content, version = _cookie_bytes(path)
        payload = json.loads(content.decode('utf-8'))
    except (OSError, ValueError, TypeError):
        return ({}, '') if with_version else {}
    if origin is not None and (not isinstance(payload, dict) or payload.get('url_fingerprint') != origin):
        return ({}, '') if with_version else {}
    if isinstance(payload, dict) and isinstance(payload.get('cookies'), dict):
        payload = payload['cookies']
    cookies = _filter_user_cookies(payload)
    return (cookies, version) if with_version else cookies


def load_user_cookies(account, url, allow_legacy=True, cookie_path=None, *, with_version=False):
    """默认返回来源；发起教务查询时用 with_version 获取实际读取的线路 Cookie 版本。"""
    scoped = Path(cookie_path) if cookie_path is not None else user_cookie_path(account, url)
    if scoped.exists():
        if with_version:
            return _read_cookie_file(scoped, with_version=True)
        return _read_cookie_file(scoped), 'scoped'
    legacy = legacy_cookie_path(account)
    if cookie_path is None and allow_legacy and legacy.exists():
        from services.temporary_session_service import current_temporary_session
        origin = urp_url_fingerprint(url) if current_temporary_session(account) else None
        return _read_cookie_file(legacy, origin=origin), '' if with_version else 'legacy'
    return {}, '' if with_version else 'missing'


def save_user_cookies(account, url, cookies, cookie_path=None):
    target = Path(cookie_path) if cookie_path is not None else user_cookie_path(account, url)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix='.cookie-',
        suffix='.tmp',
        dir=str(target.parent),
        text=True,
    )
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(
                _filter_user_cookies(cookies),
                stream,
                ensure_ascii=False,
                indent=4,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return target


def delete_user_cookies(account, url):
    try:
        user_cookie_path(account, url).unlink()
    except FileNotFoundError:
        pass


def user_cookie_exists(account, url):
    return user_cookie_path(account, url).is_file()


def user_cookie_version(account, url):
    """返回当前磁盘 Cookie 的脱敏版本标识，用于跨进程区分新旧会话。"""
    path = user_cookie_path(account, url)
    try:
        return _cookie_bytes(path)[1]
    except OSError:
        return ''
