import logging
import random
import re
import time
from html.parser import HTMLParser
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from services.credential_service import CredentialCipher
from services.config_service import normalize_urp_url
from services.urp_transport import configure_urp_transport
from urp.session_store import load_user_cookies, save_user_cookies
import urllib3
from urllib3.util import parse_url
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

MAX_CAPTCHA_ATTEMPTS = 8

_LOGIN_DEADLINE = ContextVar('urp_login_deadline', default=None)


_REQUEST_GUARD = ContextVar('urp_request_guard', default=None)


class URPRequestCancelled(RuntimeError):
    """调用方在一次新访问前撤销了许可。"""


@contextmanager
def guard_urp_requests(guard):
    token = _REQUEST_GUARD.set(guard)
    try:
        yield
    finally:
        _REQUEST_GUARD.reset(token)


def check_urp_request():
    guard = _REQUEST_GUARD.get()
    if guard is not None and not guard():
        raise URPRequestCancelled('本次后台查询已取消。')


class _LoginBudgetExhausted(requests.Timeout):
    pass


@contextmanager
def _limit_login_deadline(deadline):
    existing = _LOGIN_DEADLINE.get()
    token = _LOGIN_DEADLINE.set(deadline if existing is None else min(existing, deadline))
    try:
        yield
    finally:
        _LOGIN_DEADLINE.reset(token)


def _with_login_budget(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with _limit_login_deadline(time.monotonic() + 45):
            return function(*args, **kwargs)
    return wrapped


def _request_timeout(maximum):
    deadline = _LOGIN_DEADLINE.get()
    if deadline is None:
        return maximum
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _LoginBudgetExhausted('login time budget exhausted')
    return min(maximum, remaining)


class URPSessionExpiredError(requests.HTTPError):
    """上游明确返回教务登录页，允许调用者重新认证。"""


class LoginPageUnavailableError(RuntimeError):
    """教务登录页不可用；异常消息只包含面向用户的提示。"""


class UpstreamUnavailableMessage(str):
    """标记本条教务线路故障，保持现有登录结果的三元组接口。"""

    def __new__(cls, message, reason='unavailable', *, retry_other_route=False):
        result = super().__new__(cls, message)
        result.reason = reason
        result.retry_other_route = retry_other_route
        return result


class _UpstreamUnavailableError(RuntimeError):
    pass


class CaptchaUnavailableError(RuntimeError):
    """验证码接口没有返回可识别的图片。"""


LOGIN_CREDENTIALS_ERROR = '学号或密码不正确，请核对后重试。'
_LOGIN_FAILURE_MESSAGES = {
    'credentials': LOGIN_CREDENTIALS_ERROR,
    'captcha': '登录验证码校验未通过，请重试。',
    'locked': '教务账号暂时被限制登录，请到学校教务系统确认账号状态。',
    'maintenance': '学校教务系统正在维护，请稍后重试。',
    'unavailable': '学校教务系统暂不可用，请稍后重试。',
    'unknown': '教务登录失败，请稍后重试，或先到学校教务系统确认账号能否登录。',
}
_logger = logging.getLogger(__name__)


def _check_upstream_availability(response):
    if response.status_code in (502, 503, 504):
        raise _UpstreamUnavailableError(_LOGIN_FAILURE_MESSAGES['unavailable'])


def _login_failure_reason(response):
    """只根据明确的错误区域或直接执行的 alert 识别原因，不回传上游原文。"""
    if response.status_code >= 400:
        return 'unavailable'

    soup = BeautifulSoup(response.text, 'html.parser')
    has_form = bool(soup.find('form'))
    for node in soup.find_all(True):
        if node.name is None:  # 祖先已被移除。
            continue
        style = re.sub(r'\s+', '', node.get('style', '').lower())
        hidden_style = re.search(
            r'(?:^|;)(?:display:none|visibility:(?:hidden|collapse))(?:!important)?(?:;|$)',
            style,
        )
        if (node.name in ('template', 'noscript') or node.has_attr('hidden')
                or node.get('aria-hidden', '').lower() == 'true' or hidden_style):
            node.decompose()
    messages = [node.get_text(' ', strip=True) for node in soup.select(
        '.errorTop, .error, .error-message, #error, #errorMsg, #errorMessage, '
        '[role="alert"], font[color="red"]'
    )]
    for script in soup.find_all('script'):
        script_type = script.get('type', '').strip().lower()
        if script.has_attr('src') or script_type not in (
            '', 'text/javascript', 'application/javascript',
            'text/ecmascript', 'application/ecmascript', 'module',
        ):
            continue
        # 登录页常含未执行的表单校验函数，不能据此认定密码或验证码错误。
        match = re.match(
            r'''\s*(?:<!--\s*)?(?:window\.)?alert\s*\(\s*(['"])(.*?)\1\s*\)''',
            script.get_text(), re.S,
        )
        if match:
            messages.append(match.group(2))
    for node in soup(['script', 'style', 'noscript']):
        node.decompose()
    # 独立错误页可能没有专用样式，正常登录表单的说明文字不作为错误依据。
    if not has_form:
        messages.append(soup.get_text(' ', strip=True))

    for message in messages:
        if re.search(r'(?:系统|网站).{0,8}(?:正在维护|维护中)|非开放时间', message):
            return 'maintenance'
        if re.search(r'(?:账号|帐号|账户|用户).{0,8}(?:锁定|冻结|停用|禁用|限制登录)', message):
            return 'locked'
        if re.search(r'(?:验证码|校验码).{0,10}(?:错误|不正确|不匹配|失效|过期)', message):
            return 'captcha'
        if re.search(
            r'(?:密码|用户名|学号|账号|帐号).{0,8}(?:错误|不正确|不存在)|'
            r'用户不存在|无此用户', message,
        ):
            return 'credentials'
    return None


class LoginFormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_login_form = False
        self.form_action = None
        self.inputs = {}
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        tag = tag.lower()
        if tag == 'title':
            self.in_title = True
        if tag == 'form' and attrs.get('name') == 'loginForm':
            self.in_login_form = True
            self.form_action = attrs.get('action')
        if self.in_login_form and tag == 'input':
            name = attrs.get('name')
            if name:
                self.inputs[name] = attrs.get('value', '')

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == 'title':
            self.in_title = False
        if tag == 'form' and self.in_login_form:
            self.in_login_form = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data.strip())

    @property
    def title(self):
        return ''.join(self.title_parts).strip()


def _http_origin(url):
    try:
        parsed = parse_url(url)
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not parsed.host or parsed.auth is not None:
        return None
    default_port = 443 if parsed.scheme == 'https' else 80
    port = '' if parsed.port in (None, default_port) else f':{parsed.port}'
    return f'{parsed.scheme}://{parsed.host}{port}'


def _reject_cross_origin_redirect(response, **_):
    # Requests 在跟随跳转前调用响应钩子，因此 307/308 也无法重放密码。
    if not response.is_redirect:
        return
    check_urp_request()
    try:
        # 与 Requests 解析 Location 的规则一致。
        location = response.headers['Location'].encode('latin-1').decode('utf-8')
        target_origin = _http_origin(urljoin(response.url, location))
    except ValueError:
        target_origin = None
    if target_origin is None or target_origin != _http_origin(response.url):
        if response.raw is not None:
            response.close()
        raise requests.RequestException('教务系统返回了跨站跳转。')


def _request_with_origin_guard(send, origin, url, *args, **kwargs):
    check_urp_request()
    if origin is not None:
        if _http_origin(url) != origin:
            raise requests.RequestException('请求地址与教务线路不一致。')
        kwargs['verify'] = True
        kwargs['hooks'] = {'response': _reject_cross_origin_redirect}
    return send(*args, url, **kwargs)


def _normalize_captcha(value):
    return re.sub(r'[^0-9a-zA-Z]', '', value or '').strip()


def _parse_login_form(html):
    parser = LoginFormParser()
    parser.feed(html)
    if not parser.form_action:
        raise RuntimeError('Could not find loginForm action')
    return parser


def _page_title(html):
    parser = LoginFormParser()
    parser.feed(html)
    return parser.title


def _looks_logged_in(response):
    if response.status_code >= 400:
        return False
    if _looks_like_urp_login_page(response):
        return False
    return _looks_like_urp_home_page(response)


def _response_text(resp):
    content = getattr(resp, 'content', None)
    encoding = (getattr(resp, 'encoding', None) or '').strip().lower()
    if isinstance(content, (bytes, bytearray)) and encoding in ('', 'iso-8859-1', 'latin-1', 'latin1'):
        for candidate in ('utf-8', 'gb18030'):
            try:
                return bytes(content).decode(candidate)
            except UnicodeDecodeError:
                continue
    return getattr(resp, 'text', '') or ''


_LOGIN_REDIRECT_RE = re.compile(
    r'(?:(?:window|top|parent|self)\.)?location(?:\.href)?\s*=\s*["\'][^"\']*(?:loginAction\.do|logout\.do|index\.jsp|login\.jsp|/login)["\']'
    r'|location\.replace\s*\(\s*["\'][^"\']*(?:loginAction\.do|logout\.do|index\.jsp|login\.jsp|/login)["\']'
    r'|<meta[^>]+http-equiv\s*=\s*["\']?refresh["\']?[^>]+url\s*=\s*[^"\'>]*(?:loginAction\.do|logout\.do|index\.jsp|login\.jsp|/login)',
    re.I,
)
_SESSION_EXPIRED_TEXT_RE = re.compile(
    r'请您?重新登[录陆]|请您?登[录陆]后再使用|请先登[录陆]|登[录陆]后再使用'
    r'|(?:登录|会话|session)已?(?:超时|过期|失效)|您尚未登录|未登录或(?:登录|会话)已?(?:超时|过期|失效)',
    re.I,
)


def _looks_like_urp_login_page(resp):
    text = _response_text(resp)
    if (
        re.search(r'(?:name|id)\s*=\s*["\']loginForm["\']', text, re.I)
        and re.search(r'loginAction\.do', text, re.I)
    ):
        return True
    if _looks_like_urp_home_page(resp):
        return False
    if (
        re.search(r'<input[^>]+type\s*=\s*["\']?password["\']?', text, re.I)
        and re.search(r'loginForm|loginAction\.do|name\s*=\s*["\'](?:zjh|v_yzm)["\']', text, re.I)
    ):
        return True
    if 'displayTag' not in text:
        if _LOGIN_REDIRECT_RE.search(text):
            return True
        if _SESSION_EXPIRED_TEXT_RE.search(text):
            return True
    return False


def _looks_like_urp_home_page(resp):
    text = _response_text(resp)
    has_frameset = 'menu/top.jsp' in text and 'menu/mainFrame.jsp' in text
    has_panel_signal = any(signal in text for signal in [
        '\u4e2a\u4eba\u7ba1\u7406',
        '\u5b66\u751f\u4e2a\u4eba\u8bfe\u8868',
        '\u7f51\u4e0a\u9009\u8bfe',
        '\u4fe1\u606f\u67e5\u8be2',
        '\u6559\u5b66\u8bc4\u4ef7',
    ])
    return has_frameset or has_panel_signal


def _looks_like_image(resp):
    content_type = (resp.headers.get('Content-Type') or '').lower()
    content = resp.content or b''
    if content_type.startswith('image/'):
        return True
    return content.startswith((b'\xff\xd8\xff', b'\x89PNG', b'GIF87a', b'GIF89a', b'BM'))



def _ocr_dependency_diagnostics():
    checks = [
        ('numpy', 'numpy'),
        ('cv2', 'opencv-python-headless'),
        ('onnxruntime', 'onnxruntime'),
        ('PIL', 'Pillow'),
        ('ddddocr', 'ddddocr'),
    ]
    results = []
    for import_name, package_name in checks:
        try:
            module = __import__(import_name)
            version = getattr(module, '__version__', 'unknown')
            results.append(f'{package_name}=OK({version})')
        except Exception as exc:
            results.append(f'{package_name}=FAIL({type(exc).__name__}: {exc})')
    return '; '.join(results)


class URP_login:
    def __init__(self, url, account, password, cookie_path=None, persist_cookies=True, stored_password=False):
        self.url = normalize_urp_url(url).rstrip('/')
        self.account = account
        self._password = password
        self._stored_password = stored_password
        self.cookie_path = cookie_path
        self.login_check_uncertain = False
        self.probe_uncertain = False
        self.waiting_for_upstream = False
        self.upstream_timed_out = False
        self.persist_cookies = persist_cookies
        self.x = requests.session()
        configure_urp_transport(self.x, self.url)
        self.x.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        })

    @property
    def password(self):
        # Cookie 检查不解密；只有需要发送登录凭据时才获取明文。
        return CredentialCipher().decrypt(self._password) if self._stored_password else self._password

    def _url(self, path=''):
        return f"{self.url}/{path.lstrip('/')}" if path else f'{self.url}/'

    def _save_cookies(self):
        if not self.persist_cookies:
            return
        return save_user_cookies(self.account, self.url, self.x.cookies.get_dict(), cookie_path=self.cookie_path)

    def _request(self, send, url, **kwargs):
        self.waiting_for_upstream = True
        self.upstream_timed_out = False
        try:
            return _request_with_origin_guard(send, _http_origin(self.url), url, **kwargs)
        except requests.Timeout as error:
            # 在结束等待标记前记录网络超时，避免总时限恰好在登录线程收尾时到期。
            self.upstream_timed_out = not isinstance(error, _LoginBudgetExhausted)
            raise
        except requests.ConnectionError as error:
            # 响应头已到达后，requests 会把读取正文超时包装成 ConnectionError。
            if error.args and isinstance(error.args[0], urllib3.exceptions.ReadTimeoutError):
                self.upstream_timed_out = True
                raise requests.ReadTimeout('教务响应正文读取超时') from error
            raise
        finally:
            self.waiting_for_upstream = False

    def _get_login_page(self):
        for _ in range(2):
            resp = self._request(self.x.get, self._url(), timeout=_request_timeout(20))
            _check_upstream_availability(resp)
            resp.encoding = 'gbk'
            reason = _login_failure_reason(resp)
            if reason == 'maintenance':
                raise _UpstreamUnavailableError(_LOGIN_FAILURE_MESSAGES[reason])
            if reason == 'unavailable':
                raise LoginPageUnavailableError(_LOGIN_FAILURE_MESSAGES[reason])
            try:
                return resp.url, _parse_login_form(resp.text)
            except RuntimeError:
                continue
        raise LoginPageUnavailableError('暂时无法打开学校教务登录页，请稍后重试。')

    def _read_captcha(self, ocr):
        resp = self._request(
            self.x.get, self._url('validateCodeAction.do'),
            params={'random': str(random.random())},
            headers={'Referer': self._url()},
            timeout=_request_timeout(20),
        )
        _check_upstream_availability(resp)
        if not _looks_like_image(resp):
            raise CaptchaUnavailableError('暂时无法获取登录验证码，请稍后重试。')
        return _normalize_captcha(ocr.classification(resp.content))

    def _submit_login(self, form_url, parser, captcha_text):
        login_url = urljoin(form_url, parser.form_action)
        data = dict(parser.inputs)
        data.update({
            'zjh': self.account,
            'mm': self.password,
            'v_yzm': captcha_text,
        })
        resp = self._request(
            self.x.post, login_url,
            data=data,
            headers={
                'Origin': _http_origin(self.url),
                'Referer': form_url,
                'Content-Type': 'application/x-www-form-urlencoded',
            },
            allow_redirects=True,
            timeout=_request_timeout(30),
        )
        resp.encoding = 'gbk'
        return resp

    @_with_login_budget
    def login(self):
        stage = 'ocr'
        submitted = False
        try:
            import ddddocr
            stage = 'login_page'
            form_url, parser = self._get_login_page()
            stage = 'ocr'
            ocr = ddddocr.DdddOcr(show_ad=False)
            last_response = None
            for attempt in range(MAX_CAPTCHA_ATTEMPTS):
                stage = 'captcha'
                captcha_text = self._read_captcha(ocr)
                if not captcha_text:
                    continue
                stage = 'submit'
                submitted = True
                last_response = self._submit_login(form_url, parser, captcha_text)
                _check_upstream_availability(last_response)
                if _looks_logged_in(last_response):
                    stage = 'save_cookies'
                    self._save_cookies()
                    return True, '登录成功', self.x.cookies.get_dict()
                reason = _login_failure_reason(last_response)
                if reason == 'maintenance':
                    raise _UpstreamUnavailableError(_LOGIN_FAILURE_MESSAGES[reason])
                if reason and reason != 'captcha':
                    _logger.warning('教务登录失败: reason=%s HTTP=%s', reason, last_response.status_code)
                    return False, _LOGIN_FAILURE_MESSAGES[reason], None
                if attempt + 1 < MAX_CAPTCHA_ATTEMPTS:
                    stage = 'login_page'
                    form_url, parser = self._get_login_page()
                    time.sleep(0.5)
            if last_response is not None:
                reason = _login_failure_reason(last_response) or 'unknown'
                _logger.warning('教务登录失败: reason=%s HTTP=%s', reason, last_response.status_code)
                return False, _LOGIN_FAILURE_MESSAGES[reason], None
            return False, '登录验证码自动识别未成功，请重试。', None
        except URPRequestCancelled:
            raise
        except _LoginBudgetExhausted:
            message = '学校教务系统响应超时，请稍后重试。'
        except requests.Timeout:
            message = UpstreamUnavailableMessage('学校教务系统响应超时，请稍后重试。', reason='timeout')
        except requests.ConnectionError:
            message = UpstreamUnavailableMessage('暂时无法连接学校教务系统，请稍后重试。')
        except requests.RequestException:
            message = '暂时无法连接学校教务系统，请稍后重试。'
        except _UpstreamUnavailableError as exc:
            message = UpstreamUnavailableMessage(str(exc))
        except (LoginPageUnavailableError, CaptchaUnavailableError) as exc:
            message = str(exc)
        except Exception:
            message = ('登录验证码识别服务暂不可用，请稍后重试或联系管理员。'
                       if stage == 'ocr' else '登录服务暂时出现异常，请稍后重试或联系管理员。')
        # 不记录上游响应正文、完整 URL 或原始异常，避免带出凭据和登录票据。
        _logger.warning('教务登录异常: stage=%s', stage)
        if isinstance(message, UpstreamUnavailableMessage):
            message.retry_other_route = not submitted
        return False, message, None

    @_with_login_budget
    def is_logined(self):
        # 保持 bool 接口；调用者可区分暂不可确认与已明确失效。
        self.login_check_uncertain = False
        self.probe_uncertain = False
        cookies, source = load_user_cookies(self.account, self.url, cookie_path=self.cookie_path)
        if not cookies:
            return False
        self.x.cookies.update(cookies)

        try:
            response = self._request(self.x.get, self._url('menu/top.jsp'), timeout=_request_timeout(5))
            result = self._classify_login_probe(response)
            if result is None:
                # top.jsp 在会话过期时可能抛出 JSP 错误或只返回提示页。
                # 通过首页确认登录表单，不能把这种状态永久归为网络不可用。
                response = self._request(self.x.get, self._url(), timeout=_request_timeout(5))
                result = self._classify_login_probe(response, allow_home_frameset=True)
        except URPRequestCancelled:
            raise
        except Exception:
            self.login_check_uncertain = True
            self.probe_uncertain = True
            return False

        if result is None:
            self.login_check_uncertain = True
            self.probe_uncertain = True
            return False
        if not result:
            return False
        if source == 'legacy':
            self._save_cookies()
        return True

    def _classify_login_probe(self, response, allow_home_frameset=False):
        """True 已登录，False 明确失效，None 需要进一步确认。"""
        status_code = getattr(response, 'status_code', 200)
        if status_code == 401:
            return False
        if isinstance(status_code, int) and status_code >= 400:
            return None
        if _looks_like_urp_login_page(response):
            return False
        if self.account in _response_text(response):
            return True
        if _looks_like_urp_home_page(response):
            return None if allow_home_frameset else False
        return None
