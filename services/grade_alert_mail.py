"""出成绩邮件提醒的 SMTP 安全配置、邮件构造、脱敏与签名退订模块。"""
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
import hashlib
import os
import re
import smtplib
import ssl
from urllib.parse import urlencode

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer


_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_UNSUBSCRIBE_SALT = 'grade-alert-unsubscribe-v1'
_DEFAULT_UNSUBSCRIBE_MAX_AGE = 90 * 86400
_TRUE_VALUES = frozenset({'1', 'true', 'yes', 'on'})


class MailConfigError(RuntimeError):
    """SMTP 或提醒功能配置缺失或不安全。"""


class MailDeliveryError(RuntimeError):
    """邮件投递失败基类。"""

    def __init__(self, message, *, smtp_code=None, permanent=False, bounce_type=''):
        super().__init__(message)
        self.smtp_code = smtp_code
        self.permanent = permanent
        self.bounce_type = bounce_type


class MailTemporaryError(MailDeliveryError):
    """临时性投递失败（网络超时、4xx 等），允许退避重试。"""

    def __init__(self, message, *, smtp_code=None):
        super().__init__(message, smtp_code=smtp_code, permanent=False, bounce_type='soft')


class MailPermanentError(MailDeliveryError):
    """永久性投递失败或硬退信（5xx、收件箱拒绝等），停止重试。"""

    def __init__(self, message, *, smtp_code=None):
        super().__init__(message, smtp_code=smtp_code, permanent=True, bounce_type='hard')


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
        validate_smtp_config(config)
        return True
    except MailConfigError:
        return False


def _unsubscribe_secret(secret=None):
    value = (
        secret
        or os.environ.get('GRADE_ALERT_UNSUBSCRIBE_SECRET', '').strip()
        or os.environ.get('SECRET_KEY', '').strip()
    )
    if not value:
        try:
            from flask import current_app
            value = str(current_app.secret_key or '').strip()
        except Exception:
            value = ''
    if not value:
        raise MailConfigError('缺少退订链接签名密钥（GRADE_ALERT_UNSUBSCRIBE_SECRET 或 SECRET_KEY）')
    return value


def generate_unsubscribe_token(username, target_email_hash, *, secret=None):
    serializer = URLSafeTimedSerializer(_unsubscribe_secret(secret), salt=_UNSUBSCRIBE_SALT)
    return serializer.dumps({'u': str(username), 'e': str(target_email_hash)})


def verify_unsubscribe_token(token, *, max_age=_DEFAULT_UNSUBSCRIBE_MAX_AGE, secret=None):
    if not isinstance(token, str) or not token.strip() or len(token) > 1024:
        return None
    try:
        serializer = URLSafeTimedSerializer(_unsubscribe_secret(secret), salt=_UNSUBSCRIBE_SALT)
        payload = serializer.loads(token.strip(), max_age=max_age)
    except (BadSignature, SignatureExpired, MailConfigError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    username = str(payload.get('u') or '').strip()
    target_hash = str(payload.get('e') or '').strip()
    if not username or not target_hash:
        return None
    return {'username': username, 'email_hash': target_hash}


def build_unsubscribe_url(server_url, token):
    base = str(server_url or '').strip().rstrip('/')
    query = urlencode({'token': token})
    return f'{base}/api/grade-alerts/unsubscribe?{query}' if base else f'/api/grade-alerts/unsubscribe?{query}'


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
    config=None,
):
    """构造合并后的出成绩提醒邮件；默认脱敏隐藏具体分数，仅自选开启时附带分数。"""
    cfg = validate_smtp_config(config)
    recipient = normalize_email(to_email)
    items = list(new_items or ())
    count = len(items)
    msg = EmailMessage()
    msg['Subject'] = f'【URP 教务助手】您有 {count} 门课程发布新成绩'
    msg['From'] = formataddr((cfg.from_name, cfg.from_email))
    msg['To'] = recipient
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
    """区分 4xx/网络临时错误与 5xx 永久/硬退信错误。"""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [code for code, _ in exc.recipients.values() if isinstance(code, int)]
        if codes and all(400 <= code < 500 for code in codes):
            return MailTemporaryError(f'收件服务器暂时拒收（SMTP {codes[0]}）', smtp_code=codes[0])
        code = codes[0] if codes else 550
        return MailPermanentError(f'收件邮箱被拒收或不存在（SMTP {code}）', smtp_code=code)
    if isinstance(exc, smtplib.SMTPResponseException):
        code = getattr(exc, 'smtp_code', None)
        if isinstance(code, int) and 500 <= code < 600:
            # 535 认证失败是服务配置问题，不能算用户邮箱硬退信
            if code in (530, 534, 535):
                return MailTemporaryError(f'发信服务器认证异常（SMTP {code}）', smtp_code=code)
            return MailPermanentError(f'邮件被永久拒收（SMTP {code}）', smtp_code=code)
        return MailTemporaryError(f'邮件服务器暂时不可用（SMTP {code or "unknown"}）', smtp_code=code)
    if isinstance(exc, (smtplib.SMTPException, OSError, TimeoutError)):
        return MailTemporaryError(f'邮件网络连接失败（{type(exc).__name__}）')
    return MailTemporaryError(f'邮件发送失败（{type(exc).__name__}）')


def send_email(message, *, config=None, transport=None):
    """通过安全 SMTP（或注入的测试替身）发送一封邮件。"""
    cfg = validate_smtp_config(config)
    if transport is not None:
        try:
            return transport(message, cfg)
        except MailDeliveryError:
            raise
        except Exception as exc:
            raise _classify_smtp_error(exc) from exc

    tls_context = ssl.create_default_context()
    try:
        if cfg.security == 'ssl':
            with smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=tls_context) as client:
                if cfg.username:
                    client.login(cfg.username, cfg.password)
                client.send_message(message)
        elif cfg.security == 'starttls':
            with smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout) as client:
                client.ehlo()
                client.starttls(context=tls_context)
                client.ehlo()
                if cfg.username:
                    client.login(cfg.username, cfg.password)
                client.send_message(message)
        else:
            with smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout) as client:
                if cfg.username:
                    client.login(cfg.username, cfg.password)
                client.send_message(message)
    except MailDeliveryError:
        raise
    except Exception as exc:
        raise _classify_smtp_error(exc) from exc
    return True
