"""固定实验站的 WebForms 适配层；不接受客户端传入目标 URL。"""
import io
import hashlib
import json
import logging
import os
import re
import threading
import time
import weakref
from functools import wraps
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from database import get_db
from services.config_service import save_json_file
from services.urp_transport import LAB_HOST, LabTransportAdapter


BASE = f'http://{LAB_HOST}'
LOGIN = '/gzc_index/index.aspx'
CAPTCHA = '/gzc_index/GenerateIdentifyingCode.aspx'
MAX_PDF = 20 * 1024 * 1024
MAX_ATTACHMENT = 20 * 1024 * 1024
UPLOAD_TIMEOUT = (15, 120)
UNVERIFIED_UPLOAD = '未能确认文件上传结果，请先刷新任务或到实验站核对，勿重复提交'
WEB_REPORT_STATUS = re.compile(r'(?:(?:实验|预习)?报告)?(?:提交|上传)?状\s*态\s*[:：]?\s*(.+)')
WEB_SUBMITTED_STATUS = re.compile(r'(?:预习报告|实验报告|报告)?(?:待评阅|待批阅|已提交|已上传|已评阅|已批阅)[。！!]?')
UPLOAD_SIZE_ERRORS = {
    404: r'\b404\.13\b|\bCONTENT_LENGTH_TOO_LARGE\b',
    500: r'maximum request length exceeded|超过了?最大请求长度',
}
SESSION_TTL = 30 * 60
COOKIE_ROOT = Path('data/lab-cookies')
_states = {}
_states_lock = threading.RLock()
_operation_locks = weakref.WeakValueDictionary()
_logger = logging.getLogger(__name__)


def _account_lock(username):
    with _states_lock:
        lock = _operation_locks.get(username)
        if lock is None:
            lock = threading.RLock()
            _operation_locks[username] = lock
        return lock


def _serialized(action):
    """同一账号的查询、上传及解绑串行，避免解绑后写回旧 Cookie。"""
    @wraps(action)
    def run(key, *args, **kwargs):
        with _account_lock(key[0]):
            result = action(key, *args, **kwargs)
            with _states_lock:
                state = _states.get(key)
            if state and state.get('list_url'):
                _save_cookies(key, state)
            return result
    return run


def forget_temporary_lab_session(username, device_id):
    """临时登录结束时，仅清掉这次设备的实验站会话。"""
    with _account_lock(username), _states_lock:
        _states.pop((username, ('temporary', device_id)), None)
    try:
        from services.lab_upload_queue import cancel_queued_tasks
        cancel_queued_tasks(username, device_id=device_id, temporary_only=True,
                            error_code='TEMP_SESSION_EXPIRED',
                            reason='临时登录已失效，排队中的后台提交已取消，请重新登录后提交')
    except Exception:
        pass


def has_active_memory_session(key):
    """只读检查当前进程内存中是否有未过期的实验站会话，不触发网络或延长会话。"""
    with _states_lock:
        state = _states.get(key)
        if not state or 'login_html' in state:
            return False
        at = state.get('at')
        if at is not None and time.monotonic() - at > SESSION_TTL:
            return False
        return bool(state.get('list_url') or state.get('items'))


def has_persisted_auth(key):
    """检查持久设备是否仍具备跨 worker 有效的实验站凭证或磁盘 Cookie。"""
    if isinstance(key[1], tuple):
        return False
    path = _cookie_path(key)
    if path is not None and path.is_file():
        return True
    try:
        return credential_status(key[0])
    except Exception:
        return False


def discard_memory_session(key):
    """仅清理本进程内存中的实验站会话缓存。"""
    with _states_lock:
        _states.pop(key, None)


def can_restore_or_relogin(key):
    """判断本机是否具备继续访问实验站的条件（内存会话、磁盘 Cookie 或已绑定实验站密码）。"""
    if has_active_memory_session(key):
        return True
    return has_persisted_auth(key)


def cached_listing_snapshot(key):
    """只读获取内存中的最近列表快照，用于补全任务标识与预检已知附件能力。"""
    with _states_lock:
        state = _states.get(key)
        if not state or 'login_html' in state:
            return None
        return state.get('listing')


class LabError(Exception):
    pass


class LabSessionExpired(LabError):
    pass


class LabUploadValidation(LabError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


class LabUploadUnverified(LabError):
    pass


class LabHttpError(LabError):
    def __init__(self, response, *, file_upload=False):
        self.status_code = response.status_code
        pattern = UPLOAD_SIZE_ERRORS.get(self.status_code)
        self.upload_too_large = file_upload and (
            self.status_code == 413 or bool(pattern and re.search(pattern, response.text, re.I)))
        super().__init__(f'实验站返回 HTTP {self.status_code}')


@_serialized
def session_snapshot(key):
    """读取本设备尚未过期的实验列表，不触发登录或延长会话。"""
    with _states_lock:
        state = _states.get(key)
        if not state or time.monotonic() - state['at'] > SESSION_TTL or not state.get('list_url'):
            return None
        try:
            return parse_list(state)
        except LabError:
            return None


def _cipher():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise LabError('服务器缺少 cryptography 依赖，请安装 requirements.txt') from exc
    key = os.environ.get('LAB_CREDENTIAL_KEY', '')
    if not key:
        raise LabError('服务器尚未配置 LAB_CREDENTIAL_KEY，不能安全保存实验站密码')
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise LabError('LAB_CREDENTIAL_KEY 格式无效') from exc


def credential_status(username):
    with get_db() as conn:
        row = conn.execute('SELECT username FROM lab_credentials WHERE username = ?', (username,)).fetchone()
    return bool(row)


def save_credential(username, password):
    token = _cipher().encrypt(password.encode()).decode()
    with get_db() as conn:
        conn.execute('INSERT OR REPLACE INTO lab_credentials (username, password_ciphertext, updated_at) VALUES (?, ?, ?)',
                     (username, token, str(int(time.time()))))


def read_credential(username):
    with get_db() as conn:
        row = conn.execute('SELECT password_ciphertext FROM lab_credentials WHERE username = ?', (username,)).fetchone()
    if not row:
        raise LabError('请先输入实验站密码')
    try:
        cipher = _cipher()
        return cipher.decrypt(row['password_ciphertext'].encode()).decode()
    except LabError:
        raise
    except Exception as exc:
        raise LabError('已保存的密码无法解密，请联系管理员检查加密密钥') from exc


def remove_credential(username):
    with _account_lock(username):
        with get_db() as conn:
            conn.execute('DELETE FROM lab_credentials WHERE username = ?', (username,))
        with _states_lock:
            for key in list(_states):
                if key[0] == username:
                    _states.pop(key, None)
        for path in _cookie_directory(username).glob('*.json'):
            path.unlink(missing_ok=True)
    try:
        from services.lab_upload_queue import cancel_queued_tasks
        cancel_queued_tasks(username, error_code='LAB_CREDENTIAL_UNBOUND',
                            reason='已解除实验站密码绑定，排队中的后台提交已取消')
    except Exception:
        pass


def _cookie_directory(username):
    return COOKIE_ROOT / hashlib.sha256(username.encode()).hexdigest()


def _cookie_path(key):
    username, device = key
    if isinstance(device, tuple):  # 十分钟临时登录仅使用内存。
        return None
    return _cookie_directory(username) / (hashlib.sha256(device.encode()).hexdigest() + '.json')


def _save_cookies(key, state):
    jar = getattr(state.get('session'), 'cookies', None)
    if not isinstance(jar, requests.cookies.RequestsCookieJar):
        return
    path = _cookie_path(key)
    if path is None:
        return
    cookies = [{field: getattr(cookie, field) for field in ('name', 'value', 'domain', 'path', 'secure', 'expires')}
               for cookie in jar if not cookie.is_expired()]
    if cookies == state.get('saved_cookies'):
        return
    try:
        if cookies:
            save_json_file(path, {'list_url': state['list_url'], 'cookies': cookies})
        else:
            path.unlink(missing_ok=True)
        state['saved_cookies'] = cookies
    except OSError:
        _logger.warning('无法保存实验站 Cookie')


def _discard_session(key):
    with _states_lock:
        _states.pop(key, None)
        path = _cookie_path(key)
        if path:
            path.unlink(missing_ok=True)


def _safe_url(url):
    absolute = urljoin(BASE, url)
    parsed = urlparse(absolute)
    if parsed.scheme != 'http' or parsed.netloc != LAB_HOST:
        raise LabError('实验站返回了不安全的跳转地址')
    return absolute


def _request(session, method, url, _hops=0, timeout=(5, 20), **kwargs):
    if _hops > 5:
        raise LabError('实验站跳转次数过多')
    try:
        response = session.request(method, _safe_url(url), timeout=timeout, allow_redirects=False, **kwargs)
    except requests.RequestException as exc:
        raise LabError('无法连接实验站，请确认服务器 VPN 已连接') from exc
    if response.status_code in (301, 302, 303, 307, 308):
        location = response.headers.get('Location', '')
        if not location:
            raise LabError('实验站跳转缺少目标地址')
        return _request(session, 'GET', urljoin(response.url, location), _hops=_hops + 1)
    if response.status_code != 200:
        raise LabHttpError(response, file_upload=method == 'POST' and bool(kwargs.get('files')))
    if 'text/html' in response.headers.get('Content-Type', '').lower() and response.encoding in (None, 'ISO-8859-1'):
        response.encoding = response.apparent_encoding
    return response


def _fields(soup):
    result = {}
    for element in soup.select('input[name]'):
        if element.get('type', '').lower() not in ('file', 'submit', 'button', 'image'):
            result[element['name']] = element.get('value', '')
    for element in soup.select('select[name]'):
        selected = element.select_one('option[selected]') or element.select_one('option')
        if selected:
            result[element['name']] = selected.get('value', '')
    return result


class _LabUploadAdapter(LabTransportAdapter):
    def send(self, request, **kwargs):
        # 保留 multipart 边界和 Content-Length，让 urllib3 分块写入慢速校园网。
        # 直接传 bytes 会一次 sendall，整份报告共用一次 socket 写入超时。
        if isinstance(request.body, bytes) and request.headers.get('Content-Type', '').startswith('multipart/form-data;'):
            request.body = io.BytesIO(request.body)
        return super().send(request, **kwargs)


def _new_state():
    session = requests.Session()
    session.trust_env = False
    adapter = _LabUploadAdapter()
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    session.headers['User-Agent'] = 'Mozilla/5.0 (compatible; URP-Lab-Assistant/1.0)'
    return {'session': session, 'at': time.monotonic(), 'page': None, 'list_url': None, 'items': {}}


def _put(key, state):
    with _states_lock:
        now = time.monotonic()
        for old_key, old_state in list(_states.items()):
            if now - old_state['at'] > SESSION_TTL:
                _states.pop(old_key, None)
        state['at'] = now
        _states[key] = state


def _get(key, *, pending_login=False):
    with _states_lock:
        state = _states.get(key)
        if (state and (pending_login or 'login_html' not in state)
                and time.monotonic() - state['at'] <= SESSION_TTL):
            state['at'] = time.monotonic()
            return state
    if restore_listing(key) is not None:
        with _states_lock:
            state = _states.get(key)
            if state:
                return state
    raise LabSessionExpired('实验站会话已过期，请重新登录查询')


@_serialized
def restore_listing(key):
    """用当前设备的 Cookie 重新获取列表及其 WebForms 字段。"""
    state = _new_state()
    with _states_lock:
        old = _states.get(key) or {}
        jar = getattr(old.get('session'), 'cookies', None)
        if old.get('list_url') and isinstance(jar, requests.cookies.RequestsCookieJar) and jar:
            state['session'].cookies.update(jar)
            state['list_url'] = old['list_url']
            state['saved_cookies'] = old.get('saved_cookies')
    if not state['list_url']:
        path = _cookie_path(key)
        if path is None:
            return None
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            state['list_url'] = _safe_url(saved['list_url'])
            for cookie in saved['cookies']:
                state['session'].cookies.set(**cookie)
            state['saved_cookies'] = saved['cookies']
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, KeyError, LabError):
            _discard_session(key)
            return None
        except OSError as exc:
            raise LabError('实验站会话缓存暂时无法读取，请稍后重试') from exc
    state['session'].cookies.clear_expired_cookies()
    if not state['session'].cookies:
        _discard_session(key)
        return None
    try:
        state['page'] = _request(state['session'], 'GET', state['list_url'])
        listing = parse_list(state)
    except LabSessionExpired:
        _discard_session(key)
        return None
    except LabHttpError as exc:
        if exc.status_code != 401:
            raise
        _discard_session(key)
        return None
    _put(key, state)
    return listing


@_serialized
def query_list(key, password=None, bind_password=False):
    # 绑定一个新输入的密码前，必须先让实验站验证它。
    if not (bind_password and password):
        listing = restore_listing(key)
        if listing is not None:
            return listing
    password = password or read_credential(key[0])
    listing = login_and_list(key, key[0], password)
    if bind_password:
        save_credential(key[0], password)
    return listing


def new_captcha(key):
    state = _new_state()
    login = _request(state['session'], 'GET', LOGIN)
    state['login_html'] = login.text
    image = _request(state['session'], 'GET', CAPTCHA)
    if len(image.content) > 200_000:
        raise LabError('实验站验证码格式异常')
    if image.content.startswith((b'GIF87a', b'GIF89a')):
        mime = 'image/gif'
    elif image.content.startswith(b'\x89PNG\r\n\x1a\n'):
        mime = 'image/png'
    elif image.content.startswith(b'\xff\xd8\xff'):
        mime = 'image/jpeg'
    else:
        raise LabError('实验站验证码格式异常')
    _put(key, state)
    return image.content, mime


def _find_list_link(soup):
    for a in soup.select('a[href]'):
        if 'xkkebiaoForKC.aspx' in a['href']:
            return _safe_url(a['href'])
    match = re.search(r"(?:/student/|\.\./student/)xkkebiaoForKC\.aspx\?[^'\"\s<>]+", str(soup), re.I)
    if match:
        return _safe_url(match.group(0).replace('&amp;', '&'))
    for a in soup.select('a[href]'):
        if urlparse(a['href']).path.lower().endswith('/xkkebiao.aspx'):
            return _safe_url(a['href'])
    return None


def _postback(state, target, overrides=None):
    if not re.fullmatch(r'[\w$]+', target):
        raise LabError('实验站操作标识无效')
    fields = _fields(BeautifulSoup(state['page'].text, 'html.parser'))
    fields.update(overrides or {})
    fields['__EVENTTARGET'] = target
    fields['__EVENTARGUMENT'] = ''
    return _request(state['session'], 'POST', state['page'].url, data=fields)


def _login_failure_kind(html):
    """仅根据实验站明确给出的错误字样分类；未知原因不能归咎于密码。"""
    text = BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)
    # WebForms 常把提示写入 alert 脚本，get_text 不会包含脚本内容。
    scripts = ' '.join(script.get_text(' ', strip=True) for script in BeautifulSoup(html, 'html.parser').select('script'))
    evidence = f'{text} {scripts}'
    if re.search(r'(?:验证码|校验码).{0,10}(?:错误|不正确|有误|不匹配|失效|过期)', evidence):
        return 'captcha'
    if re.search(r'(?:密码|账号|用户名).{0,12}(?:错误|不正确|有误|不存在|被锁定)', evidence):
        return 'credentials'
    return 'unknown'


@_serialized
def login_and_list(key, username, password):
    try:
        import ddddocr
        ocr = ddddocr.DdddOcr(show_ad=False)
    except Exception as exc:
        raise LabError('服务器验证码识别组件不可用，请检查 ddddocr 依赖') from exc

    response = None
    state = None
    for _ in range(3):
        image, _ = new_captcha(key)
        try:
            captcha = re.sub(r'[^0-9A-Za-z]', '', ocr.classification(image) or '')
        except Exception as exc:
            raise LabError('实验站验证码识别失败，请稍后重试') from exc
        if len(captcha) != 4:
            continue
        state = _get(key, pending_login=True)
        soup = BeautifulSoup(state['login_html'], 'html.parser')
        fields = _fields(soup)
        fields.update({'UserName': username, 'PassWord': password, 'txtIdentifyingCode': captcha})
        submit = soup.select_one('input[name=btnLogin]')
        if submit:
            fields['btnLogin'] = submit.get('value', '')
        response = _request(state['session'], 'POST', LOGIN, data=fields)
        intermediate = BeautifulSoup(response.text, 'html.parser')
        enter = intermediate.select_one('input[type=submit][name=Button1]')
        if enter and '进入管理' in enter.get('value', '') and not intermediate.select_one('input[name=PassWord]'):
            enter_fields = _fields(intermediate)
            enter_fields['Button1'] = enter.get('value', '')
            response = _request(state['session'], 'POST', response.url, data=enter_fields)
        if '/gzc_index/' not in urlparse(response.url).path.lower() and 'name="PassWord"' not in response.text:
            break
        failure_kind = _login_failure_kind(response.text)
        _logger.info('lab login rejected: path=%s reason=%s', urlparse(response.url).path, failure_kind)
        if failure_kind == 'captcha':
            continue
        if failure_kind == 'credentials':
            raise LabError('实验站明确提示账号或密码有误，请核对实验站账号与密码')
        raise LabError('实验站拒绝登录，无法确认原因；请稍后重试或到原站核对')
    else:
        raise LabError('实验站验证码自动识别失败，请重新点击查询')
    link = _find_list_link(BeautifulSoup(response.text, 'html.parser'))
    if not link:
        raise LabError('已登录，但未找到实验列表入口；请检查实验站页面是否改版')
    state['page'] = _request(state['session'], 'GET', link)
    listing = parse_list(state)
    state['list_url'] = link
    state.pop('login_html', None)
    _put(key, state)
    return listing


def parse_list(state):
    soup = BeautifulSoup(state['page'].text, 'html.parser')
    _check_session(state['page'])
    select = soup.select_one('select[name=ddlxq]')
    if not select:
        raise LabError('实验站页面缺少学期选择器')
    semesters = [{'value': o.get('value', ''), 'label': o.get_text(' ', strip=True)} for o in select.select('option') if o.get('value')]
    fields = _fields(soup)
    selected = fields.get('ddlxq')
    mode = fields.get('ddlBaoGaoType', '')
    modes = [{'value': o['value'], 'label': o.get_text(' ', strip=True)}
             for o in soup.select('select[name=ddlBaoGaoType] option[value]') if o['value']]
    courses = [{'value': o['value'], 'label': o.get_text(' ', strip=True)}
               for o in soup.select('select[name=ddlkc] option[value]')]
    if not selected and semesters:
        selected = semesters[0]['value']
    items = []
    state['items'] = {}
    table = soup.select_one('table#gvUser')
    if not table:
        action = next((a for a in soup.select('a[onclick], a[href]')
                       if re.search(r'\$lb(?:yx|bg)', f"{a.get('href', '')} {a.get('onclick', '')}")), None)
        table = action.find_parent('table') if action else None
    headers = [cell.get_text(' ', strip=True) for cell in table.select('tr th')] if table else []
    for row in table.select('tr') if table else []:
        columns = row.find_all('td', recursive=False)
        if not columns or len(columns) == 1 and columns[0].has_attr('colspan'):
            continue
        if len(columns) == 1 and columns[0].get_text(strip=True).rstrip('!！') == '没有数据记录':
            continue
        actions = {}
        for a in row.select('a[onclick], a[href]'):
            source = f"{a.get('href', '')} {a.get('onclick', '')}"
            match = re.search(r"__doPostBack\(['\"]([^'\"]+)['\"]", source)
            if match:
                label = a.get_text(strip=True)
                if match.group(1).endswith('$lbyx') or label == '预习报告':
                    actions['pre'] = match.group(1)
                elif match.group(1).endswith('$lbbg') or label == '实验报告':
                    actions['report'] = match.group(1)
        cells = [c.get_text(' ', strip=True) for c in columns]
        if not cells:
            continue
        key = str(len(items))
        state['items'][key] = actions
        # 行号和报告字段可能在重登后变化，不能用它们定位上传对象。
        identity = [value for index, value in enumerate(cells)
                    if not re.search(r'编号|序号|报告|状态|成绩|分数|考核', headers[index] if index < len(headers) else '')
                    and not columns[index].select('a[onclick], a[href]')]
        identity_parts = [mode, identity]
        if fields.get('ddlkc'):
            identity_parts.append(fields['ddlkc'])
        task_key = hashlib.sha256(json.dumps(identity_parts, ensure_ascii=False).encode()).hexdigest()
        items.append({'id': key, 'task_key': task_key, 'cells': cells,
                      'pre': 'pre' in actions, 'report': 'report' in actions,
                      'reports': state.get('report_statuses', {}).get((selected, task_key), {})})
    result = {'semesters': semesters, 'semester': selected, 'mode': mode, 'modes': modes,
              'course': fields.get('ddlkc', ''), 'courses': courses, 'headers': headers, 'items': items}
    state['listing'] = result
    return result


def _check_session(page):
    soup = BeautifulSoup(page.text, 'html.parser')
    scripts = ' '.join(script.get_text() for script in soup.select('script'))
    if ('/gzc_index/' in urlparse(getattr(page, 'url', '')).path.lower()
            or soup.select_one('input[name=PassWord]')
            or re.search(r'长时间没有操作本系统|请重新登[录陆]', scripts)):
        raise LabSessionExpired('实验站登录已过期，请重新登录查询')


def _with_relogin(key, action):
    """只重试未发送文件的操作；临时登录或未绑定密码时保留原有登录入口。"""
    try:
        return action()
    except LabSessionExpired:
        _discard_session(key)
        if isinstance(key[1], tuple) or not credential_status(key[0]):
            raise
    try:
        password = read_credential(key[0])
        login_and_list(key, key[0], password)
    except LabError as exc:
        _discard_session(key)
        raise LabSessionExpired(f'自动重新登录失败：{exc}。请重新输入实验站密码查询，无需解绑') from exc
    try:
        return action()
    except LabSessionExpired:
        _discard_session(key)
        raise


def _select_listing(state, semester, mode=None, course=None, refresh=False):
    current = parse_list(state)
    changed = False
    if mode is not None and current['mode'] != mode:
        if mode not in {o['value'] for o in current['modes']}:
            raise LabError('实验站未提供所选报告类型')
        state['page'] = _postback(state, 'ddlBaoGaoType', {'ddlBaoGaoType': mode})
        current = parse_list(state)
        changed = True
    if semester != current['semester'] or (refresh and not changed and course is None):
        if semester not in {o['value'] for o in current['semesters']}:
            raise LabError('无效的学期')
        state['page'] = _postback(state, 'ddlxq', {'ddlxq': semester})
        current = parse_list(state)
        changed = True
    if course is not None and (course != current['course'] or (refresh and not changed)):
        if course not in {o['value'] for o in current['courses']}:
            raise LabError('实验站未提供所选课程，请重新查询')
        soup = BeautifulSoup(state['page'].text, 'html.parser')
        button = next((b for b in soup.select('button[onclick]') if '查询' in b.get_text(strip=True)), None)
        target = re.search(r"__doPostBack\(['\"]([\w$]+)['\"]", button['onclick']) if button else None
        if not target:
            raise LabError('实验站页面缺少课程查询入口')
        state['page'] = _postback(state, target.group(1), {'ddlkc': course})
        current = parse_list(state)
    if (semester != current['semester'] or (mode is not None and mode != current['mode'])
            or (course is not None and course != current['course'])):
        raise LabError('实验站返回的筛选条件与选择不一致，请重新查询')
    return current


@_serialized
def change_semester(key, semester, mode=None, course=None):
    return _with_relogin(key, lambda: _select_listing(_get(key), semester, mode, course, refresh=True))


def _attachment_status(soup):
    control = soup.select_one('input[type=file][name=UpFile2]')
    row = control.find_parent('tr') if control else None
    if row is None:
        row = next((item for item in soup.select('tr')
                    if (cell := item.find('td', recursive=False)) and cell.get_text(strip=True) == '其他附件'), None)
    name = hint = ''
    if row is not None:
        link = row.find('a', href=True)
        name = link.get_text(' ', strip=True) if link else ''
        hint = next((part.strip() for part in row.strings
                     if not part.find_parent('a') and re.search(r'文件大小|附件格式', part)), '')
    return row, {'supports_attachment': control is not None, 'attachment_name': name, 'attachment_hint': hint}


def parse_report_status(page, *, web=False):
    _check_session(page)
    return _parse_report_form(BeautifulSoup(page.text, 'html.parser'), web=web)


def _parse_report_form(soup, *, web):
    file_input = soup.select_one('input[type=file][name=UpFile]')
    form = file_input.find_parent('form') if file_input else None
    attachment_row, attachment_info = _attachment_status(form or soup)
    row = file_input.find_parent('tr') if file_input else None
    if not row:
        row = next((row for row in soup.select('tr')
                    if row.find('td') and row.find('td').get_text(strip=True) in ('实验报告', '预习报告')), None)
    file_link = next((a for a in row.select('a[href]')
                      if re.search(r'\.pdf(?:[?#]|$)', a['href'], re.I)
                      or a.get_text(strip=True).lower().endswith('.pdf')), None) if row and row is not attachment_row else None
    file_name = file_link.get_text(' ', strip=True) if file_link else ''
    site_status = ''
    for value in soup.strings:
        if attachment_row is not None and attachment_row in value.parents:
            continue
        text = value.strip()
        if web:
            if '状' not in text:
                continue
            # “提交状态”可能拆成多个标签或单元格。优先读整行，避免遗漏同一行的失败提示。
            match = None
            for container in (value.find_parent('tr'), value.find_parent(['td', 'th', 'p', 'div']), value.parent):
                if container is None or container is attachment_row:
                    continue
                match = WEB_REPORT_STATUS.fullmatch(container.get_text(strip=True)[:80])
                if match:
                    break
            if not match:
                match = WEB_REPORT_STATUS.fullmatch(text[:80])
        else:
            match = re.fullmatch(r'状态\s*[:：]\s*(.{1,80})', text)
        if match:
            site_status = match.group(1).strip()
            break
    if not file_input and not row and not site_status:
        raise LabError('实验站报告页面发生变化，无法核实提交状态')
    status = 'unknown'
    if re.search(r'未提交|未上传', site_status):
        status = 'not_submitted'
    elif re.search(r'退回|驳回|重交', site_status):
        status = 'returned'
    elif WEB_SUBMITTED_STATUS.fullmatch(site_status):
        status = 'submitted'
    elif not web and re.search(r'待评阅|待批阅|已提交|已上传|已评阅|已批阅', site_status):
        status = 'submitted'
    elif file_name and (not web or not site_status):
        # 旧客户端沿用文件名兜底。Web 不能用旧文件覆盖无法识别的原站状态。
        status = 'submitted'
    label = site_status or ('已上传文件' if file_name else '未见已上传文件')
    return {'status': status, 'label': label, 'site_status': site_status, 'file_name': file_name, **attachment_info}


@_serialized
def submission_statuses(key, semester, task_key=None, mode=None, course=None, *, include_attachment=False):
    """仅打开报告查看表单；无文件上传，不下载已上传的报告。"""
    def run():
        state = _get(key)
        current = _select_listing(state, semester, mode, course)
        tasks = [item for item in current['items'] if not task_key or item['task_key'] == task_key]
        if task_key and len(tasks) != 1:
            raise LabError('实验任务已变化或无法唯一匹配，请重新查询后选择报告')
        for item in tasks:
            reports = {}
            for kind in ('pre', 'report'):
                target = state['items'][item['id']].get(kind)
                if not target:
                    reports[kind] = {'status': 'unknown', 'label': '实验站未提供查看入口',
                                     'file_name': '', 'site_status': ''}
                    continue
                try:
                    reports[kind] = parse_report_status(_postback(state, target), web=include_attachment)
                except LabSessionExpired:
                    raise
                except LabError:
                    reports[kind] = {'status': 'unknown', 'label': '状态读取失败，请刷新重试',
                                     'file_name': '', 'site_status': ''}
            for report in reports.values():
                if include_attachment:
                    report['status_read'] = 'supports_attachment' in report
                    report.setdefault('supports_attachment', False)
                    report.setdefault('attachment_name', '')
                    report.setdefault('attachment_hint', '')
                else:
                    for field in ('supports_attachment', 'attachment_name', 'attachment_hint'):
                        report.pop(field, None)
            state.setdefault('report_statuses', {})[(semester, item['task_key'])] = reports
        return parse_list(state)
    return _with_relogin(key, run)


def _upload_rejection_message(soup):
    error = soup.select_one('.validation-summary-errors, .field-validation-error')
    if error:
        text = error.get_text(' ', strip=True)
        if text:
            return text[:150]
    for script in soup.select('script'):
        content = script.get_text()
        for match in re.finditer(r"alert\s*\(\s*(['\"])((?:\\.|(?!\1).){1,300})\1\s*\)", content):
            text = re.sub(r'\\(.)', r'\1', match.group(2)).strip()
            if re.search(r'失败|错误|不允许|不支持|超过|过大|不能大于|不能为空|请选择|无效|禁止|非法|无法上传|不能上传', text):
                return text[:150]
            # 成功回执中也有文件大小、类型等信息。明确的错误提示仍优先。
            if not re.search(r'(?:上传|提交|保存)\s*成功', text) and re.search(r'格式|扩展名|后缀|类型|大小', text):
                return text[:150]
    return ''


def report_is_submitted(report):
    """同时检查持久化快照的原站文字，兼容旧解析器把含有「已上传」的文字一律记成成功。"""
    if not report or report.get('status') != 'submitted' or report.get('status_read') is False:
        return False
    label = report.get('site_status')
    return not label or bool(WEB_SUBMITTED_STATUS.fullmatch(str(label)))


def _upload_confirmed(before, after, result_soup):
    """核对本次提交。学校可能改名，附件和页面上的成功提示说明都不能证明主报告已交。"""
    if not after.get('status_read') or not report_is_submitted(after):
        return False
    if after.get('file_name') and after['file_name'] != before['file_name']:
        return True
    if before['status'] == 'not_submitted' and not before['file_name']:
        return True
    # 同名覆盖没有可见的文件变化，只接受上传响应中的明确成功弹窗。
    return any(re.match(
        r"""\s*(?:window\.)?alert\s*\(\s*(['"])(?:上传|提交)成功"""
        r"""(?:[，,！!。]\s*(?:等待教师评阅|文件大小\s*[:：]?\s*\d+(?:\.\d+)?\s*[KMG]B?))?[！!。]?\1\s*\)""",
        script.get_text(),
        re.I,
    ) for script in result_soup.select('script'))


def _clean_upload_name(filename, field):
    basename = (filename or '').replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(character for character in basename if character.isprintable()).strip()
    if not name or name in ('.', '..') or len(name.encode('utf-8')) > 255:
        label = '附件' if field == 'attachment' else '报告'
        raise LabUploadValidation(field, f'{label}文件名无效或过长，请重命名后重新选择')
    return name


@_serialized
def upload(key, item_id, kind, filename, data, semester=None, task_key=None, mode=None, course=None, *,
           attachment=None, web=False):
    if kind not in ('pre', 'report'):
        raise LabError('无效的报告类型')
    if (mode is not None or course is not None) and not (task_key and semester):
        raise LabError('缺少实验任务信息，请重新查询后选择报告')
    if web:
        filename = _clean_upload_name(filename, 'file')
    if not filename or not filename.lower().endswith('.pdf') or len(data) > MAX_PDF or len(data) < 8 or not data.startswith(b'%PDF-'):
        if web:
            raise LabUploadValidation('file', '请选择有效的 PDF 报告，文件大小不超过 20 MB')
        raise LabError('仅支持 20MB 以内的 PDF 文件')
    if attachment is not None:
        raw_name, attachment_data = attachment
        attachment_name = _clean_upload_name(raw_name, 'attachment')
        if not attachment_data:
            raise LabUploadValidation('attachment', '附件是空文件，请重新选择')
        if len(attachment_data) > MAX_ATTACHMENT:
            raise LabUploadValidation('attachment', '附件大小不能超过 20 MB')
    with _states_lock:
        old = _states.get(key)
        previous = old.get('listing') if old else None
    if previous and not task_key:
        item = next((item for item in previous['items'] if item['id'] == str(item_id)), None)
        if item:
            task_key = item['task_key']
            semester = previous['semester']

    def prepare():
        state = _get(key)
        if task_key and semester:
            current = _select_listing(state, semester, mode, course)
            matches = [item for item in current['items'] if item['task_key'] == task_key]
            if len(matches) != 1:
                raise LabError('实验任务已变化或无法唯一匹配，请重新查询后选择报告')
            current_id = matches[0]['id']
        else:
            # 兼容旧客户端的当前会话；不能用旧行号在新会话中重放。
            if state is not old:
                raise LabError('实验会话已恢复，请重新查询后选择报告')
            current_id = str(item_id)
        target = state['items'].get(current_id, {}).get(kind)
        if not target:
            raise LabError('该实验没有对应的报告提交入口')
        page = _postback(state, target)
        _check_session(page)
        return state, page

    state, page = _with_relogin(key, prepare)
    soup = BeautifulSoup(page.text, 'html.parser')
    file_input = soup.select_one('input[type=file][name=UpFile]')
    form = (file_input.find_parent('form') or soup) if (file_input and (web or attachment is not None)) else soup
    attachment_input = form.select_one('input[type=file][name=UpFile2]')
    if attachment is not None and not attachment_input:
        raise LabUploadValidation('attachment', '实验站当前表单不支持附件，本次未提交文件')
    submit = form.select_one('input[name=btnSubmit]')
    if not file_input or not submit:
        raise LabError('实验站上传表单发生变化，未提交文件')
    if web:
        # 使用即将提交的目标表单作基准，列表缓存可能早于上一次重交。
        before = _parse_report_form(soup, web=True)
    fields = _fields(form)
    fields['btnSubmit'] = submit.get('value', '')
    files = {'UpFile': (os.path.basename(filename), io.BytesIO(data), 'application/pdf')}
    if attachment is not None:
        files['UpFile2'] = (attachment_name, io.BytesIO(attachment_data), 'application/octet-stream')
    elif attachment_input:
        files['UpFile2'] = ('', b'')
    try:
        result = _request(state['session'], 'POST', page.url, data=fields, files=files, timeout=UPLOAD_TIMEOUT)
    except LabError as exc:
        if web:
            if isinstance(exc, LabHttpError) and exc.upload_too_large:
                raise LabUploadValidation('request', '实验站拒绝了超大的上传请求，请压缩报告或减小附件后重试') from exc
            status = exc.status_code if isinstance(exc, LabHttpError) else None
            _logger.warning('实验站上传结果未确认，报告字节数=%d 附件字节数=%d 上游状态=%s 异常类型=%s',
                            len(data), len(attachment_data) if attachment is not None else 0,
                            status, type(exc.__cause__ or exc).__name__)
        error = LabUploadUnverified if web else LabError
        raise error(UNVERIFIED_UPLOAD) from exc
    result_soup = BeautifulSoup(result.text, 'html.parser')
    # WebForms 错误页与登录页不能被当作上传成功。
    try:
        _check_session(result)
    except LabSessionExpired as exc:
        _discard_session(key)
        if web:
            raise LabUploadUnverified(UNVERIFIED_UPLOAD) from exc
        raise LabSessionExpired('实验站登录已过期，未确认上传成功，请重新登录查询')
    rejection = _upload_rejection_message(result_soup)
    if rejection:
        raise LabError(f'实验站拒绝上传：{rejection}')
    # 未观察到目标站成功响应时，明确保留“待核实”，避免虚报成功。
    answer = {'confirmed': False, 'message': UNVERIFIED_UPLOAD if web else '文件已发送至实验站，请在实验站核对提交状态'}
    if web:
        answer['status_refreshed'] = False
    if state.get('list_url'):
        try:
            state['page'] = _request(state['session'], 'GET', state['list_url'])
            if task_key and semester:
                options = {'include_attachment': True} if web else {}
                current = submission_statuses(key, semester, task_key, mode, course, **options)
                if web:
                    matched = next((item for item in current.get('items', []) if item.get('task_key') == task_key), None)
                    report = matched.get('reports', {}).get(kind, {}) if matched else {}
                    answer['status_refreshed'] = bool(report.get('status_read'))
                    answer['confirmed'] = _upload_confirmed(before, report, result_soup)
                    if answer['confirmed']:
                        answer['message'] = '文件已发送并已刷新状态，请核对下方文件名与原站状态'
                    else:
                        answer['message'] = '文件已发送，但提交状态未能核实，请刷新任务或到实验站核对，勿重复提交'
            elif semester:
                current = _select_listing(state, semester, mode, course)
            else:
                current = parse_list(state)
            answer['listing'] = current
        except LabError:
            # 文件已经发送，刷新失败不能诱导客户端重传。
            answer['message'] = '文件已发送，但提交状态刷新失败，请刷新任务或到实验站核对，勿重复提交'
    return answer
