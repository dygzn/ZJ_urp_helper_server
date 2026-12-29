"""
配置管理服务
"""
import json
import logging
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
_REQUIRED_JSON = object()
# 已经读过或保存过配置的进程不能在文件消失后重新切回默认数据库。
_known_config_paths = set()
_BACKGROUND_CONFIG = ContextVar('urp_background_config', default=None)
_CAMPUS_HOST = '192.168.16.207'
_CAMPUS_PORTS = (9001, 9002, 9003, 9004)
_RESERVED_GATEWAY = ('223.112.21.198', 6443)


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


def _routing_url(value):
    if not is_valid_urp_url(value):
        raise ValueError('请输入完整的 HTTP 或 HTTPS 教务网址。')
    value = value.strip()
    parsed = urlparse(value)
    if (parsed.username is not None or parsed.params or parsed.query or parsed.fragment
            or parsed.port == 0 or any(char.isspace() or char == '\\' for char in value)):
        raise ValueError('教务网址不能包含凭据、查询参数或片段。')
    return normalize_urp_url(f'{parsed.scheme}://{parsed.netloc.lower()}{parsed.path}')


def _url_origin(url):
    parsed = urlparse(url)
    return parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def campus_transport_port(url):
    for port in _CAMPUS_PORTS:
        if normalize_urp_url(url) == f'http://{_CAMPUS_HOST}:{port}/':
            return port
    return None


def validate_urp_routing(value):
    """校验并规范化管理员提交的线路配置。"""
    if not isinstance(value, dict):
        raise ValueError('教务线路配置无效。')
    direct = value.get('direct_urls')
    if not isinstance(direct, list) or len(direct) > 16:
        raise ValueError('直连线路最多可配置 16 条。')
    lines, origins = [], set()
    for row in direct:
        if not isinstance(row, dict) or not isinstance(row.get('enabled'), bool):
            raise ValueError('直连线路配置无效。')
        url = _routing_url(row.get('url'))
        origin = _url_origin(url)
        if origin in origins or origin == _RESERVED_GATEWAY:
            raise ValueError('请使用不重复的教务地址，不能填写网关地址。')
        origins.add(origin)
        lines.append({'url': url, 'enabled': row['enabled']})

    transport = value.get('transport', 'zerotier')
    if transport not in ('zerotier', 'auto', 'v5vpn'):
        raise ValueError('请选择 ZeroTier、V5VPN 或自动切换。')
    if transport == 'v5vpn':
        enabled = [row['url'] for row in lines if row['enabled']]
        if not enabled or not all(campus_transport_port(url) for url in enabled):
            raise ValueError('V5VPN 仅支持 http://192.168.16.207:9001/ 至 9004/，请至少启用一个有效端口。')
    return {'transport': transport, 'direct_urls': lines}


def urp_routing_config_version(settings):
    """生成教务线路配置的确定性乐观锁版本标识。"""
    canonical = {
        'transport': str((settings or {}).get('transport') or 'zerotier'),
        'direct_urls': [
            {
                'url': normalize_urp_url(item.get('url')),
                'enabled': bool(item.get('enabled')),
            }
            for item in ((settings or {}).get('direct_urls') or [])
            if isinstance(item, dict)
        ],
    }
    raw = json.dumps(canonical, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:24]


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


def get_urp_routing(config=None, *, fresh=False):
    """兼容旧 URL 列表，仅选取教务地址。"""
    if config is None:
        if fresh and has_request_context():
            request.environ.pop('urp.config_snapshot', None)
        config = get_config()
    if 'urp_routing' in config:
        try:
            return validate_urp_routing(config['urp_routing'])
        except ValueError:
            return {'transport': 'zerotier', 'direct_urls': []}

    current = _legacy_urp_url(config)
    urls = config.get('urp_urls')
    urls = urls if isinstance(urls, list) and urls else [current]
    lines, origins = [], set()
    for value in urls:
        try:
            url = _routing_url(value)
        except ValueError:
            continue
        parsed = urlparse(url)
        if parsed.hostname.startswith('your-urp-url'):
            continue
        if _url_origin(url) == _RESERVED_GATEWAY:
            continue
        candidates = [url]
        if _is_campus_line(url):
            candidates = [f'{parsed.scheme}://{_CAMPUS_HOST}:{port}{parsed.path}' for port in _CAMPUS_PORTS]
        for candidate in candidates:
            origin = _url_origin(candidate)
            if origin not in origins:
                origins.add(origin)
                lines.append({'url': candidate, 'enabled': True})

    return {'transport': 'zerotier', 'direct_urls': lines}


def _active_urp_urls(settings):
    return [row['url'] for row in settings['direct_urls'] if row['enabled']]


def urp_login_candidates(preferred):
    """已受管理的目标服从模式和启用设置，兼容内部明确指定的其他目标。"""
    config = get_config()
    settings = get_urp_routing(config)
    direct = settings['direct_urls']
    preferred = normalize_urp_url(preferred)
    managed = 'urp_routing' in config or any(_is_campus_line(row['url']) for row in direct)
    configured = {row['url'] for row in direct}
    if is_valid_urp_url(preferred) and _url_origin(preferred) == _RESERVED_GATEWAY:
        return _active_urp_urls(settings), True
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
        if default is _REQUIRED_JSON:
            raise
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


class ConfigUnavailable(RuntimeError):
    """核心配置读取失败。消息不含路径、配置内容和底层异常。"""


def _default_config():
    return {
        'urp_url': 'http://your-urp-url.com',
        'current_url_index': 0,
        'urp_urls': [
            'http://your-urp-url-1.com',
            'http://your-urp-url-2.com'
        ],
        'semester_start': '2026-03-02',
        'grades_require_member': True,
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


def _remember_config(path):
    # 只记录“已经配置过”。跨进程和重启均可识别，标记中不保存任何配置数据。
    if path in _known_config_paths or not os.path.isfile(path):
        return
    try:
        with open(path + '.initialized', 'xb'):
            pass
    except FileExistsError:
        pass
    except OSError as error:
        # 只读部署仍可读现有文件，当前进程继续防止缺失时回退。
        logging.getLogger(__name__).warning('无法创建配置初始化标记 (%s)', type(error).__name__)
    _known_config_paths.add(path)


def _read_config():
    path = os.path.abspath(CONFIG_FILE)
    try:
        config = load_json_file(CONFIG_FILE, _REQUIRED_JSON)
    except FileNotFoundError as error:
        if (path not in _known_config_paths and not os.path.lexists(path)
                and not os.path.lexists(path + '.initialized')):
            return _default_config()
        raise ConfigUnavailable('系统配置文件缺失') from error
    except (OSError, ValueError, RecursionError) as error:
        _remember_config(path)
        raise ConfigUnavailable('系统配置文件无法读取或解析') from error

    _remember_config(path)
    if not isinstance(config, dict):
        raise ConfigUnavailable('系统配置必须是 JSON 对象')
    database = config.get('database', {})
    if (not isinstance(database, dict)
            or str(database.get('type', 'sqlite')).lower() not in ('sqlite', 'mysql')
            or not isinstance(database.get('mysql', {}), dict)):
        raise ConfigUnavailable('数据库配置格式无效')
    return config


def get_config(*, fresh=False):
    """获取系统配置"""
    background = _BACKGROUND_CONFIG.get()
    if not fresh and background is not None:
        return copy.deepcopy(background)
    cache_key = 'urp.config_snapshot'
    if not fresh and has_request_context() and cache_key in request.environ:
        return copy.deepcopy(request.environ[cache_key])
    config = _read_config()
    if not fresh and has_request_context():
        request.environ[cache_key] = copy.deepcopy(config)
    return config


def save_config(config):
    """保存系统配置"""
    save_json_file(CONFIG_FILE, config)
    _remember_config(os.path.abspath(CONFIG_FILE))
    if has_request_context():
        request.environ.pop('urp.config_snapshot', None)


def set_request_urp_url(url):
    if has_request_context():
        setattr(g, _REQUEST_URL_KEY, normalize_urp_url(url))


@contextmanager
def use_config_snapshot(config):
    """让登录线程沿用请求发起时的连接模式与地址。"""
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
    elif is_valid_urp_url(current) and _url_origin(current) == _RESERVED_GATEWAY:
        current = next(iter(_active_urp_urls(get_urp_routing(config))), '')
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
        # 后台任务可能带有旧快照。只能在持锁后基于实际文件修改。
        config = get_config(fresh=True)
        mutator(config)
        save_config(config)
        return config
