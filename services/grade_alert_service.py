"""出成绩邮件提醒核心业务服务。

负责订阅状态机、会员独立校验、邮箱验证码限流与防重放、首开可信基线（含合法空）、
安全换绑、教学班索引同步、本人新增合并去重、发信前复核、退信与一键退订、
以及主动查分结果复用。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time

from database import get_db, migrate_account_password
from services.activity_service import BEIJING_TIME
from services.config_service import (
    get_config, get_current_urp_url, normalize_urp_url, urp_login_candidates, use_config_snapshot,
)
from services.credential_service import CredentialCipher, CredentialError
from services.grade_alert_mail import (
    MailConfigError,
    MailDeliveryError,
    MailPermanentError,
    MailTemporaryError,
    build_grade_alert_email,
    build_unsubscribe_url,
    build_verification_email,
    email_hash,
    generate_unsubscribe_token,
    get_smtp_config,
    is_grade_alert_service_available,
    mask_email,
    normalize_email,
    send_email,
    verify_unsubscribe_token,
)
from services.member_service import membership_status
from services.urp_service import (
    _hold_session_lock,
    _lease_transport_context,
    _login_key,
    _record_session_verified,
    _session_urp_url,
    isolate_background_urp_traffic,
    read_raw_schedule,
)
from urp.login import (
    URP_login,
    URPSessionExpiredError,
    UpstreamUnavailableMessage,
    _LOGIN_FAILURE_MESSAGES,
    _limit_login_deadline,
)
from urp.query import (
    GradeAccessDeniedError,
    GradeEvaluationRequiredError,
    GradePageError,
    URP_query,
)
from urp.session_store import delete_user_cookies, user_cookie_exists

_logger = logging.getLogger(__name__)

CONSENT_VERSION = 'v1'
CODE_TTL_SECONDS = 600
CODE_COOLDOWN_SECONDS = 60
CODE_USER_HOURLY_LIMIT = 5
CODE_USER_DAILY_LIMIT = 10
CODE_EMAIL_HOURLY_LIMIT = 5
CODE_EMAIL_DAILY_LIMIT = 10
CODE_MAX_ATTEMPTS = 5

DELIVERY_MAX_ATTEMPTS = 3
DELIVERY_RETRY_BACKOFFS = (300, 900, 2700)
SOFT_BOUNCE_PAUSE_THRESHOLD = 3

FANOUT_FOLLOWUP_DELAYS = (900, 2700)  # +15m, +45m 分批录分尾随复查
FANOUT_MAX_ATTEMPTS = 3

VALID_API_STATES = frozenset({
    'off', 'active', 'paused', 'expired', 'relogin', 'unbound', 'nonmember', 'unavailable',
})

_DEFAULT_STATE_MESSAGES = {
    'off': '出成绩邮件提醒未开启。',
    'active': '出成绩邮件提醒已开启。',
    'paused': '出成绩邮件提醒已暂停，请检查状态后重新开启。',
    'expired': '会员已过期，出成绩邮件提醒已暂停，续费后可重新开启。',
    'relogin': '教务账号密码已变更或被限制登录，提醒已自动暂停，请重新登录后再次开启。',
    'unbound': '请先持久绑定教务账号后再开启出成绩邮件提醒（临时登录不支持）。',
    'nonmember': '出成绩邮件提醒仅限有效会员使用，请先开通或续费会员。',
    'unavailable': '出成绩邮件提醒服务暂未启用或发信配置未就绪。',
}


class GradeAlertError(RuntimeError):
    """面向接口层的可预期业务错误。"""

    def __init__(self, message, *, status=400, code='GRADE_ALERT_ERROR', retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class GradeAlertFetchError(RuntimeError):
    """后台/首开教务抓取失败分类。"""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind  # 'credentials' | 'locked' | 'evaluation_required' | 'access_denied' | 'transient'


@dataclass(frozen=True)
class NormalizedGradeItem:
    semester: str
    course_key: str
    course_no: str
    course_seq: str
    course_name: str
    credit: str
    score: str
    score_hash: str
    source: str

    def to_payload(self):
        return {
            'semester': self.semester,
            'course_key': self.course_key,
            'course_no': self.course_no,
            'course_seq': self.course_seq,
            'course_name': self.course_name,
            'credit': self.credit,
            'score': self.score,
            'score_hash': self.score_hash,
            'source': self.source,
        }


@dataclass(frozen=True)
class GradeSnapshot:
    semester_key: str
    semester_label: str
    items: tuple
    source: str


def _now_dt(now_ts=None):
    if now_ts is None:
        return datetime.now(BEIJING_TIME)
    return datetime.fromtimestamp(float(now_ts), BEIJING_TIME)


def _now_iso(now_ts=None):
    return _now_dt(now_ts).replace(microsecond=0).isoformat()


def _now_epoch(now_ts=None):
    return int(time.time() if now_ts is None else now_ts)


def _begin_write(conn):
    if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')


def _for_update_clause(conn):
    return '' if isinstance(conn, sqlite3.Connection) else ' FOR UPDATE'


def _min_member_level():
    level = os.environ.get('GRADE_ALERT_MIN_MEMBER_LEVEL', 'basic').strip().lower()
    return 'advanced' if level == 'advanced' else 'basic'


def verified_class_group(username):
    """经核实的学号前缀分组规则（与 routes/admin_routes.py:181,365 一致：前 7 位纯 ASCII 数字）。"""
    text = str(username or '').strip()
    if len(text) >= 7 and text[:7].isascii() and text[:7].isdigit():
        return f'prefix7:{text[:7]}'
    return None


def current_semester_key(config=None):
    """根据 config.json 的 semester_start 推导规范学期键 YYYY-YYYY-1/2。"""
    cfg = config if config is not None else get_config()
    raw = str(cfg.get('semester_start') or '').strip()
    try:
        dt = datetime.strptime(raw, '%Y-%m-%d')
    except ValueError:
        dt = datetime.now(BEIJING_TIME)
    if dt.month >= 7:
        return f'{dt.year}-{dt.year + 1}-1'
    return f'{dt.year - 1}-{dt.year}-2'


def normalize_semester_key(raw_semester, config=None):
    """把 URP 多种学期表述归一化为 YYYY-YYYY-1/2，避免不同查分入口重复提醒同一门课。"""
    text = str(raw_semester or '').strip()
    if not text:
        return current_semester_key(config)
    match = re.search(r'((?:19|20)\d{2})\s*[-至]\s*((?:19|20)\d{2})', text)
    term = 0
    explicit = re.search(r'第\s*([一二三四1-4])\s*学期', text)
    num_match = re.search(r'(?:19|20)\d{2}-(?:19|20)\d{2}-([1-4])(?:-|$)', text)
    cn_map = {'一': 1, '二': 2, '三': 3, '四': 4, '1': 1, '2': 2, '3': 3, '4': 4}
    if num_match:
        term = int(num_match.group(1))
    elif explicit:
        term = cn_map.get(explicit.group(1), 0)
    elif '秋' in text or '上' in text:
        term = 1
    elif '春' in text or '下' in text:
        term = 2
    if match and term:
        return f'{match.group(1)}-{match.group(2)}-{term}'
    return text[:64]


def _clean_code_str(value):
    """保留课程号与课序号前导零，仅做字符串去空白。"""
    if value is None:
        return ''
    return str(value).strip()


def canonical_course_key(course_no, course_seq, course_name, credit=''):
    """构造稳定课程键：优先保留前导零的 course_no + course_seq，缺失时回退课程名+学分。"""
    cno = _clean_code_str(course_no)
    cseq = _clean_code_str(course_seq)
    if cno:
        return f'cno:{cno}|{cseq}'[:160]
    cname = re.sub(r'\s+', ' ', str(course_name or '').strip())
    cred = str(credit or '').strip()
    return f'name:{cname}|{cred}'[:160]


def score_fingerprint(score, *, source=''):
    normalized = re.sub(r'\s+', ' ', str(score or '').replace('\xa0', ' ').strip())
    return hashlib.sha256(f'{normalized}'.encode('utf-8')).hexdigest()[:32]


def normalize_grade_items(raw_items, *, semester_key, source='current'):
    """标准化来自 urp/query.py（或未来补全 course_no/course_seq 后）的成绩列表。"""
    deduped = {}
    for raw in raw_items or ():
        if not isinstance(raw, dict):
            continue
        course_name = re.sub(
            r'\s+', ' ',
            str(raw.get('course') or raw.get('课程名') or raw.get('course_name') or '').strip(),
        )
        if not course_name:
            continue
        course_no = _clean_code_str(
            raw.get('course_no') if raw.get('course_no') is not None else raw.get('课程号', '')
        )
        course_seq = _clean_code_str(
            raw.get('course_seq') if raw.get('course_seq') is not None else raw.get('课序号', '')
        )
        credit = _clean_code_str(
            raw.get('credit') if raw.get('credit') is not None else raw.get('学分', '')
        )
        score = re.sub(
            r'\s+', ' ',
            str(raw.get('score') if raw.get('score') is not None else raw.get('成绩', '')).replace('\xa0', ' ').strip(),
        )
        ckey = canonical_course_key(course_no, course_seq, course_name, credit)
        shash = score_fingerprint(score, source=source)
        item = NormalizedGradeItem(
            semester=semester_key,
            course_key=ckey,
            course_no=course_no,
            course_seq=course_seq,
            course_name=course_name,
            credit=credit,
            score=score,
            score_hash=shash,
            source=source,
        )
        existing = deduped.get(ckey)
        # 同轮合并时，有分数记录优先于空分数记录
        if existing is None or (not existing.score and item.score):
            deduped[ckey] = item
    return tuple(deduped.values())


def _verification_secret():
    secret = (
        os.environ.get('GRADE_ALERT_CODE_SECRET', '').strip()
        or os.environ.get('GRADE_ALERT_UNSUBSCRIBE_SECRET', '').strip()
        or os.environ.get('SECRET_KEY', '').strip()
    )
    if not secret:
        try:
            from flask import current_app
            secret = str(current_app.secret_key or '').strip()
        except Exception:
            secret = ''
    if not secret:
        raise GradeAlertError('服务器缺少验证码签名密钥配置', status=503, code='SERVICE_UNAVAILABLE')
    return secret


def _hash_verification_code(username, normalized_email, code):
    payload = f'{username}:{normalized_email}:{code}'.encode('utf-8')
    return hmac.new(_verification_secret().encode('utf-8'), payload, hashlib.sha256).hexdigest()


def check_grade_alert_membership(conn, username):
    """独立于 grades_require_member 的会员实时校验。"""
    row = conn.execute(
        'SELECT member_type, expire_time FROM memberships WHERE username = ?',
        (username,),
    ).fetchone()
    status = membership_status(row)
    min_level = _min_member_level()
    if not row:
        return False, 'nonmember', status
    if status['invalid_expiry']:
        return False, 'invalid_expiry', status
    if not status['is_member']:
        return False, 'expired', status
    if min_level == 'advanced' and row['member_type'] != 'advanced':
        return False, 'level_insufficient', status
    return True, 'ok', status


def has_persistent_binding(conn, username):
    """核查学号是否存在持久绑定（Web 或微信）及有效已存加密凭据。"""
    account = conn.execute(
        'SELECT username, password FROM user_account WHERE username = ?',
        (username,),
    ).fetchone()
    if not account or not str(account['password'] or '').strip():
        return False, None
    web_row = conn.execute(
        'SELECT 1 FROM users WHERE username = ? LIMIT 1',
        (username,),
    ).fetchone()
    if web_row:
        return True, migrate_account_password(conn, username, account['password'])
    wx_row = conn.execute(
        'SELECT 1 FROM wechat_account_bindings WHERE username = ? LIMIT 1',
        (username,),
    ).fetchone()
    if wx_row:
        return True, migrate_account_password(conn, username, account['password'])
    return False, None


def _cancel_user_pending_work(conn, username, *, reason, now_iso, now_ts):
    conn.execute(
        "UPDATE grade_alert_deliveries SET status = 'cancelled', last_error = ?, updated_at = ? "
        "WHERE username = ? AND status IN ('pending', 'retry')",
        (reason[:255], now_iso, username),
    )
    conn.execute(
        "UPDATE grade_alert_fanout_tasks SET status = 'expired', updated_at = ? "
        "WHERE username = ? AND status = 'pending'",
        (now_ts, username),
    )


def handle_account_unbound(username, *, conn=None, now_ts=None):
    """当学号在 Web 与微信均无剩余持久绑定时，自动停用出成绩提醒并取消在途发信。"""
    if not username:
        return False
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)

    def _apply(connection):
        still_bound, _ = has_persistent_binding(connection, username)
        if still_bound:
            return False
        sub = connection.execute(
            'SELECT state FROM grade_alert_subscriptions WHERE username = ?',
            (username,),
        ).fetchone()
        if not sub:
            return False
        if sub['state'] != 'off':
            connection.execute(
                "UPDATE grade_alert_subscriptions SET state = 'unbound', pause_reason = 'account_unbound', "
                "status_message = ?, updated_at = ? WHERE username = ?",
                (_DEFAULT_STATE_MESSAGES['unbound'], iso, username),
            )
        _cancel_user_pending_work(connection, username, reason='account_unbound', now_iso=iso, now_ts=ts)
        return True

    if conn is not None:
        return _apply(conn)
    with get_db() as owned:
        return _apply(owned)


def _format_status_response(state, *, sub=None, message=None):
    assert state in VALID_API_STATES
    email = sub['email'] if sub else ''
    return {
        'ok': True,
        'state': state,
        'masked_email': mask_email(email) if email else '',
        'last_checked_at': (sub['last_checked_at'] if sub else None) or None,
        'include_scores': bool(sub['include_scores']) if sub else False,
        'message': message if message is not None else _DEFAULT_STATE_MESSAGES[state],
    }


def get_alert_status(user, *, smtp_config=None, now_ts=None):
    """GET /api/grade-alerts 契约状态读取与实时资格对账。"""
    available = is_grade_alert_service_available(smtp_config)
    if not user or user.get('temporary'):
        if not available:
            return _format_status_response('unavailable')
        msg = (
            '临时登录不保存密码，无法使用后台出成绩提醒，请重新登录并勾选保存账号。'
            if user and user.get('temporary')
            else _DEFAULT_STATE_MESSAGES['unbound']
        )
        return _format_status_response('unbound', message=msg)

    username = user['username']
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        sub = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?',
            (username,),
        ).fetchone()
        if not available:
            return _format_status_response('unavailable', sub=sub)

        bound, _ = has_persistent_binding(conn, username)
        if not bound:
            if sub and sub['state'] == 'active':
                conn.execute(
                    "UPDATE grade_alert_subscriptions SET state = 'unbound', pause_reason = 'account_unbound', "
                    "status_message = ?, updated_at = ? WHERE username = ?",
                    (_DEFAULT_STATE_MESSAGES['unbound'], iso, username),
                )
                _cancel_user_pending_work(conn, username, reason='account_unbound', now_iso=iso, now_ts=ts)
            return _format_status_response('unbound', sub=sub)

        member_ok, member_reason, _ = check_grade_alert_membership(conn, username)
        if not member_ok:
            if sub and sub['state'] in ('active', 'paused', 'expired', 'relogin'):
                if sub['state'] in ('active', 'paused'):
                    conn.execute(
                        "UPDATE grade_alert_subscriptions SET state = 'expired', "
                        "pause_reason = 'membership_expired', status_message = ?, updated_at = ? "
                        "WHERE username = ?",
                        (_DEFAULT_STATE_MESSAGES['expired'], iso, username),
                    )
                    _cancel_user_pending_work(conn, username, reason='membership_expired', now_iso=iso, now_ts=ts)
                return _format_status_response('expired', sub=sub)
            msg = (
                '会员到期时间异常，请联系管理员核对。'
                if member_reason == 'invalid_expiry'
                else '此功能仅限有效支持版会员使用，请升级会员后开启。'
                if member_reason == 'level_insufficient'
                else _DEFAULT_STATE_MESSAGES['nonmember']
            )
            return _format_status_response('nonmember', sub=sub, message=msg)

        if not sub or sub['state'] in ('off', 'unbound'):
            return _format_status_response('off', sub=sub)
        if sub['state'] == 'expired':
            return _format_status_response(
                'paused',
                sub=sub,
                message='会员已恢复有效，请重新开启提醒以核对登录态并刷新基线。',
            )
        state = sub['state'] if sub['state'] in VALID_API_STATES else 'paused'
        msg = sub['status_message'] or _DEFAULT_STATE_MESSAGES[state]
        return _format_status_response(state, sub=sub, message=msg)


def _require_eligible_member_user(conn, user):
    if not user or user.get('temporary'):
        raise GradeAlertError(
            '临时登录不支持后台出成绩提醒，请先持久绑定教务账号。',
            status=403,
            code='PERSISTENT_BINDING_REQUIRED',
        )
    username = user['username']
    bound, stored_password = has_persistent_binding(conn, username)
    if not bound or not stored_password:
        raise GradeAlertError(
            '请先持久绑定教务账号后再使用出成绩提醒。',
            status=403,
            code='PERSISTENT_BINDING_REQUIRED',
        )
    member_ok, reason, _ = check_grade_alert_membership(conn, username)
    if not member_ok:
        msg = (
            '您的会员已过期，请续费后再开启出成绩邮件提醒。'
            if reason == 'expired'
            else '此功能需要支持版会员，请升级后再开启。'
            if reason == 'level_insufficient'
            else '出成绩邮件提醒仅限有效会员使用，请先开通会员。'
        )
        raise GradeAlertError(msg, status=403, code='MEMBER_REQUIRED')
    return username, stored_password


def send_verification_code(user, raw_email, *, mail_transport=None, smtp_config=None, now_ts=None):
    """发送 6 位邮箱验证码，按用户与目标邮箱双维度限流，数据库只保存哈希。"""
    if not is_grade_alert_service_available(smtp_config):
        raise GradeAlertError(_DEFAULT_STATE_MESSAGES['unavailable'], status=503, code='SERVICE_UNAVAILABLE')
    try:
        normalized = normalize_email(raw_email)
    except ValueError as exc:
        raise GradeAlertError(str(exc), status=400, code='INVALID_EMAIL') from exc

    ts = _now_epoch(now_ts)
    ehash = email_hash(normalized)
    code = f'{secrets.randbelow(1000000):06d}'

    with get_db() as conn:
        _begin_write(conn)
        username, _ = _require_eligible_member_user(conn, user)

        # 清理明显过期且超过 24 小时的旧记录，控制表体积
        conn.execute('DELETE FROM grade_alert_verification_codes WHERE created_at < ?', (ts - 86400 * 2,))

        # 冷却检查：同账号或同邮箱 60 秒内最多 1 次
        recent_user = conn.execute(
            'SELECT created_at FROM grade_alert_verification_codes '
            'WHERE username = ? AND created_at > ? ORDER BY created_at DESC LIMIT 1',
            (username, ts - CODE_COOLDOWN_SECONDS),
        ).fetchone()
        recent_email = conn.execute(
            'SELECT created_at FROM grade_alert_verification_codes '
            'WHERE email_hash = ? AND created_at > ? ORDER BY created_at DESC LIMIT 1',
            (ehash, ts - CODE_COOLDOWN_SECONDS),
        ).fetchone()
        latest_ts = max(
            recent_user['created_at'] if recent_user else 0,
            recent_email['created_at'] if recent_email else 0,
        )
        if latest_ts:
            wait = max(1, CODE_COOLDOWN_SECONDS - (ts - int(latest_ts)))
            raise GradeAlertError(
                f'验证码发送过于频繁，请 {wait} 秒后再试。',
                status=429,
                code='RATE_LIMITED',
                retry_after=wait,
            )

        user_hour = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE username = ? AND created_at > ?',
            (username, ts - 3600),
        ).fetchone()['n']
        user_day = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE username = ? AND created_at > ?',
            (username, ts - 86400),
        ).fetchone()['n']
        email_hour = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE email_hash = ? AND created_at > ?',
            (ehash, ts - 3600),
        ).fetchone()['n']
        email_day = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE email_hash = ? AND created_at > ?',
            (ehash, ts - 86400),
        ).fetchone()['n']
        if (
            user_hour >= CODE_USER_HOURLY_LIMIT
            or user_day >= CODE_USER_DAILY_LIMIT
            or email_hour >= CODE_EMAIL_HOURLY_LIMIT
            or email_day >= CODE_EMAIL_DAILY_LIMIT
        ):
            raise GradeAlertError('验证码发送次数已达上限，请稍后再试。', status=429, code='RATE_LIMITED', retry_after=3600)

        code_hash = _hash_verification_code(username, normalized, code)
        # 使同一账号对同一邮箱此前未使用的旧验证码失效，防止多码并存重放
        conn.execute(
            'UPDATE grade_alert_verification_codes SET used_at = ? '
            'WHERE username = ? AND email_hash = ? AND used_at IS NULL',
            (ts, username, ehash),
        )
        cursor = conn.execute(
            '''INSERT INTO grade_alert_verification_codes
               (username, email, email_hash, code_hash, attempts, max_attempts, expires_at, used_at, created_at)
               VALUES (?, ?, ?, ?, 0, ?, ?, NULL, ?)''',
            (username, normalized, ehash, code_hash, CODE_MAX_ATTEMPTS, ts + CODE_TTL_SECONDS, ts),
        )
        code_id = cursor.lastrowid

    try:
        message = build_verification_email(normalized, code, ttl_minutes=CODE_TTL_SECONDS // 60, config=smtp_config)
        send_email(message, config=smtp_config, transport=mail_transport)
    except (MailConfigError, MailDeliveryError) as exc:
        # 保留频率计数记录，但作废未送达的验证码防止被猜测
        with get_db() as conn:
            conn.execute(
                'UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ? AND used_at IS NULL',
                (ts, code_id),
            )
        _logger.warning('grade_alert_send_code_failed email=%s error=%s', mask_email(normalized), type(exc).__name__)
        raise GradeAlertError(f'验证码邮件发送失败：{exc}', status=503, code='MAIL_SEND_FAILED') from exc

    return {'ok': True, 'message': f'验证码已发送至 {mask_email(normalized)}，10 分钟内有效。'}


def _verify_code_read_or_penalize(conn, username, normalized_email, raw_code, now_ts):
    """核验最新有效验证码，错码原子累加尝试次数，正确则返回可消费的 code_id。"""
    code = str(raw_code or '').strip()
    if not re.fullmatch(r'\d{6}', code):
        raise GradeAlertError('请输入 6 位数字验证码。', status=400, code='INVALID_CODE')
    ehash = email_hash(normalized_email)
    row = conn.execute(
        'SELECT * FROM grade_alert_verification_codes '
        'WHERE username = ? AND email_hash = ? AND used_at IS NULL '
        'ORDER BY id DESC LIMIT 1' + _for_update_clause(conn),
        (username, ehash),
    ).fetchone()
    if not row:
        raise GradeAlertError('验证码不存在或已使用，请重新获取。', status=400, code='CODE_INVALID')
    if int(row['expires_at']) < now_ts:
        conn.execute('UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ?', (now_ts, row['id']))
        raise GradeAlertError('验证码已过期，请重新获取。', status=400, code='CODE_EXPIRED')
    if int(row['attempts']) >= int(row['max_attempts']):
        conn.execute('UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ?', (now_ts, row['id']))
        raise GradeAlertError('验证码错误次数过多，请重新获取。', status=400, code='CODE_EXHAUSTED')

    expected = _hash_verification_code(username, normalized_email, code)
    if not hmac.compare_digest(expected, str(row['code_hash'] or '')):
        new_attempts = int(row['attempts']) + 1
        exhausted = new_attempts >= int(row['max_attempts'])
        conn.execute(
            'UPDATE grade_alert_verification_codes SET attempts = ?, used_at = CASE WHEN ? THEN ? ELSE used_at END '
            'WHERE id = ?',
            (new_attempts, 1 if exhausted else 0, now_ts, row['id']),
        )
        msg = '验证码错误次数过多，请重新获取。' if exhausted else '验证码不正确，请核对后重试。'
        raise GradeAlertError(msg, status=400, code='CODE_MISMATCH')
    return int(row['id'])


def _consume_code_atomic(conn, code_id, username, ehash, now_ts):
    cursor = conn.execute(
        'UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ? AND used_at IS NULL',
        (now_ts, code_id),
    )
    if cursor.rowcount != 1:
        raise GradeAlertError('验证码已被使用，请重新获取。', status=400, code='CODE_REPLAYED')
    conn.execute(
        'UPDATE grade_alert_verification_codes SET used_at = ? '
        'WHERE username = ? AND email_hash = ? AND used_at IS NULL',
        (now_ts, username, ehash),
    )


def sync_user_courses_from_schedule(conn, username, *, config=None, now_ts=None):
    """将用户已缓存课表与基线课程同步到教学班分组索引表，保留课程号/课序号前导零。"""
    cfg = config if config is not None else get_config()
    semester_key = current_semester_key(cfg)
    iso = _now_iso(now_ts)
    try:
        raw_schedule = read_raw_schedule(username, cfg)
    except Exception:
        raw_schedule = {}

    courses = {}
    if isinstance(raw_schedule, dict):
        for week_items in raw_schedule.values():
            if not isinstance(week_items, list):
                continue
            for item in week_items:
                if not isinstance(item, dict):
                    continue
                cno = _clean_code_str(
                    item.get('course_no') if item.get('course_no') is not None else item.get('课程号', '')
                )
                cseq = _clean_code_str(
                    item.get('course_seq') if item.get('course_seq') is not None else item.get('课序号', '')
                )
                cname = re.sub(
                    r'\s+', ' ',
                    str(item.get('course_name') or item.get('课程名') or item.get('course') or '').strip(),
                )
                if not cno:
                    continue
                ckey = canonical_course_key(cno, cseq, cname)
                courses[ckey] = (cno, cseq, cname)

    if courses:
        conn.execute(
            'DELETE FROM grade_alert_courses WHERE username = ? AND semester_key = ?',
            (username, semester_key),
        )
        conn.executemany(
            '''INSERT OR REPLACE INTO grade_alert_courses
               (username, semester_key, course_key, course_no, course_seq, course_name, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            [
                (username, semester_key, ckey, cno, cseq, cname, iso)
                for ckey, (cno, cseq, cname) in courses.items()
            ],
        )
    return len(courses)


def _sync_courses_from_items(conn, username, semester_key, items, *, now_iso):
    rows = []
    for item in items:
        if item.course_no:
            rows.append((
                username, semester_key, item.course_key, item.course_no, item.course_seq, item.course_name, now_iso,
            ))
    if rows:
        conn.executemany(
            '''INSERT OR REPLACE INTO grade_alert_courses
               (username, semester_key, course_key, course_no, course_seq, course_name, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            rows,
        )


def _ensure_background_urp_login(username, stored_password, *, config=None, force_relogin=False, deadline_seconds=25):
    """后台独立登录/探活：复用磁盘 Cookie 与同账号锁，不占用前台交互槽位，不隔离前台线路。"""
    cfg = config if config is not None else get_config()
    preferred = normalize_urp_url(get_current_urp_url())
    candidates, _ = urp_login_candidates(preferred)
    if not candidates:
        raise GradeAlertFetchError('transient', '当前没有可用的教务线路')
    target_url = _session_urp_url(username, False, candidates, preferred)
    key = _login_key(username, target_url)

    with isolate_background_urp_traffic(), use_config_snapshot(cfg), _limit_login_deadline(time.monotonic() + deadline_seconds):
        with _hold_session_lock(username, target_url, key) as acquired:
            if not acquired:
                raise GradeAlertFetchError('transient', '教务会话正忙，请稍后重试')

            if not force_relogin and user_cookie_exists(username, target_url):
                with _lease_transport_context(target_url, None, cfg):
                    probe = URP_login(target_url, username, stored_password, stored_password=True)
                    try:
                        if probe.is_logined():
                            _record_session_verified(username, target_url)
                            return target_url
                    finally:
                        probe.x.close()

            # Cookie 缺失或已过期：执行安全重登，先校验密码能否解密
            try:
                CredentialCipher().decrypt(stored_password)
            except CredentialError as exc:
                raise GradeAlertFetchError('credentials', '已保存的教务密码无法解密，请重新登录绑定。') from exc

            if not force_relogin:
                delete_user_cookies(username, target_url)

            last_err = '暂时无法连接学校教务系统，请稍后重试。'
            for line in candidates:
                with _lease_transport_context(line, None, cfg):
                    helper = URP_login(line, username, stored_password, stored_password=True)
                    try:
                        success, message, _ = helper.login()
                    finally:
                        helper.x.close()
                if success:
                    _record_session_verified(username, line)
                    return line
                if message == _LOGIN_FAILURE_MESSAGES['credentials']:
                    raise GradeAlertFetchError('credentials', message)
                if message == _LOGIN_FAILURE_MESSAGES['locked']:
                    raise GradeAlertFetchError('locked', message)
                last_err = str(message or last_err)
                if not isinstance(message, UpstreamUnavailableMessage):
                    break
            raise GradeAlertFetchError('transient', last_err)


def fetch_trusted_grade_snapshot(username, stored_password, *, config=None, urp_fetcher=None):
    """拉取可信完整成绩快照（合法空列表视为有效；任何异常页/拒绝/评教/网络错均抛 GradeAlertFetchError）。"""
    cfg = config if config is not None else get_config()
    if urp_fetcher is not None:
        return urp_fetcher(username, stored_password, cfg)

    with isolate_background_urp_traffic(), use_config_snapshot(cfg):
        for attempt in range(2):
            url = _ensure_background_urp_login(
                username, stored_password, config=cfg, force_relogin=(attempt > 0),
            )
            query = URP_query(url, username)
            try:
                try:
                    raw_current = query.score_current_semester()
                    sem_key = current_semester_key(cfg)
                    items = normalize_grade_items(raw_current, semester_key=sem_key, source='current')
                    return GradeSnapshot(semester_key=sem_key, semester_label=sem_key, items=items, source='current')
                except RuntimeError as exc:
                    if '本学期成绩查询未打开' not in str(exc):
                        raise
                    # 降级到全部及格成绩总览最新学期 + 尚不及格
                    semesters = [s for s in query.get_semesters() if s]
                    from services.urp_service import _semester_sort_key
                    latest = max(
                        enumerate(semesters),
                        key=lambda pair: _semester_sort_key(pair[1], pair[0]),
                    )[1] if semesters else ''
                    sem_key = normalize_semester_key(latest, cfg)
                    passed_raw = query.score_by_semester(latest) if latest else []
                    failed_raw = (query.score_failed() or {}).get('current', [])
                    passed_items = normalize_grade_items(passed_raw, semester_key=sem_key, source='passed')
                    failed_items = normalize_grade_items(failed_raw, semester_key=sem_key, source='failed')
                    merged = {item.course_key: item for item in passed_items}
                    for item in failed_items:
                        merged.setdefault(item.course_key, item)
                    return GradeSnapshot(
                        semester_key=sem_key,
                        semester_label=latest or sem_key,
                        items=tuple(merged.values()),
                        source='overview',
                    )
            except URPSessionExpiredError:
                if attempt == 0:
                    continue
                raise GradeAlertFetchError('transient', '教务会话已过期且重登未恢复，请稍后重试。')
            except GradeEvaluationRequiredError as exc:
                raise GradeAlertFetchError('evaluation_required', str(exc)) from exc
            except GradeAccessDeniedError as exc:
                raise GradeAlertFetchError('access_denied', str(exc)) from exc
            except GradePageError as exc:
                if exc.session_expired and attempt == 0:
                    continue
                raise GradeAlertFetchError('transient', str(exc)) from exc
            except Exception as exc:
                raise GradeAlertFetchError('transient', f'教务查询暂不可用（{type(exc).__name__}）') from exc
            finally:
                query.x.close()
    raise GradeAlertFetchError('transient', '教务查询未能完成，请稍后重试。')


def enable_grade_alert(
    user,
    *,
    email,
    code='',
    consent=False,
    include_scores=False,
    urp_fetcher=None,
    smtp_config=None,
    now_ts=None,
):
    """开启或安全换绑出成绩邮件提醒。

    - 换绑（原状态 active 且已有有效基线）：新邮箱验证码通过前绝不修改旧邮箱和原状态；
      换绑后保留基线与已发去重记录。
    - 首开或从非 active 状态恢复：必须同步拉取可信完整基线（含合法空）；拉取失败绝不启用。
    """
    if not is_grade_alert_service_available(smtp_config):
        raise GradeAlertError(_DEFAULT_STATE_MESSAGES['unavailable'], status=503, code='SERVICE_UNAVAILABLE')
    if consent is not True:
        raise GradeAlertError('请先阅读并勾选同意授权后台自动查分与邮件提醒。', status=400, code='CONSENT_REQUIRED')
    if not isinstance(include_scores, bool):
        raise GradeAlertError('include_scores 参数必须为布尔值。', status=400, code='INVALID_INPUT')
    try:
        normalized = normalize_email(email)
    except ValueError as exc:
        raise GradeAlertError(str(exc), status=400, code='INVALID_EMAIL') from exc

    ehash = email_hash(normalized)
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    code_str = str(code or '').strip()

    with get_db() as conn:
        _begin_write(conn)
        username, stored_password = _require_eligible_member_user(conn, user)
        existing = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()

        is_active_with_baseline = bool(
            existing and existing['state'] == 'active' and int(existing['baseline_ready'] or 0) == 1
        )
        same_verified_email = is_active_with_baseline and (existing['email'] == normalized)

        # Case A: 已开启且有基线 -> 安全换绑或更新偏好，保留旧邮箱直到新验证码原子核验通过
        if is_active_with_baseline:
            if not same_verified_email or code_str:
                code_id = _verify_code_read_or_penalize(conn, username, normalized, code_str, ts)
                _consume_code_atomic(conn, code_id, username, ehash, ts)
            conn.execute(
                '''UPDATE grade_alert_subscriptions
                   SET email = ?, email_hash = ?, include_scores = ?,
                       consent_version = ?, consent_at = ?,
                       bounce_count = CASE WHEN email != ? THEN 0 ELSE bounce_count END,
                       last_bounce_at = CASE WHEN email != ? THEN NULL ELSE last_bounce_at END,
                       pause_reason = '', status_message = '', updated_at = ?
                   WHERE username = ?''',
                (
                    normalized, ehash, 1 if include_scores else 0,
                    CONSENT_VERSION, iso,
                    normalized, normalized, iso, username,
                ),
            )
            sync_user_courses_from_schedule(conn, username, now_ts=ts)
            msg = '提醒偏好已更新。' if same_verified_email else f'已换绑提醒邮箱为 {mask_email(normalized)}。'
            return {'ok': True, 'message': msg}

        # Case B: 首开或重新开启 -> 先校验验证码（错码扣次数并直接拒绝，不打教务）
        code_id = _verify_code_read_or_penalize(conn, username, normalized, code_str, ts)

    # 释放数据库连接后再访问 URP 拉取可信完整基线
    cfg = get_config()
    try:
        snapshot = fetch_trusted_grade_snapshot(username, stored_password, config=cfg, urp_fetcher=urp_fetcher)
    except GradeAlertFetchError as exc:
        _logger.warning('grade_alert_baseline_failed kind=%s', exc.kind)
        if exc.kind in ('credentials', 'locked'):
            raise GradeAlertError(f'无法建立成绩基线（{exc}），提醒未开启，请重新验证教务账号。', status=409, code='URP_RELOGIN_REQUIRED') from exc
        if exc.kind == 'evaluation_required':
            raise GradeAlertError(f'无法建立成绩基线（{exc}），提醒未开启。', status=409, code='EVALUATION_REQUIRED') from exc
        if exc.kind == 'access_denied':
            raise GradeAlertError(f'无法建立成绩基线（{exc}），提醒未开启。', status=403, code='GRADE_ACCESS_DENIED') from exc
        raise GradeAlertError(f'暂时无法拉取完整成绩基线（{exc}），提醒未开启，请稍后重试。', status=503, code='BASELINE_UNAVAILABLE') from exc

    # 拉取基线成功（允许合法空 items=()），单事务原子消费验证码 + 写入基线 + 置为 active
    with get_db() as conn:
        _begin_write(conn)
        username, _ = _require_eligible_member_user(conn, user)
        _consume_code_atomic(conn, code_id, username, ehash, ts)

        # 替换当前学期基线（保留历史学期基线不动；合法空列表则本学期 0 条但 baseline_ready=1）
        conn.execute(
            'DELETE FROM grade_alert_baselines WHERE username = ? AND semester = ?',
            (username, snapshot.semester_key),
        )
        if snapshot.items:
            conn.executemany(
                '''INSERT OR REPLACE INTO grade_alert_baselines
                   (username, semester, course_key, course_no, course_seq, course_name,
                    credit, score, score_hash, source, first_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                [
                    (
                        username, item.semester, item.course_key, item.course_no, item.course_seq,
                        item.course_name, item.credit, item.score, item.score_hash, item.source, iso, iso,
                    )
                    for item in snapshot.items
                ],
            )
            # 将基线已有成绩标记为已观测，杜绝首开重发历史成绩
            conn.executemany(
                '''INSERT OR IGNORE INTO grade_alert_notified_items
                   (username, semester, course_key, score_hash, delivery_id, created_at)
                   VALUES (?, ?, ?, ?, 0, ?)''',
                [
                    (username, item.semester, item.course_key, item.score_hash, iso)
                    for item in snapshot.items
                ],
            )
        sync_user_courses_from_schedule(conn, username, config=cfg, now_ts=ts)
        _sync_courses_from_items(conn, username, snapshot.semester_key, snapshot.items, now_iso=iso)

        existing = conn.execute(
            'SELECT created_at FROM grade_alert_subscriptions WHERE username = ?',
            (username,),
        ).fetchone()
        created_at = existing['created_at'] if existing else iso
        conn.execute(
            '''INSERT OR REPLACE INTO grade_alert_subscriptions
               (username, state, email, email_hash, include_scores, consent_version, consent_at,
                baseline_ready, baseline_semester, baseline_updated_at, last_checked_at,
                last_notified_at, last_sentinel_at, next_check_after, pause_reason,
                status_message, bounce_count, last_bounce_at, created_at, updated_at)
               VALUES (?, 'active', ?, ?, ?, ?, ?, 1, ?, ?, ?, NULL, NULL, NULL, '', '', 0, NULL, ?, ?)''',
            (
                username, normalized, ehash, 1 if include_scores else 0, CONSENT_VERSION, iso,
                snapshot.semester_key, iso, iso, created_at, iso,
            ),
        )

    return {'ok': True, 'message': f'出成绩邮件提醒已开启（已建立初始成绩基线，共 {len(snapshot.items)} 门课程）。'}


def disable_grade_alert(user, *, now_ts=None):
    """主动关闭出成绩提醒，立即停查停发。"""
    if not user or user.get('temporary'):
        raise GradeAlertError('请先绑定教务账号。', status=403, code='PERSISTENT_BINDING_REQUIRED')
    username = user['username']
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _begin_write(conn)
        sub = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?',
            (username,),
        ).fetchone()
        if sub:
            conn.execute(
                "UPDATE grade_alert_subscriptions SET state = 'off', pause_reason = 'user_disabled', "
                "status_message = ?, updated_at = ? WHERE username = ?",
                (_DEFAULT_STATE_MESSAGES['off'], iso, username),
            )
        _cancel_user_pending_work(conn, username, reason='user_disabled', now_iso=iso, now_ts=ts)
    return {'ok': True, 'message': '已关闭出成绩邮件提醒。'}


def unsubscribe_by_token(token, *, secret=None, now_ts=None):
    """通过邮件中的签名退订链接一键退订；旧邮箱链接不能退订已换绑的新邮箱。"""
    parsed = verify_unsubscribe_token(token, secret=secret)
    if not parsed:
        return False, '退订链接无效或已过期，请登录教务助手在成绩页关闭提醒。'
    username = parsed['username']
    token_ehash = parsed['email_hash']
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _begin_write(conn)
        sub = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?',
            (username,),
        ).fetchone()
        if not sub or sub['state'] == 'off':
            return True, '该账号的出成绩邮件提醒已处于关闭状态。'
        if sub['email_hash'] and sub['email_hash'] != token_ehash:
            return False, '您已换绑新邮箱，旧邮件的退订链接已失效。'
        conn.execute(
            "UPDATE grade_alert_subscriptions SET state = 'off', pause_reason = 'user_unsubscribed', "
            "status_message = '您已通过邮件链接退订出成绩提醒。', updated_at = ? WHERE username = ?",
            (iso, username),
        )
        _cancel_user_pending_work(conn, username, reason='user_unsubscribed', now_iso=iso, now_ts=ts)
    return True, '已成功退订出成绩邮件提醒，系统不再发送通知。'


def diff_snapshot_and_queue_delivery(conn, username, snapshot, *, now_ts=None, notify_self=True):
    """将本人快照与基线比对，更新基线；notify_self=True 时原子去重并合并为一封待发邮件。

    返回 (newly_detected_items, delivery_id_or_None)。
    """
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    sub = conn.execute(
        'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
        (username,),
    ).fetchone()
    if not sub or sub['state'] != 'active' or int(sub['baseline_ready'] or 0) != 1:
        return [], None

    existing_rows = conn.execute(
        'SELECT course_key, score_hash, score FROM grade_alert_baselines WHERE username = ? AND semester = ?',
        (username, snapshot.semester_key),
    ).fetchall()
    existing_map = {row['course_key']: (row['score_hash'], row['score']) for row in existing_rows}

    detected = []
    for item in snapshot.items:
        prev = existing_map.get(item.course_key)
        if prev is None:
            detected.append(item)
        elif item.score and prev[0] != item.score_hash:
            detected.append(item)

        if prev is None:
            conn.execute(
                '''INSERT OR REPLACE INTO grade_alert_baselines
                   (username, semester, course_key, course_no, course_seq, course_name,
                    credit, score, score_hash, source, first_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    username, item.semester, item.course_key, item.course_no, item.course_seq,
                    item.course_name, item.credit, item.score, item.score_hash, item.source, iso, iso,
                ),
            )
        elif item.score and prev[0] != item.score_hash:
            conn.execute(
                '''UPDATE grade_alert_baselines
                   SET course_no = CASE WHEN ? != '' THEN ? ELSE course_no END,
                       course_seq = CASE WHEN ? != '' THEN ? ELSE course_seq END,
                       course_name = ?, credit = ?, score = ?, score_hash = ?, source = ?, updated_at = ?
                   WHERE username = ? AND semester = ? AND course_key = ?''',
                (
                    item.course_no, item.course_no, item.course_seq, item.course_seq,
                    item.course_name, item.credit, item.score, item.score_hash, item.source, iso,
                    username, item.semester, item.course_key,
                ),
            )

    _sync_courses_from_items(conn, username, snapshot.semester_key, snapshot.items, now_iso=iso)
    conn.execute(
        'UPDATE grade_alert_subscriptions SET last_checked_at = ?, baseline_updated_at = ?, updated_at = ? '
        'WHERE username = ?',
        (iso, iso, iso, username),
    )

    if not detected:
        return [], None

    # 若本轮检测到的课程恰好对应待执行的定向复查任务，直接标记完成，避免重复查分
    for item in detected:
        conn.execute(
            "UPDATE grade_alert_fanout_tasks SET status = 'done', updated_at = ? "
            "WHERE username = ? AND semester_key = ? AND trigger_course_key = ? AND status = 'pending'",
            (ts, username, item.semester, item.course_key),
        )

    claimed = []
    for item in detected:
        cursor = conn.execute(
            '''INSERT OR IGNORE INTO grade_alert_notified_items
               (username, semester, course_key, score_hash, delivery_id, created_at)
               VALUES (?, ?, ?, ?, NULL, ?)''',
            (username, item.semester, item.course_key, item.score_hash, iso),
        )
        if cursor.rowcount == 1:
            claimed.append(item)

    if not claimed:
        return detected, None

    if not notify_self:
        # 前台用户刚亲自查到这些成绩，标记为 0 表示本人已阅，不重复发邮件
        for item in claimed:
            conn.execute(
                'UPDATE grade_alert_notified_items SET delivery_id = 0 '
                'WHERE username = ? AND semester = ? AND course_key = ? AND score_hash = ?',
                (username, item.semester, item.course_key, item.score_hash),
            )
        return claimed, None

    payload = json.dumps(
        {'semester_label': snapshot.semester_label, 'items': [item.to_payload() for item in claimed]},
        ensure_ascii=False,
    )
    cursor = conn.execute(
        '''INSERT INTO grade_alert_deliveries
           (username, email, include_scores, payload_json, status, attempts, max_attempts,
            next_retry_at, last_error, bounce_type, created_at, sent_at, updated_at)
           VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, '', '', ?, NULL, ?)''',
        (
            username, sub['email'], int(sub['include_scores'] or 0), payload,
            DELIVERY_MAX_ATTEMPTS, ts, iso, iso,
        ),
    )
    delivery_id = int(cursor.lastrowid)
    for item in claimed:
        conn.execute(
            'UPDATE grade_alert_notified_items SET delivery_id = ? '
            'WHERE username = ? AND semester = ? AND course_key = ? AND score_hash = ?',
            (delivery_id, username, item.semester, item.course_key, item.score_hash),
        )
    return claimed, delivery_id


def enqueue_fanout_for_detected(conn, source_username, semester_key, detected_items, *, now_ts=None):
    """当哨兵或主动查分发现某教学班新出分时，为同教学班或同班号前缀的其他活跃订阅者排队定向复查。"""
    if not detected_items:
        return 0
    ts = _now_epoch(now_ts)
    enqueued = 0
    src_prefix = verified_class_group(source_username)

    active_rows = conn.execute(
        "SELECT username FROM grade_alert_subscriptions WHERE state = 'active' AND baseline_ready = 1 AND username != ?",
        (source_username,),
    ).fetchall()
    active_users = {row['username'] for row in active_rows}
    if not active_users:
        return 0

    # 预先找出已有本学期教学班记录的用户，用于区分有课表用户与需按班号前缀兜底用户
    course_rows = conn.execute(
        'SELECT username, course_no, course_seq FROM grade_alert_courses WHERE semester_key = ?',
        (semester_key,),
    ).fetchall()
    users_with_courses = {row['username'] for row in course_rows}
    by_teaching_class = {}
    for row in course_rows:
        if row['username'] in active_users and row['course_no']:
            key = (row['course_no'], row['course_seq'])
            by_teaching_class.setdefault(key, set()).add(row['username'])

    for item in detected_items:
        targets = set()
        if item.course_no:
            group_key = f'tc:{semester_key}:{item.course_no}:{item.course_seq}'
            targets.update(by_teaching_class.get((item.course_no, item.course_seq), set()))
            # 若课序号缺失，放宽到同课程号
            if not item.course_seq:
                for (cno, _), members in by_teaching_class.items():
                    if cno == item.course_no:
                        targets.update(members)
        else:
            group_key = src_prefix or f'course:{semester_key}:{item.course_key}'

        # 同班号前缀但尚未缓存课表的活跃订阅者一并纳入定向复查
        if src_prefix:
            for candidate in active_users - users_with_courses:
                if verified_class_group(candidate) == src_prefix:
                    targets.add(candidate)

        # 排除已在该学期基线中拥有此课程成绩的用户，避免哨兵互扇造成冗余查分
        already_have = {
            row['username']
            for row in conn.execute(
                "SELECT username FROM grade_alert_baselines "
                "WHERE semester = ? AND course_key = ? AND score != ''",
                (semester_key, item.course_key),
            ).fetchall()
        }
        targets -= already_have

        for target_user in sorted(targets):
            cursor = conn.execute(
                '''INSERT OR IGNORE INTO grade_alert_fanout_tasks
                   (username, semester_key, trigger_group_key, trigger_course_key,
                    status, attempt, max_attempts, due_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)''',
                (target_user, semester_key, group_key[:160], item.course_key[:160], FANOUT_MAX_ATTEMPTS, ts, ts, ts),
            )
            if cursor.rowcount == 1:
                enqueued += 1
    return enqueued


def record_active_grade_observation(username, raw_items, *, semester='', source='current', now_ts=None):
    """复用活跃订阅者在前台主动查分得到的实时结果，更新基线并触发同教学班免费哨兵扇出。"""
    if not username or raw_items is None:
        return {'observed': False, 'new_count': 0, 'fanout': 0}
    try:
        cfg = get_config()
        sem_key = normalize_semester_key(semester, cfg)
        items = normalize_grade_items(raw_items, semester_key=sem_key, source=source)
        snapshot = GradeSnapshot(
            semester_key=sem_key,
            semester_label=semester or sem_key,
            items=items,
            source=source,
        )
        ts = _now_epoch(now_ts)
        with get_db() as conn:
            _begin_write(conn)
            sub = conn.execute(
                "SELECT state, baseline_ready FROM grade_alert_subscriptions WHERE username = ?",
                (username,),
            ).fetchone()
            if not sub or sub['state'] != 'active' or int(sub['baseline_ready'] or 0) != 1:
                return {'observed': False, 'new_count': 0, 'fanout': 0}
            detected, _ = diff_snapshot_and_queue_delivery(
                conn, username, snapshot, now_ts=ts, notify_self=False,
            )
            fanout = enqueue_fanout_for_detected(conn, username, sem_key, detected, now_ts=ts)
            return {'observed': True, 'new_count': len(detected), 'fanout': fanout}
    except Exception as exc:
        message = str(exc).lower()
        if not any(marker in message for marker in ('no such table', "doesn't exist", 'does not exist')):
            _logger.warning('grade_alert_active_observation_skipped error=%s', type(exc).__name__)
        return {'observed': False, 'new_count': 0, 'fanout': 0}


def deliver_pending_emails(*, limit=20, mail_transport=None, smtp_config=None, now_ts=None):
    """发送待发与到期重试的合并提醒邮件；发信前强制复核本人绑定、授权与会员有效性。"""
    if not is_grade_alert_service_available(smtp_config):
        return {'sent': 0, 'retried': 0, 'bounced': 0, 'cancelled': 0}
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    cfg = get_config()
    server_url = str(cfg.get('server_url') or '').strip().rstrip('/')
    stats = {'sent': 0, 'retried': 0, 'bounced': 0, 'cancelled': 0}

    with get_db() as conn:
        due_rows = conn.execute(
            "SELECT id FROM grade_alert_deliveries "
            "WHERE status IN ('pending', 'retry') AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "ORDER BY id ASC LIMIT ?",
            (ts, max(1, int(limit))),
        ).fetchall()
    due_ids = [int(row['id']) for row in due_rows]

    for delivery_id in due_ids:
        # 阶段 1：发信前原子加锁复核所有资格，并置为 sending 防止并发双发
        to_send = None
        with get_db() as conn:
            _begin_write(conn)
            row = conn.execute(
                'SELECT * FROM grade_alert_deliveries WHERE id = ?' + _for_update_clause(conn),
                (delivery_id,),
            ).fetchone()
            if not row or row['status'] not in ('pending', 'retry'):
                continue
            if row['next_retry_at'] is not None and int(row['next_retry_at']) > ts:
                continue

            username = row['username']
            sub = conn.execute(
                'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
                (username,),
            ).fetchone()
            bound, _ = has_persistent_binding(conn, username)
            if not bound:
                if sub and sub['state'] == 'active':
                    conn.execute(
                        "UPDATE grade_alert_subscriptions SET state = 'unbound', pause_reason = 'account_unbound', "
                        "status_message = ?, updated_at = ? WHERE username = ?",
                        (_DEFAULT_STATE_MESSAGES['unbound'], iso, username),
                    )
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'cancelled', last_error = 'account_unbound', "
                    "updated_at = ? WHERE id = ?",
                    (iso, delivery_id),
                )
                stats['cancelled'] += 1
                continue

            if not sub or sub['state'] != 'active' or not sub['email']:
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'cancelled', last_error = 'subscription_inactive', "
                    "updated_at = ? WHERE id = ?",
                    (iso, delivery_id),
                )
                stats['cancelled'] += 1
                continue

            member_ok, _, _ = check_grade_alert_membership(conn, username)
            if not member_ok:
                conn.execute(
                    "UPDATE grade_alert_subscriptions SET state = 'expired', pause_reason = 'membership_expired', "
                    "status_message = ?, updated_at = ? WHERE username = ?",
                    (_DEFAULT_STATE_MESSAGES['expired'], iso, username),
                )
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'cancelled', last_error = 'membership_expired', "
                    "updated_at = ? WHERE id = ?",
                    (iso, delivery_id),
                )
                stats['cancelled'] += 1
                continue

            # 实时采用当前已验证邮箱和隐私偏好
            target_email = sub['email']
            target_ehash = sub['email_hash'] or email_hash(target_email)
            include_scores = bool(sub['include_scores'])
            payload = json.loads(row['payload_json'])
            conn.execute(
                "UPDATE grade_alert_deliveries SET status = 'sending', email = ?, include_scores = ?, "
                "attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (target_email, 1 if include_scores else 0, iso, delivery_id),
            )
            to_send = {
                'id': delivery_id,
                'username': username,
                'email': target_email,
                'email_hash': target_ehash,
                'include_scores': include_scores,
                'items': payload.get('items') or [],
                'attempts': int(row['attempts']) + 1,
                'max_attempts': int(row['max_attempts'] or DELIVERY_MAX_ATTEMPTS),
            }

        if not to_send:
            continue

        # 阶段 2：无锁状态下发信
        try:
            unsub_token = generate_unsubscribe_token(to_send['username'], to_send['email_hash'])
            unsub_url = build_unsubscribe_url(server_url, unsub_token)
            mail = build_grade_alert_email(
                to_send['email'],
                new_items=to_send['items'],
                include_scores=to_send['include_scores'],
                unsubscribe_url=unsub_url,
                site_url=server_url,
                config=smtp_config,
            )
            send_email(mail, config=smtp_config, transport=mail_transport)
        except MailPermanentError as exc:
            _logger.warning('grade_alert_hard_bounce email=%s code=%s', mask_email(to_send['email']), exc.smtp_code)
            with get_db() as conn:
                _begin_write(conn)
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'bounced', bounce_type = 'hard', "
                    "last_error = ?, updated_at = ? WHERE id = ?",
                    (str(exc)[:255], iso, delivery_id),
                )
                conn.execute(
                    "UPDATE grade_alert_subscriptions SET state = 'paused', pause_reason = 'email_bounced', "
                    "status_message = ?, bounce_count = bounce_count + 1, last_bounce_at = ?, updated_at = ? "
                    "WHERE username = ? AND state = 'active'",
                    ('收件邮箱硬退信，提醒已自动暂停，请检查或换绑邮箱后重新开启。', iso, iso, to_send['username']),
                )
            stats['bounced'] += 1
        except (MailTemporaryError, MailConfigError, Exception) as exc:
            _logger.warning('grade_alert_temp_error email=%s error=%s', mask_email(to_send['email']), type(exc).__name__)
            with get_db() as conn:
                _begin_write(conn)
                if to_send['attempts'] < to_send['max_attempts']:
                    delay = DELIVERY_RETRY_BACKOFFS[min(to_send['attempts'] - 1, len(DELIVERY_RETRY_BACKOFFS) - 1)]
                    conn.execute(
                        "UPDATE grade_alert_deliveries SET status = 'retry', bounce_type = 'soft', "
                        "next_retry_at = ?, last_error = ?, updated_at = ? WHERE id = ?",
                        (ts + delay, str(exc)[:255], iso, delivery_id),
                    )
                    stats['retried'] += 1
                else:
                    conn.execute(
                        "UPDATE grade_alert_deliveries SET status = 'failed', bounce_type = 'soft', "
                        "last_error = ?, updated_at = ? WHERE id = ?",
                        (str(exc)[:255], iso, delivery_id),
                    )
                    sub_row = conn.execute(
                        'SELECT bounce_count FROM grade_alert_subscriptions WHERE username = ?',
                        (to_send['username'],),
                    ).fetchone()
                    new_bounces = int(sub_row['bounce_count'] if sub_row else 0) + 1
                    if new_bounces >= SOFT_BOUNCE_PAUSE_THRESHOLD:
                        conn.execute(
                            "UPDATE grade_alert_subscriptions SET state = 'paused', pause_reason = 'email_bounced', "
                            "status_message = ?, bounce_count = ?, last_bounce_at = ?, updated_at = ? "
                            "WHERE username = ? AND state = 'active'",
                            ('收件邮箱多次投递失败，提醒已自动暂停，请检查或换绑邮箱后重新开启。', new_bounces, iso, iso, to_send['username']),
                        )
                    else:
                        conn.execute(
                            'UPDATE grade_alert_subscriptions SET bounce_count = ?, last_bounce_at = ?, updated_at = ? '
                            'WHERE username = ?',
                            (new_bounces, iso, iso, to_send['username']),
                        )
                    stats['bounced'] += 1
        else:
            with get_db() as conn:
                _begin_write(conn)
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'sent', sent_at = ?, last_error = '', "
                    "updated_at = ? WHERE id = ?",
                    (iso, iso, delivery_id),
                )
                conn.execute(
                    'UPDATE grade_alert_subscriptions SET last_notified_at = ?, bounce_count = 0, '
                    'updated_at = ? WHERE username = ?',
                    (iso, iso, to_send['username']),
                )
            stats['sent'] += 1

    return stats


def record_external_bounce(raw_email, *, bounce_type='hard', reason='外部退信通知', now_ts=None):
    """处理外部异步 DSN/退信反馈：硬退信立即暂停，软退信累计达阈值后暂停。"""
    normalized = normalize_email(raw_email)
    ehash = email_hash(normalized)
    btype = 'hard' if str(bounce_type or 'hard').lower() == 'hard' else 'soft'
    iso = _now_iso(now_ts)
    affected = 0
    with get_db() as conn:
        _begin_write(conn)
        rows = conn.execute(
            "SELECT username, bounce_count, state FROM grade_alert_subscriptions WHERE email_hash = ?",
            (ehash,),
        ).fetchall()
        for row in rows:
            new_bounces = int(row['bounce_count'] or 0) + 1
            should_pause = (btype == 'hard') or (new_bounces >= SOFT_BOUNCE_PAUSE_THRESHOLD)
            if should_pause and row['state'] == 'active':
                conn.execute(
                    "UPDATE grade_alert_subscriptions SET state = 'paused', pause_reason = 'email_bounced', "
                    "status_message = ?, bounce_count = ?, last_bounce_at = ?, updated_at = ? WHERE username = ?",
                    (f'收件邮箱退信（{reason[:80]}），提醒已自动暂停，请换绑邮箱后重新开启。', new_bounces, iso, iso, row['username']),
                )
                _cancel_user_pending_work(conn, row['username'], reason='email_bounced', now_iso=iso, now_ts=_now_epoch(now_ts))
                affected += 1
            else:
                conn.execute(
                    'UPDATE grade_alert_subscriptions SET bounce_count = ?, last_bounce_at = ?, updated_at = ? '
                    'WHERE username = ?',
                    (new_bounces, iso, iso, row['username']),
                )
    return affected
