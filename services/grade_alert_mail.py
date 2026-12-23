"""出成绩邮件提醒的 SMTP 安全配置、邮件构造、脱敏、HTTPS 域名校验与不透明退订令牌模块。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.utils import formataddr
import hashlib
import os
import re
import secrets
import smtplib
import ssl
from urllib.parse import urlencode, urlparse


_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_DOMAIN_LABEL_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$')
_TRUE_VALUES = frozenset({'1', 'true', 'yes', 'on'})


class MailConfigError(RuntimeError):
    """SMTP 或提醒功能配置缺失或不安全。"""


class MailDeliveryError(RuntimeError):
    """邮件投递失败基类。"""

    def __init__(
        self,
        message,
        *,
        smtp_code=None,
        permanent=False,
        bounce_type='',
        is_recipient_bounce=False,
    ):
        super().__init__(message)
        self.smtp_code = smtp_code
        self.permanent = permanent
        self.bounce_type = bounce_type
        self.is_recipient_bounce = is_recipient_bounce


class MailTemporaryError(MailDeliveryError):
    """临时性投递失败基类，允许指数退避重试。"""

    def __init__(self, message, *, smtp_code=None, bounce_type='system', is_recipient_bounce=False):
        super().__init__(
            message,
            smtp_code=smtp_code,
            permanent=False,
            bounce_type=bounce_type,
            is_recipient_bounce=is_recipient_bounce,
        )


class MailOutcomeUnknown(MailDeliveryError):
    """邮件数据提交后未取得明确答复，必须对账。"""


class MailSystemError(MailTemporaryError):
    """SMTP 服务器/网络/认证等系统级故障，不算收件人退信。"""

    def __init__(self, message, *, smtp_code=None):
        super().__init__(message, smtp_code=smtp_code, bounce_type='system', is_recipient_bounce=False)


class MailSoftBounceError(MailTemporaryError):
    """收件人级别临时拒收（450/451/452 等），重试耗尽后计为软退信。"""

    def __init__(self, message, *, smtp_code=None):
        super().__init__(message, smtp_code=smtp_code, bounce_type='soft', is_recipient_bounce=True)


class MailPermanentError(MailDeliveryError):
    """收件人级别永久拒收/硬退信（550-554 等），立即停止重试并暂停订阅。"""

    def __init__(self, message, *, smtp_code=None):
        super().__init__(
            message,
            smtp_code=smtp_code,
            permanent=True,
            bounce_type='hard',
            is_recipient_bounce=True,
        )


@dataclass(frozen=True)
class SmtpMailConfig:
    enabled: bool
    host: str
    port: int
    security: str  # 'ssl' | 'starttls' | 'none'
    username: str
    password: str
    from_email: str
    from_name: str
    timeout: float
    allow_insecure: bool


def _env_flag(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE_VALUES


def normalize_email(raw_email):
    """校验并规范化邮箱地址，拒绝头注入字符与非法域名。"""
    if not isinstance(raw_email, str):
        raise ValueError('请输入有效的邮箱地址')
    if any(ch in raw_email for ch in ('\r', '\n', '\0')):
        raise ValueError('邮箱地址包含非法字符')
    cleaned = raw_email.strip().lower()
    if not cleaned or len(cleaned) > 254:
        raise ValueError('请输入有效的邮箱地址')
    if not cleaned.isascii() or not _EMAIL_RE.fullmatch(cleaned):
        raise ValueError('邮箱格式不正确，请核对后重试')
    local, domain = cleaned.split('@', 1)
    if local.startswith('.') or local.endswith('.') or '..' in local or len(domain) > 253:
        raise ValueError('邮箱格式不正确，请核对后重试')
    return cleaned


def email_hash(normalized_email):
    return hashlib.sha256(str(normalized_email or '').strip().lower().encode('utf-8')).hexdigest()


def mask_email(email):
    """返回脱敏后的邮箱，用于前端展示与日志，不暴露完整地址。"""
    value = str(email or '').strip()
    if not value or '@' not in value:
        return ''
    local, domain = value.split('@', 1)
    if len(local) <= 1:
        masked_local = '*'
    elif len(local) == 2:
        masked_local = local[0] + '*'
    else:
        masked_local = local[:2] + '***'
    return f'{masked_local}@{domain}'


def _sanitize_header_text(value):
    return re.sub(r'[\r\n\0]+', ' ', str(value or '')).strip()


def validate_public_https_url(raw_url):
    """要求退订与站点外链为有效公网 HTTPS 域名，禁止明文 HTTP、IP 或本地回环地址。"""
    value = str(raw_url or '').strip().rstrip('/')
    if not value or any(ch in value for ch in ('\r', '\n', '\0', ' ', '\t')):
        raise MailConfigError('必须配置有效的公网 HTTPS 站点域名（server_url / GRADE_ALERT_PUBLIC_URL）')
    try:
        parsed = urlparse(value)
        _ = parsed.port
    except ValueError as exc:
        raise MailConfigError('站点域名格式无效') from exc
    if parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None:
        raise MailConfigError('退订与外链必须使用 HTTPS 协议且不含凭据')
    if parsed.port == 0 or parsed.query or parsed.fragment or parsed.path or parsed.params or '\\' in value:
        raise MailConfigError('站点根地址不能包含查询参数或片段')
    hostname = (parsed.hostname or '').strip().lower().rstrip('.')
    if not hostname:
        raise MailConfigError('缺少有效的 HTTPS 域名')
    labels = hostname.split('.')
    if (len(hostname) > 253 or len(labels) < 2 or labels[-1].isdigit() or
            hostname.endswith(('.local', '.localhost', '.localdomain')) or
            not all(_DOMAIN_LABEL_RE.fullmatch(label) for label in labels)):
        raise MailConfigError('站点域名必须为有效多级公网域名')
    return value


def get_smtp_config():
    """仅从环境变量读取 SMTP 配置，绝不将密码写入 config.json。"""
    enabled = _env_flag('GRADE_ALERT_ENABLED', default=False)
    host = os.environ.get('GRADE_ALERT_SMTP_HOST', '').strip()
    security = (os.environ.get('GRADE_ALERT_SMTP_SECURITY', 'ssl') or 'ssl').strip().lower()
    allow_insecure = _env_flag('GRADE_ALERT_SMTP_ALLOW_INSECURE', default=False)
    default_port = 465 if security == 'ssl' else (587 if security == 'starttls' else 25)
    raw_port = os.environ.get('GRADE_ALERT_SMTP_PORT', '').strip()
    try:
        port = int(raw_port) if raw_port else default_port
    except ValueError:
        port = 0
    username = os.environ.get('GRADE_ALERT_SMTP_USER', '').strip()
    password = os.environ.get('GRADE_ALERT_SMTP_PASSWORD', '')
    from_email = os.environ.get('GRADE_ALERT_FROM_EMAIL', '').strip() or username
    from_name = _sanitize_header_text(os.environ.get('GRADE_ALERT_FROM_NAME', 'URP 教务助手')) or 'URP 教务助手'
    raw_timeout = os.environ.get('GRADE_ALERT_SMTP_TIMEOUT', '15').strip()
    try:
        timeout = max(2.0, min(60.0, float(raw_timeout)))
    except ValueError:
        timeout = 15.0
    return SmtpMailConfig(
        enabled=enabled,
        host=host,
        port=port,
        security=security,
        username=username,
        password=password,
        from_email=from_email,
        from_name=from_name,
        timeout=timeout,
        allow_insecure=allow_insecure,
    )


def validate_smtp_config(config=None):
    cfg = config or get_smtp_config()
    if not cfg.enabled:
        raise MailConfigError('出成绩邮件提醒功能尚未启用')
    if not cfg.host or not (1 <= cfg.port <= 65535):
        raise MailConfigError('邮件服务 SMTP 主机或端口未正确配置')
    if cfg.security not in ('ssl', 'starttls', 'none'):
        raise MailConfigError('邮件服务加密模式无效，仅支持 ssl 或 starttls')
    if cfg.security == 'none' and not cfg.allow_insecure:
        raise MailConfigError('禁止未加密的明文 SMTP 连接，请启用 ssl 或 starttls')
    try:
        normalize_email(cfg.from_email)
    except ValueError as exc:
        raise MailConfigError('发件人邮箱未正确配置') from exc
    if cfg.username and not cfg.password:
        raise MailConfigError('邮件服务 SMTP 密码未配置')
    return cfg


def is_grade_alert_service_available(config=None):
    try:
        from services.config_service import get_config
        validate_smtp_config(config)
        validate_public_https_url(os.environ.get('GRADE_ALERT_PUBLIC_URL', '').strip() or get_config().get('server_url'))
        return True
    except MailConfigError:
        return False


def generate_opaque_unsubscribe_token():
    """生成 256-bit 不透明随机退订标识，不含学号、邮箱或任何可解码载荷。"""
    return secrets.token_urlsafe(32)


def unsubscribe_token_hash(token):
    if not isinstance(token, str) or not token.strip() or len(token) > 256:
        return ''
    return hashlib.sha256(token.strip().encode('utf-8')).hexdigest()


def build_unsubscribe_url(server_url, token):
    base = validate_public_https_url(server_url)
    query = urlencode({'token': str(token or '').strip()})
    return f'{base}/api/grade-alerts/unsubscribe?{query}'


def build_verification_email(to_email, code, *, ttl_minutes=10, config=None):
    cfg = validate_smtp_config(config)
    recipient = normalize_email(to_email)
    msg = EmailMessage()
    msg['Subject'] = '【URP 教务助手】出成绩提醒邮箱验证码'
    msg['From'] = formataddr((cfg.from_name, cfg.from_email))
    msg['To'] = recipient
    body = (
        '您好：\n\n'
        f'您正在开启或换绑 URP 教务助手「出成绩邮件提醒」，本次邮箱验证码为：{code}\n'
        f'验证码 {int(ttl_minutes)} 分钟内有效，仅限单次使用，请勿转发给他人。\n\n'
        '如非本人操作，请忽略此邮件。\n'
    )
    msg.set_content(body, subtype='plain', charset='utf-8')
    return msg


def build_grade_alert_email(
    to_email,
    *,
    new_items,
    include_scores=False,
    unsubscribe_url='',
    site_url='',
    delivery_uid='',
    config=None,
):
    """构造合并后的出成绩提醒邮件；默认脱敏隐藏具体分数，仅自选开启时附带分数。"""
    cfg = validate_smtp_config(config)
    recipient = normalize_email(to_email)
    items = list(new_items or ())
    count = len(items)
    msg = EmailMessage(policy=policy.SMTP.clone(max_line_length=512))
    msg['Subject'] = f'【URP 教务助手】您有 {count} 门课程发布新成绩'
    msg['From'] = formataddr((cfg.from_name, cfg.from_email))
    msg['To'] = recipient
    if delivery_uid:
        safe_uid = re.sub(r'[^A-Za-z0-9._-]', '', str(delivery_uid))[:64]
        from_domain = cfg.from_email.split('@', 1)[1] if '@' in cfg.from_email else 'urp-helper.local'
        if safe_uid:
            msg['Message-ID'] = f'<grade-alert-{safe_uid}@{from_domain}>'
            msg['X-Grade-Alert-Delivery-ID'] = safe_uid
    if unsubscribe_url:
        safe_unsub = _sanitize_header_text(unsubscribe_url)
        msg['List-Unsubscribe'] = f'<{safe_unsub}>'
        msg['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'

    lines = [
        '您好：',
        '',
        f'检测到您的教务成绩有 {count} 项更新：',
        '',
    ]
    for idx, item in enumerate(items, start=1):
        course_name = _sanitize_header_text(item.get('course_name') or '课程')
        semester = _sanitize_header_text(item.get('semester') or '')
        prefix = f'{idx}. {course_name}'
        if semester:
            prefix += f'（{semester}）'
        if include_scores:
            score = _sanitize_header_text(item.get('score') or '已发布')
            credit = _sanitize_header_text(item.get('credit') or '')
            detail = f'成绩：{score}' + (f'，学分：{credit}' if credit else '')
            lines.append(f'{prefix} — {detail}')
        else:
            lines.append(f'{prefix} — 新成绩已发布（已开启隐私脱敏，请登录教务助手查看详情）')

    lines.append('')
    if site_url:
        lines.append(f'查看成绩：{_sanitize_header_text(site_url)}')
    if unsubscribe_url:
        lines.append(f'如不再需要提醒，可点击退订：{_sanitize_header_text(unsubscribe_url)}')
    lines.append('')
    lines.append('本邮件由系统自动发送，请勿直接回复。')
    msg.set_content('\n'.join(lines), subtype='plain', charset='utf-8')
    return msg


def _classify_smtp_error(exc):
    """严格区分收件人硬/软退信与 SMTP 服务器/认证/网络系统故障。"""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        code, detail = next(iter(exc.recipients.values()), (None, b''))
        if code in (450, 451, 452) and b'4.7.' not in detail:
            return MailSoftBounceError(f'收件邮箱暂时不可投递（SMTP {code}）', smtp_code=code)
        if code in (550, 551, 552, 553) and b'5.7.' not in detail:
            return MailPermanentError(f'收件邮箱被拒收（SMTP {code}）', smtp_code=code)
        return MailSystemError(f'邮件服务或策略异常（SMTP {code}）', smtp_code=code)
    if isinstance(exc, smtplib.SMTPResponseException):
        return MailSystemError(f'邮件服务异常（SMTP {exc.smtp_code}）', smtp_code=exc.smtp_code)
    if isinstance(exc, (smtplib.SMTPException, OSError, TimeoutError)):
        return MailSystemError(f'邮件网络连接失败（{type(exc).__name__}）')
    return MailSystemError(f'邮件发送系统异常（{type(exc).__name__}）')


_HANDOFF = ContextVar('grade_alert_handoff', default=None)


@contextmanager
def before_smtp_handoff(callback):
    """只约束当前发送流程，不改变验证码发送及可注入 transport 的调用约定。"""
    token = _HANDOFF.set(callback)
    try:
        yield
    finally:
        _HANDOFF.reset(token)


def send_email(message, *, config=None, transport=None):
    """连接和认证完成后才提交交接意图。明确拒收优先于 OSError 判断。"""
    cfg = validate_smtp_config(config)
    client = None
    try:
        if transport is None:
            try:
                tls_context = ssl.create_default_context()
                if cfg.security == 'ssl':
                    client = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=tls_context)
                else:
                    client = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)
                    if cfg.security == 'starttls':
                        client.ehlo()
                        client.starttls(context=tls_context)
                        client.ehlo()
                if cfg.username:
                    client.login(cfg.username, cfg.password)
            except Exception as exc:
                raise _classify_smtp_error(exc) from exc

        handoff = _HANDOFF.get()
        if handoff is not None and not handoff():
            return False
        try:
            if transport is not None:
                return transport(message, cfg)
            client.send_message(message)
        except MailDeliveryError:
            raise
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPResponseException) as exc:
            raise _classify_smtp_error(exc) from exc
        except smtplib.SMTPServerDisconnected as exc:
            raise MailOutcomeUnknown('SMTP 交接时断线，等待对账') from exc
        except smtplib.SMTPException as exc:
            raise _classify_smtp_error(exc) from exc
        except OSError as exc:
            raise MailOutcomeUnknown('SMTP 交接结果未知，等待对账') from exc
        except Exception as exc:
            raise _classify_smtp_error(exc) from exc
    finally:
        if client is not None:
            try:
                client.quit()
            except OSError:
                client.close()
    return True
