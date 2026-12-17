"""
配置管理服务
"""
import json
import copy
import os
import secrets
import hashlib
import tempfile
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlparse
from flask import g, has_request_context, request
from constants import CONFIG_FILE


_CONFIG_LOCK = threading.RLock()
_REQUEST_URL_KEY = '_urp_url_snapshot'
_BACKGROUND_CONFIG = ContextVar('urp_background_config', default=None)
_CAMPUS_HOST = '192.168.16.207'
_CAMPUS_PORTS = (9001, 9002, 9003, 9004)
_LEGACY_VPN_ORIGIN = ('223.112.21.198', 6443)


def normalize_urp_url(url):
    value = str(url or '').strip()
    return value.rstrip('/') + '/' if value else ''



def urp_url_fingerprint(url):
    normalized = normalize_urp_url(url)
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:24]



def is_valid_urp_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme in {'http', 'https'} and bool(hostname)


def _routing_url(value, *, vpn=False):
    if not is_valid_urp_url(value):
        raise ValueError('请输入完整的 HTTP 或 HTTPS 教务网址。')
    value = value.strip()
    parsed = urlparse(value)
    if (parsed.username is not None or parsed.params or parsed.query or parsed.fragment
            or parsed.port == 0 or any(char.isspace() or char == '\\' for char in value)):
        raise ValueError('教务网址不能包含凭据、查询参数或片段。')
    if vpn and parsed.scheme != 'https':
        raise ValueError('教务 VPN 入口必须使用 HTTPS。')
    return normalize_urp_url(f'{parsed.scheme}://{parsed.netloc.lower()}{parsed.path}')


def _url_origin(url):
    parsed = urlparse(url)
    return parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def validate_urp_routing(value):
    """校验并规范化管理员提交的线路配置。"""
    if not isinstance(value, dict) or value.get('mode') not in ('direct', 'vpn'):
        raise ValueError('请选择直连或 VPN 模式。')
    direct = value.get('direct_urls')
    if not isinstance(direct, list) or len(direct) > 16:
        raise ValueError('直连线路最多可配置 16 条。')
    lines, origins = [], set()
    for row in direct:
        if not isinstance(row, dict) or not isinstance(row.get('enabled'), bool):
            raise ValueError('直连线路配置无效。')
        url = _routing_url(row.get('url'))
        origin = _url_origin(url)
        if origin in origins or origin == _LEGACY_VPN_ORIGIN:
            raise ValueError('同一端口只能配置一次，VPN 请填在独立设置中。')
        origins.add(origin)
        lines.append({'url': url, 'enabled': row['enabled']})

    vpn_value = value.get('vpn_url', '')
    if not isinstance(vpn_value, str):
        raise ValueError('VPN 网址格式无效。')
    vpn_url = _routing_url(vpn_value, vpn=True) if vpn_value.strip() else ''
    if vpn_url and _url_origin(vpn_url) in origins:
        raise ValueError('VPN 和直连线路必须使用不同入口。')
    if value['mode'] == 'vpn' and not vpn_url:
        raise ValueError('启用 VPN 模式前请填写 VPN 入口网址。')
    return {'mode': value['mode'], 'direct_urls': lines, 'vpn_url': vpn_url}


def _legacy_urp_url(config):
    urls = config.get('urp_urls', [])
    index = config.get('current_url_index', 0)
    if isinstance(urls, list) and type(index) is int and 0 <= index < len(urls):
        return normalize_urp_url(urls[index])
    return normalize_urp_url(config.get('urp_url', 'http://your-urp-url.com'))


def _is_campus_line(url):
    if not is_valid_urp_url(url):
        return False
    parsed = urlparse(url)
    return parsed.hostname == _CAMPUS_HOST and parsed.port in _CAMPUS_PORTS


def get_urp_routing(config=None):
    """兼容旧 URL 列表，按已知网关识别 VPN，不依赖数组位置。"""
    config = get_config() if config is None else config
    if 'urp_routing' in config:
        try:
            return validate_urp_routing(config['urp_routing'])
        except ValueError:
            return {'mode': 'direct', 'direct_urls': [], 'vpn_url': ''}

    current = _legacy_urp_url(config)
    urls = config.get('urp_urls')
    urls = urls if isinstance(urls, list) and urls else [current]
    lines, origins, vpn_url = [], set(), ''
    for value in urls:
        try:
            url = _routing_url(value)
        except ValueError:
            continue
        parsed = urlparse(url)
        if parsed.hostname.startswith('your-urp-url'):
            continue
        if _url_origin(url) == _LEGACY_VPN_ORIGIN:
            if not vpn_url or normalize_urp_url(value) == current:
                vpn_url = 'https://' + url.split('://', 1)[1]
            continue
        candidates = [url]
        if _is_campus_line(url):
            candidates = [f'{parsed.scheme}://{_CAMPUS_HOST}:{port}{parsed.path}' for port in _CAMPUS_PORTS]
        for candidate in candidates:
            origin = _url_origin(candidate)
            if origin not in origins:
                origins.add(origin)
                lines.append({'url': candidate, 'enabled': True})

    vpn_selected = vpn_url and is_valid_urp_url(current) and _url_origin(current) == _LEGACY_VPN_ORIGIN
    return {'mode': 'vpn' if vpn_selected else 'direct', 'direct_urls': lines, 'vpn_url': vpn_url}


def _active_urp_urls(settings):
    if settings['mode'] == 'vpn':
        return [settings['vpn_url']] if settings['vpn_url'] else []
    return [row['url'] for row in settings['direct_urls'] if row['enabled']]


def urp_login_candidates(preferred):
    """已受管理的目标服从模式和启用设置，兼容内部明确指定的其他目标。"""
    config = get_config()
    settings = get_urp_routing(config)
    direct = settings['direct_urls']
    preferred = normalize_urp_url(preferred)
    vpn = settings['vpn_url']
    legacy_vpn = ('urp_routing' not in config and is_valid_urp_url(preferred)
                  and _url_origin(preferred) == _LEGACY_VPN_ORIGIN)
    if (vpn and preferred == vpn) or legacy_vpn:
        # 明确指定的 VPN 会话优先留在原网关；普通请求的入口由当前模式决定。
        return [settings['vpn_url'] or preferred], bool(settings['vpn_url'])
    managed = 'urp_routing' in config or any(_is_campus_line(row['url']) for row in direct)
    configured = {row['url'] for row in direct} | {settings['vpn_url']}
    if not preferred or (managed and preferred in configured | {_legacy_urp_url(config)}):
        return _active_urp_urls(settings), True
    return [preferred], preferred in configured



def load_json_file(filepath, default=None):
    """加载JSON文件"""
    if default is None:
        default = {}
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def save_json_file(filepath, data):
    """保存JSON文件"""
    target = os.path.abspath(filepath)
    directory = os.path.dirname(target)
    os.makedirs(directory, exist_ok=True)
    with _CONFIG_LOCK:
        descriptor, temporary = tempfile.mkstemp(
            prefix='.config-',
            suffix='.tmp',
            dir=directory,
            text=True,
        )
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)


def get_admin_key():
    """管理员密钥只从环境变量读取，未配置时保持为空并拒绝鉴权。"""
    return os.environ.get('ADMIN_KEY', '').strip()


_EXAMPLE_VALUES = frozenset({
    'your-secret-key-change-this', 'your-secret-key', 'your-admin-key',
    'your-pay-secret-key', 'your-merchant-num', 'your-merchant-number',
    'change-me', 'changeme', 'replace-me', 'secret', 'admin',
})


def _admin_username():
    """仅在本部署启用，显式空环境变量可禁用本地文件中的配置。"""
    if 'ADMIN_USERNAME' in os.environ:
        return os.environ['ADMIN_USERNAME'].strip()
    try:
        with open(os.path.join(os.path.dirname(CONFIG_FILE), 'admin_username'), encoding='utf-8') as stream:
            return stream.read().strip()
    except (OSError, UnicodeError):
        return ''


def configure_app_security(app):
    """在数据库初始化前检查安全配置，同时覆盖直接启动与 WSGI 导入。"""
    from constants import MERCHANT_NUM, PAY_SECRET_KEY

    debug = os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
    app.debug = debug
    secret_key = os.environ.get('SECRET_KEY', '').strip()
    settings = {
        'SECRET_KEY': secret_key,
        'ADMIN_KEY': get_admin_key(),
        'MERCHANT_NUM': MERCHANT_NUM,
        'PAY_SECRET_KEY': PAY_SECRET_KEY,
    }
    invalid = [
        name for name, value in settings.items()
        if not value or value.lower() in _EXAMPLE_VALUES
    ]
    if invalid:
        # 只记录变量名，避免错误信息再次泄漏配置值。
        message = '安全配置缺失或不安全: ' + ', '.join(invalid)
        if not debug:
            app.logger.error(message)
            raise RuntimeError(message)
        app.logger.warning(message + '；当前仅允许本机开发调试')

    app.config['ADMIN_USERNAME'] = _admin_username()
    app.secret_key = secrets.token_hex(32) if debug and 'SECRET_KEY' in invalid else secret_key


def get_config():
    """获取系统配置"""
    background = _BACKGROUND_CONFIG.get()
    if background is not None:
        return copy.deepcopy(background)
    cache_key = 'urp.config_snapshot'
    if has_request_context() and cache_key in request.environ:
        return copy.deepcopy(request.environ[cache_key])
    default_config = {
        'urp_url': 'http://your-urp-url.com',
        'current_url_index': 0,
        'urp_urls': [
            'http://your-urp-url-1.com',
            'http://your-urp-url-2.com'
        ],
        'semester_start': '2026-03-02',
        'grades_require_member': True,
        'member_page_enabled': True,
        'database': {
            'type': 'sqlite',
            'sqlite_path': 'data/urp_helper.db',
            'mysql': {
                'host': '',
                'port': 3306,
                'database': 'urp_helper',
                'user': '',
                'password': '',
            }
        },
    }
    config = load_json_file(CONFIG_FILE, default_config)
    if not isinstance(config, dict):
        return default_config
    config.setdefault('member_page_enabled', True)
    if has_request_context():
        request.environ[cache_key] = copy.deepcopy(config)
    return config


def save_config(config):
    """保存系统配置"""
    save_json_file(CONFIG_FILE, config)
    if has_request_context():
        request.environ.pop('urp.config_snapshot', None)


def set_request_urp_url(url):
    if has_request_context():
        setattr(g, _REQUEST_URL_KEY, normalize_urp_url(url))


@contextmanager
def use_config_snapshot(config):
    """让登录线程沿用请求发起时的模式与网关配置。"""
    token = _BACKGROUND_CONFIG.set(config)
    try:
        yield
    finally:
        _BACKGROUND_CONFIG.reset(token)


def get_current_urp_url():
    """获取当前使用的教务系统URL"""
    if has_request_context() and hasattr(g, _REQUEST_URL_KEY):
        return getattr(g, _REQUEST_URL_KEY)

    config = get_config()
    current = _legacy_urp_url(config)
    if 'urp_routing' in config:
        candidates = _active_urp_urls(get_urp_routing(config))
        current = candidates[0] if candidates else ''
    elif is_valid_urp_url(current) and _url_origin(current) == _LEGACY_VPN_ORIGIN:
        current = get_urp_routing(config)['vpn_url'] or current
    set_request_urp_url(current)
    return current


@contextmanager
def _config_file_lock():
    """锁住独立文件，确保替换配置文件时多个 worker 仍使用同一把锁。"""
    path = os.path.abspath(CONFIG_FILE) + '.lock'
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        # 关闭文件描述符时释放锁。
        yield


def update_config(mutator):
    with _CONFIG_LOCK, _config_file_lock():
        if has_request_context():
            request.environ.pop('urp.config_snapshot', None)
        config = get_config()
        mutator(config)
        save_config(config)
        return config
