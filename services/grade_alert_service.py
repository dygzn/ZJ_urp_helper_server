"""出成绩邮件提醒核心业务服务（安全加固版）。

负责订阅版本化状态机、独立会员校验、邮箱验证码持久扣次限流防重放、首开可信基线
（含合法空、禁止覆盖并发关闭/换绑/解绑）、安全换绑、严谨切源与分数/课程规范化、
教学班索引刷新、本人新增合并去重、SMTP 交接与撤权串行化、sending 宕机恢复与对账、
不透明退订令牌、系统故障与收件人退信分离、以及前台主动查分复用。
"""
from dataclasses import dataclass, replace
from functools import wraps
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid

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
    MailSoftBounceError,
    MailOutcomeUnknown,
    before_smtp_handoff,
    build_grade_alert_email,
    build_unsubscribe_url,
    build_verification_email,
    email_hash,
    generate_opaque_unsubscribe_token,
    is_grade_alert_service_available,
    mask_email,
    normalize_email,
    send_email,
    unsubscribe_token_hash,
    validate_public_https_url,
)
from services.member_service import membership_status
from services.temporary_session_service import user_data_file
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
    URPSessionExpiredError, URPRequestCancelled, check_urp_request, guard_urp_requests,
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

DELIVERY_MAX_RETRIES = 3
DELIVERY_MAX_ATTEMPTS = 1 + DELIVERY_MAX_RETRIES  # 1 次初发 + 3 次退避重试（5m / 15m / 45m）
DELIVERY_RETRY_BACKOFFS = (300, 900, 2700)
SENDING_LEASE_SECONDS = 120
SOFT_BOUNCE_PAUSE_THRESHOLD = 3

UNSUBSCRIBE_TOKEN_TTL_SECONDS = 90 * 86400
DEFAULT_RETENTION_DAYS = 30

FANOUT_FOLLOWUP_DELAYS = (900, 2700)
FANOUT_MAX_ATTEMPTS = 3

# 后台与首开共用单账号重登单飞锁与短窗口限流，防止同一账号并发触发多次 OCR 登录
_RELOGIN_WINDOW_SECONDS = 600
_RELOGIN_MAX_PER_WINDOW = 2
VALID_API_STATES = frozenset({
    'off', 'active', 'paused', 'expired', 'relogin', 'unbound', 'nonmember', 'unavailable',
})
_DISABLEABLE_SUBSCRIPTION_STATES = frozenset({'active', 'paused', 'expired', 'relogin'})

_CANONICAL_SEMESTER_RE = re.compile(r'^(?:19|20)\d{2}-(?:19|20)\d{2}-[1-4]$')
_SCORE_PLACEHOLDERS = frozenset({
    '', '-', '--', '---', '—', '——', '无', '暂无', '未公布', '暂未公布',
    '待公布', '待定', '未录', '未录入', 'null', 'none', 'n/a', 'na',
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

    def to_payload(self, *, include_scores=False):
        data = {
            'semester': self.semester,
            'course_key': self.course_key,
            'course_no': self.course_no,
            'course_seq': self.course_seq,
            'course_name': self.course_name,
            'source': self.source,
        }
        if include_scores:
            data['credit'] = self.credit
            data['score'] = self.score
        return data


@dataclass(frozen=True)
class GradeSnapshot:
    semester_key: str
    semester_label: str
    items: tuple
    source: str

    @property
    def waiting_for_term(self):
        """本学期入口关闭、总览尚未列出本学期。绝不以此快照覆盖已查到的成绩。"""
        return (self.source == 'unconfirmed' and not self.semester_label and not self.items
                and is_canonical_semester_key(self.semester_key))


def _resolve_epoch(now_ts=None):
    if now_ts is None:
        return int(time.time())
    if callable(now_ts):
        return int(now_ts())
    return int(now_ts)


def _now_epoch(now_ts=None):
    return _resolve_epoch(now_ts)


def _now_dt(now_ts=None):
    return datetime.fromtimestamp(float(_resolve_epoch(now_ts)), BEIJING_TIME)


def _now_iso(now_ts=None):
    return _now_dt(now_ts).replace(microsecond=0).isoformat()


def _begin_write(conn):
    if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')


def _for_update_clause(conn):
    return '' if isinstance(conn, sqlite3.Connection) else ' FOR UPDATE'


def _retry_short_transaction(operation):
    """仅重试已回滚、无网络副作用的事务，最多补试两次。"""
    @wraps(operation)
    def run(*args, **kwargs):
        for attempt in range(3):
            try:
                return operation(*args, **kwargs)
            except Exception as exc:
                if not exc.args or exc.args[0] not in (1205, 1213) or attempt == 2:
                    raise
                time.sleep(.025 * (2 ** attempt))
    return run


def _lock_account_row(conn, username):
    _begin_write(conn)
    if not isinstance(conn, sqlite3.Connection):
        conn.execute('SELECT username FROM user_account WHERE username = ? FOR UPDATE', (username,)).fetchone()


def _table_exists(conn, table_name):
    if isinstance(conn, sqlite3.Connection):
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None
    row = conn.execute(
        'SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?',
        (table_name,),
    ).fetchone()
    return row is not None


def _min_member_level():
    level = os.environ.get('GRADE_ALERT_MIN_MEMBER_LEVEL', 'basic').strip().lower()
    return 'advanced' if level == 'advanced' else 'basic'


def _public_site_url(config=None):
    cfg = config if config is not None else get_config()
    raw = os.environ.get('GRADE_ALERT_PUBLIC_URL', '').strip() or str(cfg.get('server_url') or '').strip()
    return validate_public_https_url(raw)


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
        return ''
    if dt.month >= 7:
        return f'{dt.year}-{dt.year + 1}-1'
    return f'{dt.year - 1}-{dt.year}-2'


def is_canonical_semester_key(value):
    return bool(_CANONICAL_SEMESTER_RE.fullmatch(str(value or ''))) and int(value[5:9]) == int(value[:4]) + 1


def normalize_semester_key(raw_semester, config=None, *, strict=False):
    """把 URP 多种学期表述归一化为 YYYY-YYYY-1/2；strict=True 时无法识别返回空串。"""
    text = str(raw_semester or '').strip()
    if not text:
        return '' if strict else current_semester_key(config)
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
    return '' if strict else text[:64]


def _clean_code_str(value):
    """保留课程号与课序号前导零，仅做字符串去空白与 NFKC 规范化。"""
    if value is None:
        return ''
    return unicodedata.normalize('NFKC', str(value)).strip()


def normalize_course_name(value):
    text = unicodedata.normalize('NFKC', str(value or '').replace('\xa0', ' '))
    return re.sub(r'\s+', ' ', text).strip()


def normalize_decimal_text(raw):
    """将 85 / 85.0 / 85.00 等等价数值归一化为 '85'，85.50 -> '85.5'，非数值原样保留。"""
    text = unicodedata.normalize('NFKC', str(raw or '').replace('\xa0', ' '))
    text = re.sub(r'\s+', ' ', text).strip()
    if not text:
        return ''
    if re.fullmatch(r'[+-]?\d+(?:\.\d+)?', text):
        try:
            d = Decimal(text).normalize()
            if d == 0:
                return '0'
            out = format(d, 'f')
            if '.' in out:
                out = out.rstrip('0').rstrip('.')
            return out
        except (InvalidOperation, ValueError):
            return text
    return text


def normalize_score(raw_score):
    """过滤空占位，并规范化 85 与 85.0 等等价数值成绩。"""
    cleaned = unicodedata.normalize('NFKC', str(raw_score if raw_score is not None else '').replace('\xa0', ' '))
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if cleaned.lower() in _SCORE_PLACEHOLDERS:
        return ''
    return normalize_decimal_text(cleaned)


def normalize_credit(raw_credit):
    return normalize_decimal_text(raw_credit)


def canonical_course_key(course_no, course_seq, course_name, credit=''):
    """构造稳定课程键：优先保留前导零的 course_no + course_seq，缺失时回退规范化课程名+学分。"""
    cno = _clean_code_str(course_no)
    cseq = _clean_code_str(course_seq)
    if cno:
        return f'cno:{cno}|{cseq}'[:160]
    cname = normalize_course_name(course_name)
    cred = normalize_credit(credit)
    return f'name:{cname}|{cred}'[:160]


def score_fingerprint(score, *, source=''):
    normalized = normalize_score(score)
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:32]


def normalize_grade_items(raw_items, *, semester_key, source='current'):
    """标准化来自 urp/query.py（或补全 course_no/course_seq 后）的成绩列表。"""
    deduped = {}
    for raw in raw_items or ():
        if not isinstance(raw, dict):
            continue
        course_name = normalize_course_name(
            raw.get('course') or raw.get('课程名') or raw.get('course_name') or ''
        )
        if not course_name:
            continue
        course_no = _clean_code_str(
            raw.get('course_no') if raw.get('course_no') is not None else raw.get('课程号', '')
        )
        course_seq = _clean_code_str(
            raw.get('course_seq') if raw.get('course_seq') is not None else raw.get('课序号', '')
        )
        credit = normalize_credit(
            raw.get('credit') if raw.get('credit') is not None else raw.get('学分', '')
        )
        score = normalize_score(
            raw.get('score') if raw.get('score') is not None else raw.get('成绩', '')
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
        if existing is None or (not existing.score and item.score):
            deduped[ckey] = item
    return tuple(deduped.values())


def _parse_exam_date(raw_value):
    text = re.sub(r'[^0-9]', '', str(raw_value or ''))
    if len(text) >= 8:
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    return None


def _exam_in_current_semester(exam_time_raw, config):
    """仅当不及格记录的考试日期明确落在当前学期时间窗内时，才归入本学期。"""
    exam_dt = _parse_exam_date(exam_time_raw)
    if exam_dt is None:
        return False
    raw_start = str((config or {}).get('semester_start') or '').strip()
    try:
        start_dt = date.fromisoformat(raw_start)
    except ValueError:
        return False
    end = date(start_dt.year + 1, 2, 1) if start_dt.month >= 7 else date(start_dt.year, 7, 1)
    return start_dt <= exam_dt < end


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
        'SELECT member_type, expire_time FROM memberships WHERE username = ?' + _for_update_clause(conn),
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


def has_persistent_binding(conn, username, *, locking=False):
    """核查学号是否存在持久绑定（Web 或微信）及有效已存加密凭据；MySQL 下支持锁定读防 RR 幻读。"""
    suffix = _for_update_clause(conn) if locking else ''
    account = conn.execute(
        'SELECT username, password FROM user_account WHERE username = ?' + suffix,
        (username,),
    ).fetchone()
    if not account or not str(account['password'] or '').strip():
        return False, None
    web_row = conn.execute(
        'SELECT 1 FROM users WHERE username = ? LIMIT 1' + suffix,
        (username,),
    ).fetchone()
    if web_row:
        return True, migrate_account_password(conn, username, account['password'])
    wx_row = conn.execute(
        'SELECT 1 FROM wechat_account_bindings WHERE username = ? LIMIT 1' + suffix,
        (username,),
    ).fetchone()
    if wx_row:
        return True, migrate_account_password(conn, username, account['password'])
    return False, None


def _origin_device_still_bound(conn, user):
    """如果操作由指定 Web 设备发起，复核该原设备仍持久绑定到同一学号且非临时会话。"""
    device_id = (user or {}).get('device_id')
    if not device_id:
        return True
    username = user['username']
    row = conn.execute(
        'SELECT username,bind_time FROM users WHERE device_id = ?' + _for_update_clause(conn),
        (device_id,),
    ).fetchone()
    return bool(row and row['username'] == username and (not user.get('bind_time') or row['bind_time'] == user['bind_time']))


def _cancel_user_pending_work(conn, username, *, reason, now_iso, now_ts):
    conn.execute(
        "UPDATE grade_alert_deliveries SET status = 'cancelled', payload_json = '{}', last_error = ?, updated_at = ? "
        "WHERE username = ? AND (status IN ('pending', 'retry') OR (status = 'sending' AND handoff_stage='claimed'))" ,
        (reason[:255], now_iso, username),
    )
    conn.execute(
        "UPDATE grade_alert_fanout_tasks SET status = 'expired', updated_at = ? "
        "WHERE username = ? AND status = 'pending'",
        (now_ts, username),
    )
    conn.execute("UPDATE grade_alert_baselines SET score = '' WHERE username = ?", (username,))
    if _table_exists(conn, 'grade_alert_unsubscribe_tokens'):
        conn.execute(
            'UPDATE grade_alert_unsubscribe_tokens SET used_at = ? WHERE username = ? AND used_at IS NULL',
            (now_ts, username),
        )


def account_login_restored(conn, username, now):
    """仅已在线校验的新凭据解除熔断，重新授权之前保持停查。"""
    conn.execute("DELETE FROM grade_alert_login_limits WHERE username=?", (username,))
    conn.execute("UPDATE grade_alert_subscriptions SET state='paused',pause_reason='reauthorization_required',"
                 "status_message='教务登录已恢复，请重新验证邮箱并授权开启。',version=version+1,updated_at=? "
                 "WHERE username=? AND state='relogin'", (now, username))


def handle_account_unbound(username, *, conn=None, now_ts=None):
    """当学号在 Web 与微信均无剩余持久绑定时，原子停用提醒、递增值版本并取消待发队列。异常绝不静默吞掉。"""
    if not username:
        return False
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)

    def _apply(connection):
        _lock_account_row(connection, username)
        still_bound, _ = has_persistent_binding(connection, username, locking=True)
        if still_bound:
            return False
        sub = connection.execute(
            'SELECT state FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(connection),
            (username,),
        ).fetchone()
        if not sub:
            return False
        if sub['state'] != 'off':
            connection.execute(
                "UPDATE grade_alert_subscriptions SET state = 'unbound', pause_reason = 'account_unbound', "
                "status_message = ?, version = version + 1, updated_at = ? WHERE username = ?",
                (_DEFAULT_STATE_MESSAGES['unbound'], iso, username),
            )
        else:
            connection.execute(
                'UPDATE grade_alert_subscriptions SET version = version + 1, updated_at = ? WHERE username = ?',
                (iso, username),
            )
        _cancel_user_pending_work(connection, username, reason='account_unbound', now_iso=iso, now_ts=ts)
        return True

    if conn is not None:
        return _apply(conn)
    with get_db() as owned:
        return _apply(owned)


def _format_status_response(state, *, sub=None, message=None, can_disable=False):
    assert state in VALID_API_STATES
    email = sub['email'] if sub else ''
    return {
        'ok': True,
        'state': state,
        'masked_email': mask_email(email) if email else '',
        'can_disable': bool(can_disable),
        'last_checked_at': (sub['last_checked_at'] if sub else None) or None,
        'include_scores': bool(sub['include_scores']) if sub else False,
        'message': message if message is not None else _DEFAULT_STATE_MESSAGES[state],
    }


def get_alert_status(user, *, smtp_config=None, now_ts=None):
    """GET /api/grade-alerts 契约状态读取与实时资格对账。"""
    available = is_grade_alert_service_available(smtp_config)
    if not user or user.get('temporary'):
        if not available:
            return _format_status_response('unavailable', can_disable=False)
        msg = (
            '临时登录不保存密码，无法使用后台出成绩提醒，请重新登录并勾选保存账号。'
            if user and user.get('temporary')
            else _DEFAULT_STATE_MESSAGES['unbound']
        )
        return _format_status_response('unbound', message=msg, can_disable=False)

    username = user['username']
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _lock_account_row(conn, username)
        sub = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        origin_bound = _origin_device_still_bound(conn, user)
        if not available:
            can_disable = bool(sub and sub['state'] in _DISABLEABLE_SUBSCRIPTION_STATES and origin_bound)
            return _format_status_response('unavailable', sub=sub, can_disable=can_disable)

        bound, _ = has_persistent_binding(conn, username, locking=True)
        if not bound:
            if sub and sub['state'] == 'active':
                conn.execute(
                    "UPDATE grade_alert_subscriptions SET state = 'unbound', pause_reason = 'account_unbound', "
                    "status_message = ?, version = version + 1, updated_at = ? WHERE username = ?",
                    (_DEFAULT_STATE_MESSAGES['unbound'], iso, username),
                )
                _cancel_user_pending_work(conn, username, reason='account_unbound', now_iso=iso, now_ts=ts)
            return _format_status_response('unbound', sub=sub, can_disable=False)

        member_ok, member_reason, _ = check_grade_alert_membership(conn, username)
        if not member_ok:
            if sub and sub['state'] in _DISABLEABLE_SUBSCRIPTION_STATES:
                if sub['state'] in ('active', 'paused'):
                    conn.execute(
                        "UPDATE grade_alert_subscriptions SET state = 'expired', "
                        "pause_reason = 'membership_expired', status_message = ?, version = version + 1, updated_at = ? "
                        "WHERE username = ?",
                        (_DEFAULT_STATE_MESSAGES['expired'], iso, username),
                    )
                    _cancel_user_pending_work(conn, username, reason='membership_expired', now_iso=iso, now_ts=ts)
                return _format_status_response('expired', sub=sub, can_disable=origin_bound)
            msg = (
                '会员到期时间异常，请联系管理员核对。'
                if member_reason == 'invalid_expiry'
                else '此功能仅限有效支持版会员使用，请升级会员后开启。'
                if member_reason == 'level_insufficient'
                else _DEFAULT_STATE_MESSAGES['nonmember']
            )
            return _format_status_response('nonmember', sub=sub, message=msg, can_disable=False)

        if not sub or sub['state'] in ('off', 'unbound'):
            return _format_status_response('off', sub=sub, can_disable=False)
        if sub['state'] == 'expired':
            return _format_status_response(
                'paused',
                sub=sub,
                message='会员已恢复有效，请重新开启提醒以核对登录态并刷新基线。',
                can_disable=origin_bound,
            )
        state = sub['state'] if sub['state'] in VALID_API_STATES else 'paused'
        msg = sub['status_message'] or _DEFAULT_STATE_MESSAGES[state]
        can_disable = state in _DISABLEABLE_SUBSCRIPTION_STATES and origin_bound
        return _format_status_response(state, sub=sub, message=msg, can_disable=can_disable)


def _require_eligible_member_user(conn, user, *, check_origin_device=True):
    if not user or user.get('temporary'):
        raise GradeAlertError(
            '临时登录不支持后台出成绩提醒，请先持久绑定教务账号。',
            status=403,
            code='PERSISTENT_BINDING_REQUIRED',
        )
    username = user['username']
    if check_origin_device and not _origin_device_still_bound(conn, user):
        raise GradeAlertError(
            '当前设备绑定已失效，请重新持久绑定后再操作。',
            status=403,
            code='PERSISTENT_BINDING_REQUIRED',
        )
    bound, stored_password = has_persistent_binding(conn, username, locking=True)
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
    """发送 6 位邮箱验证码：MySQL RR 锁定读防并发绕过冷却，双维度限流，数据库仅存 HMAC 哈希。"""
    if not is_grade_alert_service_available(smtp_config):
        raise GradeAlertError(_DEFAULT_STATE_MESSAGES['unavailable'], status=503, code='SERVICE_UNAVAILABLE')
    try:
        normalized = normalize_email(raw_email)
    except ValueError as exc:
        raise GradeAlertError(str(exc), status=400, code='INVALID_EMAIL') from exc

    code_id, code, ts = _reserve_verification_code(user, normalized, now_ts)
    try:
        message = build_verification_email(normalized, code, ttl_minutes=CODE_TTL_SECONDS // 60, config=smtp_config)
        send_email(message, config=smtp_config, transport=mail_transport)
    except (MailConfigError, MailDeliveryError) as exc:
        with get_db() as conn:
            conn.execute(
                'UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ? AND used_at IS NULL',
                (ts, code_id),
            )
        _logger.warning('grade_alert_send_code_failed email=%s error=%s', mask_email(normalized), type(exc).__name__)
        raise GradeAlertError('验证码邮件发送失败，之前的验证码已失效，请稍后重新获取。', status=503, code='MAIL_SEND_FAILED') from exc

    return {'ok': True, 'message': f'验证码已发送至 {mask_email(normalized)}，10 分钟内有效。请使用最后一次申请的验证码。'}


@_retry_short_transaction
def _reserve_verification_code(user, normalized, now_ts):
    ts = _now_epoch(now_ts)
    ehash = email_hash(normalized)
    code = f'{secrets.randbelow(1000000):06d}'

    with get_db() as conn:
        _begin_write(conn)
        if user and not user.get('temporary') and user.get('username'):
            _lock_account_row(conn, user['username'])
        username, _ = _require_eligible_member_user(conn, user)
        lock_suffix = _for_update_clause(conn)

        # 不依赖空区间间隙锁。先锁账号，再串行化所有账号对同一邮箱的限流读写。
        conn.execute('INSERT OR IGNORE INTO grade_alert_email_limits (email_hash,touched_at) VALUES (?,?)', (ehash,ts))
        conn.execute('UPDATE grade_alert_email_limits SET touched_at=? WHERE email_hash=?', (ts,ehash))
        # MySQL RR 下通过 FOR UPDATE 锁定读防止并发穿透冷却和小时/日限额
        recent_user = conn.execute(
            'SELECT created_at FROM grade_alert_verification_codes '
            'WHERE username = ? AND created_at > ? ORDER BY created_at DESC LIMIT 1' + lock_suffix,
            (username, ts - CODE_COOLDOWN_SECONDS),
        ).fetchone()
        recent_email = conn.execute(
            'SELECT created_at FROM grade_alert_verification_codes '
            'WHERE email_hash = ? AND created_at > ? ORDER BY created_at DESC LIMIT 1' + lock_suffix,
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
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE username = ? AND created_at > ?' + lock_suffix,
            (username, ts - 3600),
        ).fetchone()['n']
        user_day = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE username = ? AND created_at > ?' + lock_suffix,
            (username, ts - 86400),
        ).fetchone()['n']
        email_hour = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE email_hash = ? AND created_at > ?' + lock_suffix,
            (ehash, ts - 3600),
        ).fetchone()['n']
        email_day = conn.execute(
            'SELECT COUNT(*) AS n FROM grade_alert_verification_codes WHERE email_hash = ? AND created_at > ?' + lock_suffix,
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
        return cursor.lastrowid, code, ts


@_retry_short_transaction
def _verify_code_or_persist_penalty(username, normalized_email, raw_code, now_ts):
    """核验最新有效验证码；错码、过期或超限均在独立提交中持久落库，绝不因抛错回滚扣次。"""
    code = str(raw_code or '').strip()
    code = code.translate(str.maketrans('０１２３４５６７８９', '0123456789'))
    if not re.fullmatch(r'[0-9]{6}', code):
        raise GradeAlertError('请输入 6 位数字验证码。', status=400, code='INVALID_CODE')
    ehash = email_hash(normalized_email)
    ts = _now_epoch(now_ts)
    error_to_raise = None
    verified_id = None

    with get_db() as conn:
        _begin_write(conn)
        row = conn.execute(
            'SELECT * FROM grade_alert_verification_codes '
            'WHERE username = ? AND email_hash = ? AND used_at IS NULL '
            'ORDER BY id DESC LIMIT 1' + _for_update_clause(conn),
            (username, ehash),
        ).fetchone()
        if not row:
            error_to_raise = GradeAlertError('验证码不存在或已使用，请重新获取。', status=400, code='CODE_INVALID')
        elif int(row['expires_at']) <= ts:
            conn.execute('UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ?', (ts, row['id']))
            error_to_raise = GradeAlertError('验证码已过期，请重新获取。', status=400, code='CODE_EXPIRED')
        elif int(row['attempts']) >= int(row['max_attempts']):
            conn.execute('UPDATE grade_alert_verification_codes SET used_at = ? WHERE id = ?', (ts, row['id']))
            error_to_raise = GradeAlertError('验证码错误次数过多，请重新获取。', status=400, code='CODE_EXHAUSTED')
        else:
            expected = _hash_verification_code(username, normalized_email, code)
            if not hmac.compare_digest(expected, str(row['code_hash'] or '')):
                new_attempts = int(row['attempts']) + 1
                exhausted = new_attempts >= int(row['max_attempts'])
                conn.execute(
                    'UPDATE grade_alert_verification_codes SET attempts = ?, '
                    'used_at = CASE WHEN ? THEN ? ELSE used_at END WHERE id = ?',
                    (new_attempts, 1 if exhausted else 0, ts, row['id']),
                )
                msg = '验证码错误次数过多，请重新获取。' if exhausted else '验证码不正确，请核对最后一次申请的验证码。'
                error_to_raise = GradeAlertError(msg, status=400, code='CODE_MISMATCH')
            else:
                verified_id = int(row['id'])
        # 正常退出 with get_db() 自动提交扣次/作废记录

    if error_to_raise is not None:
        raise error_to_raise
    return verified_id


def _consume_code_atomic(conn, code_id, username, ehash, now_ts):
    """消费验证码时强制重验主体（username + email_hash）、实时过期时间与剩余次数。"""
    ts = _now_epoch(now_ts)
    cursor = conn.execute(
        'UPDATE grade_alert_verification_codes SET used_at = ? '
        'WHERE id = ? AND username = ? AND email_hash = ? '
        'AND used_at IS NULL AND expires_at > ? AND attempts < max_attempts',
        (ts, code_id, username, ehash, ts),
    )
    if cursor.rowcount != 1:
        raise GradeAlertError('验证码已失效、过期或已被使用，请重新获取。', status=400, code='CODE_REPLAYED')
    conn.execute(
        'UPDATE grade_alert_verification_codes SET used_at = ? '
        'WHERE username = ? AND email_hash = ? AND used_at IS NULL',
        (ts, username, ehash),
    )


def _schedule_file_mtime_ns(username):
    try:
        return int(os.stat(user_data_file(username, 'schedule.json')).st_mtime_ns)
    except OSError:
        return 0


def sync_user_courses_from_schedule(conn, username, *, config=None, now_ts=None, force=False, expected_version=None):
    """按当前学期及 schedule.json mtime 刷新教学班索引，学期切换或课表变更时自动同步。"""
    cfg = config if config is not None else get_config()
    semester_key = current_semester_key(cfg)
    iso = _now_iso(now_ts)
    sub_row = conn.execute(
        'SELECT schedule_mtime_ns,schedule_semester,state,baseline_ready,version '
        'FROM grade_alert_subscriptions WHERE username=?'
        + _for_update_clause(conn), (username,),
    ).fetchone()
    if not semester_key or not sub_row:
        return 0
    # 调度器在事务外初筛，锁定订阅后复核授权版本与文件；首开建立基线时允许尚未激活。
    if expected_version is not None and (
        sub_row['version'] != expected_version or sub_row['state'] != 'active' or not sub_row['baseline_ready']
        or current_semester_key(get_config(fresh=True)) != semester_key
    ):
        return 0
    current_mtime = _schedule_file_mtime_ns(username)
    if current_mtime == sub_row['schedule_mtime_ns'] and sub_row['schedule_semester']:
        if sub_row['schedule_semester'] != semester_key:
            # 学期已换，课表文件仍是原来的版本，禁止用新学期重标旧课程。
            conn.execute('DELETE FROM grade_alert_courses WHERE username=? AND semester_key<>?', (username,semester_key))
            return 0
        if not force:
            return 0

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
                cname = normalize_course_name(
                    item.get('course_name') or item.get('课程名') or item.get('course') or ''
                )
                if not cno:
                    continue
                ckey = canonical_course_key(cno, cseq, cname)
                courses[ckey] = (cno, cseq, cname)

    # 仅保留当前学期索引，避免旧学期课程污染本学期教学班轮换
    conn.execute(
        'DELETE FROM grade_alert_courses WHERE username = ? AND semester_key != ?',
        (username, semester_key),
    )
    conn.execute('DELETE FROM grade_alert_courses WHERE username = ? AND semester_key = ?', (username, semester_key))
    if courses:
        conn.executemany(
            '''INSERT OR REPLACE INTO grade_alert_courses
               (username, semester_key, course_key, course_no, course_seq, course_name, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            [
                (username, semester_key, ckey, cno, cseq, cname, iso)
                for ckey, (cno, cseq, cname) in courses.items()
            ],
        )
    conn.execute(
        'UPDATE grade_alert_subscriptions SET schedule_mtime_ns=?,schedule_semester=? WHERE username=?',
        (current_mtime, semester_key, username),
    )
    return len(courses)


def refresh_user_schedule_index(username, *, now_ts=None):
    """前台课表更新成功后调用，安全刷新订阅者的教学班索引。"""
    if not username:
        return 0
    try:
        with get_db() as conn:
            if not _table_exists(conn, 'grade_alert_subscriptions'):
                return 0
            sub = conn.execute(
                'SELECT 1 FROM grade_alert_subscriptions WHERE username = ?',
                (username,),
            ).fetchone()
            if not sub:
                return 0
            return sync_user_courses_from_schedule(conn, username, now_ts=now_ts, force=True)
    except Exception as exc:
        _logger.warning('grade_alert_schedule_sync_skipped error=%s', type(exc).__name__)
        return 0


def scoped_score_hash(username, semester, course_key, score_digest):
    """对规范成绩的短摘要做分域 HMAC，也支持旧库无明文迁移。"""
    value = json.dumps(['grade-score-v1', username, semester, course_key, score_digest], ensure_ascii=False)
    return hmac.new(_verification_secret().encode(), value.encode(), hashlib.sha256).hexdigest()


def _published_items(conn, username, snapshot):
    """仅以本人的唯一教学班补齐序号。持久指纹按用户、学期和课程隔离。"""
    classes = {}
    for row in conn.execute("SELECT course_no,course_seq FROM grade_alert_courses "
                            "WHERE username=? AND semester_key=? AND course_seq<>''",
                            (username,snapshot.semester_key)).fetchall():
        classes.setdefault(row['course_no'], set()).add(row['course_seq'])
    published = {}
    for item in snapshot.items:
        if not item.score or item.semester != snapshot.semester_key:
            continue
        options = classes.get(item.course_no, ())
        if not item.course_seq and len(options) == 1:
            seq = next(iter(options))
            item = replace(item, course_seq=seq, course_key=canonical_course_key(item.course_no,seq,item.course_name))
        digest = scoped_score_hash(username, item.semester, item.course_key, score_fingerprint(item.score))
        published.setdefault(item.course_key, replace(item, score_hash=digest))
    return list(published.values())


def _sync_courses_from_items(conn, username, semester_key, items, *, now_iso):
    rows = []
    for item in items:
        if item.course_no and item.course_seq:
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


@_retry_short_transaction
def _acquire_account_relogin_slot(username, stored_password, deadline_seconds):
    """首开与调度进程共用同一账号限额。新绑定的凭据可解除旧密码熔断。"""
    owner = uuid.uuid4().hex
    credential_id = hashlib.sha256(stored_password.encode()).hexdigest()
    with get_db() as conn:
        _lock_account_row(conn, username)
        row = conn.execute('SELECT * FROM grade_alert_login_limits WHERE username=?' + _for_update_clause(conn),
                           (username,)).fetchone()
        ts = _now_epoch()
        if row and row['lease_until'] > ts:
            raise GradeAlertFetchError('transient', '该账号正在重新登录教务系统。')
        attempts, start = 0, ts
        if row and row['credential_id'] == credential_id:
            if row['blocked']:
                raise GradeAlertFetchError(row['blocked'], '教务账号需重新登录绑定。')
            if ts - row['window_start'] < _RELOGIN_WINDOW_SECONDS:
                attempts, start = row['attempts'], row['window_start']
        if attempts >= _RELOGIN_MAX_PER_WINDOW:
            raise GradeAlertFetchError('transient', '该账号近期重登过于频繁，请稍后重试。')
        conn.execute("INSERT OR REPLACE INTO grade_alert_login_limits "
                     "(username,credential_id,window_start,attempts,owner_id,lease_until,blocked) "
                     "VALUES (?,?,?,?,?,?,'')", (username,credential_id,start,attempts+1,owner,ts+deadline_seconds+5))
    return owner


@_retry_short_transaction
def _release_account_relogin_slot(username, owner, blocked):
    with get_db() as conn:
        conn.execute("UPDATE grade_alert_login_limits SET lease_until=0,owner_id='',blocked=? "
                     "WHERE username=? AND owner_id=?", (blocked, username, owner))


def _ensure_background_urp_login(username, stored_password, *, config=None, force_relogin=False, deadline_seconds=25):
    """后台与首开统一登录/探活：探活不确定不删 Cookie、遵守 retry_other_route=False、单账号单飞限流。"""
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

            uncertain = False
            if not force_relogin and user_cookie_exists(username, target_url):
                with _lease_transport_context(target_url, None, cfg):
                    probe = URP_login(target_url, username, stored_password, stored_password=True)
                    try:
                        check_urp_request()
                        if probe.is_logined():
                            _record_session_verified(username, target_url)
                            return target_url
                        uncertain = bool(getattr(probe, 'login_check_uncertain', False))
                    finally:
                        probe.x.close()
                if uncertain:
                    # 探活不确定（网络抖动/超时/5xx）绝不删除已有有效 Cookie，也不盲目重登
                    raise GradeAlertFetchError('transient', '教务会话探活暂不可确认，请稍后重试。')

            try:
                CredentialCipher().decrypt(stored_password)
            except CredentialError as exc:
                raise GradeAlertFetchError('credentials', '已保存的教务密码无法解密，请重新登录绑定。') from exc

            check_urp_request()
            owner = _acquire_account_relogin_slot(username, stored_password, deadline_seconds)
            blocked = ''
            try:
                if not force_relogin and not uncertain:
                    check_urp_request()
                    delete_user_cookies(username, target_url)

                last_err = '暂时无法连接学校教务系统，请稍后重试。'
                for line in candidates:
                    with _lease_transport_context(line, None, cfg):
                        helper = URP_login(line, username, stored_password, stored_password=True)
                        try:
                            check_urp_request()
                            success, message, _ = helper.login()
                        finally:
                            helper.x.close()
                    if success:
                        _record_session_verified(username, line)
                        return line
                    if message == _LOGIN_FAILURE_MESSAGES['credentials']:
                        blocked = 'credentials'
                        raise GradeAlertFetchError(blocked, message)
                    if message == _LOGIN_FAILURE_MESSAGES['locked']:
                        blocked = 'locked'
                        raise GradeAlertFetchError(blocked, message)
                    last_err = str(message or last_err)
                    if not isinstance(message, UpstreamUnavailableMessage):
                        break
                    # 已提交登录表单后严禁切线重放凭据
                    if not getattr(message, 'retry_other_route', False):
                        break
                raise GradeAlertFetchError('transient', last_err)
            finally:
                _release_account_relogin_slot(username, owner, blocked)


def _current_failed_courses(rows, cfg):
    """尚未通过的记录跨学期返回，只有明确的本学期考试日期可用。"""
    return [row for row in rows if isinstance(row, dict)
            and _exam_in_current_semester(row.get('考试时间') or row.get('exam_time'), cfg)]


def _overview_snapshot(query, cfg, target_sem):
    """本学期入口关闭后，分别核对及格成绩的学期和未通过记录的考试日期。"""
    check_urp_request()
    try:
        semesters = query.get_semesters()
    except GradePageError as error:
        # 新生可能连学期锚点都没有。仅采信独立页面带本学期日期的成绩，
        # 若也查不到这些成绩，需核对未通过记录和绩点页，不能将异常页直接视为空。
        if error.page_type != 'missing_semesters' or error.session_expired:
            raise
        check_urp_request()
        records = query.score_failed()
        failed = _current_failed_courses(records['current'], cfg)
        items = normalize_grade_items(failed, semester_key=target_sem, source='failed')
        if any(item.score for item in items):
            return GradeSnapshot(target_sem, target_sem, items, 'overview')
        if records != {'current': [], 'past': []}:
            raise
        check_urp_request()
        gpa = query.score_gpa()
        if gpa.get('学期绩点明细') != [] or any(
            normalize_decimal_text(gpa.get(field)) not in ('', '0')
            for field in ('学分绩点', '学位绩点', '加权学分学位绩点')
        ):
            raise
        return GradeSnapshot(target_sem, '', (), 'unconfirmed')

    terms = {normalize_semester_key(label, cfg, strict=True): label for label in semesters if label}
    label = terms.get(target_sem, '')
    known = [key for key in terms if is_canonical_semester_key(key)]
    if not label and terms and (not known or max(known) > target_sem):
        raise GradeAlertFetchError('transient', '教务系统返回的学期与当前学期不符。')
    passed = []
    if label:
        check_urp_request()
        passed = query.score_by_semester(label)
    check_urp_request()
    failed = _current_failed_courses(query.score_failed()['current'], cfg)
    passed_items = normalize_grade_items(passed, semester_key=target_sem, source='passed')
    merged = {item.course_key: item for item in passed_items if item.score}
    for item in normalize_grade_items(failed, semester_key=target_sem, source='failed'):
        if item.score:
            merged.setdefault(item.course_key, item)
    if not label and not merged:
        return GradeSnapshot(target_sem, '', (), 'unconfirmed')
    return GradeSnapshot(target_sem, label or target_sem, tuple(merged.values()), 'overview')


def fetch_trusted_grade_snapshot(username, stored_password, *, config=None, urp_fetcher=None):
    """拉取可信完整当前学期成绩快照；切源时严格限定当前学期，绝不混入旧学期及历史挂科。"""
    cfg = config if config is not None else get_config()
    if urp_fetcher is not None:
        check_urp_request()
        return urp_fetcher(username, stored_password, cfg)

    target_sem = current_semester_key(cfg)
    if not is_canonical_semester_key(target_sem):
        raise GradeAlertFetchError('transient', '无法识别当前学期')
    with isolate_background_urp_traffic(), use_config_snapshot(cfg):
        for attempt in range(2):
            check_urp_request()
            url = _ensure_background_urp_login(
                username, stored_password, config=cfg, force_relogin=(attempt > 0),
            )
            query = URP_query(url, username)
            try:
                try:
                    check_urp_request()
                    raw_current = query.score_current_semester()
                    items = normalize_grade_items(raw_current, semester_key=target_sem, source='current')
                    return GradeSnapshot(semester_key=target_sem, semester_label=target_sem, items=items, source='current')
                except RuntimeError as exc:
                    if '本学期成绩查询未打开' not in str(exc):
                        raise
                    return _overview_snapshot(query, cfg, target_sem)
            except (URPRequestCancelled, GradeAlertFetchError):
                raise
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
    """开启或安全换绑出成绩邮件提醒（账号版本防并发覆盖 + 错码持久扣次 + 终写复核原设备与会员）。"""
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
    code_str = str(code or '').strip()

    # 预判路径与资格（不持有写锁跨网络）
    with get_db() as conn:
        _begin_write(conn)
        if user and not user.get('temporary') and user.get('username'):
            _lock_account_row(conn, user['username'])
        username, stored_password = _require_eligible_member_user(conn, user)
        existing = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        is_active_with_baseline = bool(
            existing and existing['state'] == 'active' and int(existing['baseline_ready'] or 0) == 1
        )
        same_verified_email = is_active_with_baseline and (existing['email'] == normalized)

    # 需要验证验证码时先独立核验并持久扣次（绝不回滚 attempts！）
    code_id = None
    if (not is_active_with_baseline) or (not same_verified_email) or bool(code_str):
        code_id = _verify_code_or_persist_penalty(username, normalized, code_str, now_ts)

    # Case A: 已开启且有基线 -> 安全换绑或更新隐私偏好
    if is_active_with_baseline:
        ts = _now_epoch(now_ts)
        iso = _now_iso(ts)
        with get_db() as conn:
            _lock_account_row(conn, username)
            _require_eligible_member_user(conn, user)
            current = conn.execute(
                'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
                (username,),
            ).fetchone()
            if not current or current['state'] != 'active' or current['version'] != existing['version'] or not current['baseline_ready']:
                raise GradeAlertError('提醒状态已发生变化，请刷新页面后重试。', status=409, code='CONCURRENT_MODIFICATION')
            email_changed = current['email'] != normalized
            if email_changed and code_id is None:
                raise GradeAlertError('换绑新邮箱必须通过验证码校验。', status=400, code='CODE_REQUIRED')
            if code_id is not None:
                _consume_code_atomic(conn, code_id, username, ehash, now_ts)

            # 在 Python 显式计算退信计数，避免 MySQL SET 从左到右求值坑
            new_bounce_count = 0 if email_changed else int(current['bounce_count'] or 0)
            new_last_bounce = None if email_changed else current['last_bounce_at']
            old_version = int(current['version'] or 1)
            cursor = conn.execute(
                '''UPDATE grade_alert_subscriptions
                   SET email = ?, email_hash = ?, include_scores = ?,
                       consent_version = ?, consent_at = ?,
                       bounce_count = ?, last_bounce_at = ?,
                       pause_reason = '', status_message = '',
                       version = version + 1, updated_at = ?
                   WHERE username = ? AND version = ?''',
                (
                    normalized, ehash, 1 if include_scores else 0,
                    CONSENT_VERSION, iso,
                    new_bounce_count, new_last_bounce,
                    iso, username, old_version,
                ),
            )
            if cursor.rowcount != 1:
                raise GradeAlertError('提醒状态已并发变化，请刷新重试。', status=409, code='CONCURRENT_MODIFICATION')
            # 已入队的数据属于旧邮箱和旧授权，禁止在交接时改写收件人。
            conn.execute(
                "UPDATE grade_alert_deliveries SET status='cancelled', payload_json='{}', updated_at=? "
                "WHERE username=? AND (status IN ('pending','retry') OR (status='sending' AND handoff_stage='claimed'))",
                (iso, username),
            )
            if email_changed and _table_exists(conn, 'grade_alert_unsubscribe_tokens'):
                conn.execute(
                    'UPDATE grade_alert_unsubscribe_tokens SET used_at = ? WHERE username = ? AND used_at IS NULL',
                    (ts, username),
                )
            if not include_scores:
                conn.execute("UPDATE grade_alert_deliveries SET payload_json='{}' WHERE username=? AND status NOT IN ('pending','retry','sending')", (username,))
                conn.execute("UPDATE grade_alert_baselines SET score = '' WHERE username = ?", (username,))
            sync_user_courses_from_schedule(conn, username, now_ts=ts)
        msg = '提醒偏好已更新。' if not email_changed else f'已换绑提醒邮箱为 {mask_email(normalized)}。'
        return {'ok': True, 'message': msg}

    # Case B: 首开或非 active 重开 -> 先在 DB 占位并推进版本号，防止慢查期间被并发关闭/换绑/解绑后覆盖
    ts_start = _now_epoch(now_ts)
    iso_start = _now_iso(ts_start)
    with get_db() as conn:
        _lock_account_row(conn, username)
        _, stored_password = _require_eligible_member_user(conn, user)
        row = conn.execute(
            'SELECT state, version FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        if (row['version'] if row else None) != (existing['version'] if existing else None):
            raise GradeAlertError('提醒状态已变化，请刷新重试。', status=409, code='CONCURRENT_MODIFICATION')
        if row is None:
            conn.execute(
                '''INSERT INTO grade_alert_subscriptions
                   (username, state, email, email_hash, include_scores, consent_version, consent_at,
                    baseline_ready, baseline_semester, baseline_source, baseline_updated_at, schedule_mtime_ns,
                    last_checked_at, last_notified_at, last_sentinel_at, next_check_after, pause_reason,
                    status_message, bounce_count, last_bounce_at, version, created_at, updated_at)
                   VALUES (?, 'off', '', '', 0, '', NULL, 0, '', '', NULL, 0,
                           NULL, NULL, NULL, NULL, '', '', 0, NULL, 1, ?, ?)''',
                (username, iso_start, iso_start),
            )
            reserved_version = 1
        else:
            if row['state'] == 'active':
                raise GradeAlertError('提醒状态已发生变化，请刷新页面后重试。', status=409, code='CONCURRENT_MODIFICATION')
            reserved_version = int(row['version'] or 1) + 1
            conn.execute(
                'UPDATE grade_alert_subscriptions SET version = ?, updated_at = ? WHERE username = ?',
                (reserved_version, iso_start, username),
            )

    # 释放数据库连接后访问 URP 拉取可信完整当前学期基线
    cfg = get_config()
    def still_reserved():
        if not is_grade_alert_service_available(smtp_config) or current_semester_key(get_config(fresh=True)) != current_semester_key(cfg):
            return False
        with get_db() as conn:
            _lock_account_row(conn, username)
            row = conn.execute('SELECT version FROM grade_alert_subscriptions WHERE username=?'
                               + _for_update_clause(conn), (username,)).fetchone()
            if not row or row['version'] != reserved_version:
                return False
            try:
                return _require_eligible_member_user(conn, user)[1] == stored_password
            except GradeAlertError:
                return False

    try:
        with guard_urp_requests(still_reserved):
            snapshot = fetch_trusted_grade_snapshot(username, stored_password, config=cfg, urp_fetcher=urp_fetcher)
            check_urp_request()
    except URPRequestCancelled as exc:
        raise GradeAlertError('开启过程中授权或账号已变化，请刷新后重试。', status=409, code='CONCURRENT_MODIFICATION') from exc
    except GradeAlertFetchError as exc:
        _logger.warning('grade_alert_baseline_failed kind=%s', exc.kind)
        if exc.kind in ('credentials', 'locked'):
            raise GradeAlertError(f'无法建立成绩基线（{exc}），提醒未开启，请重新验证教务账号。', status=409, code='URP_RELOGIN_REQUIRED') from exc
        if exc.kind == 'evaluation_required':
            raise GradeAlertError(f'无法建立成绩基线（{exc}），提醒未开启。', status=409, code='EVALUATION_REQUIRED') from exc
        if exc.kind == 'access_denied':
            raise GradeAlertError(f'无法建立成绩基线（{exc}），提醒未开启。', status=403, code='GRADE_ACCESS_DENIED') from exc
        reason = str(exc).rstrip('。')
        raise GradeAlertError(f'提醒未开启。{reason}。验证码有效期内可直接重试。', status=503, code='BASELINE_UNAVAILABLE') from exc

    if ((snapshot.source == 'unconfirmed' and not snapshot.waiting_for_term)
            or not is_canonical_semester_key(snapshot.semester_key)
            or snapshot.semester_key != current_semester_key()):
        raise GradeAlertError('无法识别当前学期，提醒未开启，请稍后重试。', status=503, code='BASELINE_UNAVAILABLE')

    # 终写：加锁复核原设备绑定、持久绑定、会员有效性、账号版本未被并发修改，并原子消费验证码！
    ts_end = _now_epoch(now_ts)
    iso_end = _now_iso(ts_end)
    with get_db() as conn:
        _lock_account_row(conn, username)
        _, latest_password = _require_eligible_member_user(conn, user, check_origin_device=True)
        if latest_password != stored_password:
            raise GradeAlertError('账号凭据已变化，请刷新后重试。', status=409, code='CONCURRENT_MODIFICATION')
        row = conn.execute(
            'SELECT state, version FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        if not row or int(row['version'] or 0) != reserved_version:
            raise GradeAlertError('开启过程中账号提醒状态已变化，本次操作已取消，请刷新核对。', status=409, code='CONCURRENT_MODIFICATION')

        _consume_code_atomic(conn, code_id, username, ehash, now_ts)

        # 写入基线：过滤掉空占位成绩；隐藏分数时不持久化明文 score
        sync_user_courses_from_schedule(conn, username, config=cfg, now_ts=ts_end, force=True)
        published_items = _published_items(conn, username, snapshot)
        # 重开时合并当前结果，保留暂时缺失的课程，防止改分后重复通知。
        if existing and not include_scores:
            conn.execute("UPDATE grade_alert_baselines SET score='' WHERE username=? AND score<>''", (username,))
        if published_items:
            conn.executemany(
                '''INSERT OR REPLACE INTO grade_alert_baselines
                   (username, semester, course_key, course_no, course_seq, course_name,
                    credit, score, score_hash, source, first_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                [
                    (
                        username, item.semester, item.course_key, item.course_no, item.course_seq,
                        item.course_name, item.credit, (item.score if include_scores else ''),
                        item.score_hash, item.source, iso_end, iso_end,
                    )
                    for item in published_items
                ],
            )
            conn.executemany(
                '''INSERT OR IGNORE INTO grade_alert_notified_items
                   (username, semester, course_key, score_hash, delivery_id, created_at)
                   VALUES (?, ?, ?, ?, 0, ?)''',
                [
                    (username, item.semester, item.course_key, item.score_hash, iso_end)
                    for item in published_items
                ],
            )

        cursor = conn.execute(
            '''UPDATE grade_alert_subscriptions
               SET state = 'active', email = ?, email_hash = ?, include_scores = ?,
                   consent_version = ?, consent_at = ?,
                   baseline_ready = 1, baseline_semester = ?, baseline_source = ?,
                   baseline_updated_at = ?, last_checked_at = ?,
                   next_check_after = NULL, pause_reason = '', status_message = '',
                   bounce_count = 0, last_bounce_at = NULL,
                   version = version + 1, updated_at = ?
               WHERE username = ? AND version = ?''',
            (
                normalized, ehash, 1 if include_scores else 0, CONSENT_VERSION, iso_end,
                snapshot.semester_key, snapshot.source, iso_end, iso_end,
                iso_end, username, reserved_version,
            ),
        )
        if cursor.rowcount != 1:
            raise GradeAlertError('开启过程中提醒状态已变化，请刷新核对。', status=409, code='CONCURRENT_MODIFICATION')

        _sync_courses_from_items(conn, username, snapshot.semester_key, published_items, now_iso=iso_end)

    if not published_items:
        return {'ok': True, 'message': '出分提醒已开启。查到本学期首门成绩后，我们会发邮件通知你。'}
    return {'ok': True, 'message': f'出分提醒已开启。已公布的 {len(published_items)} 门成绩不会重复通知。'}


@_retry_short_transaction
def disable_grade_alert(user, *, now_ts=None):
    """主动关闭出成绩提醒，与 SMTP 交接串行、递增版本号并取消待发队列。"""
    if not user or user.get('temporary'):
        raise GradeAlertError('请先绑定教务账号。', status=403, code='PERSISTENT_BINDING_REQUIRED')
    username = user['username']
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _lock_account_row(conn, username)
        sub = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        if not _origin_device_still_bound(conn, user):
            raise GradeAlertError('当前设备已解绑。', status=403, code='PERSISTENT_BINDING_REQUIRED')
        if not sub:
            conn.execute("INSERT INTO grade_alert_subscriptions (username,state,pause_reason,created_at,updated_at) "
                         "VALUES (?,'off','user_disabled',?,?)", (username, iso, iso))
        else:
            conn.execute(
                "UPDATE grade_alert_subscriptions SET state = 'off', pause_reason = 'user_disabled', "
                "status_message = ?, version = version + 1, updated_at = ? WHERE username = ?",
                (_DEFAULT_STATE_MESSAGES['off'], iso, username),
            )
        _cancel_user_pending_work(conn, username, reason='user_disabled', now_iso=iso, now_ts=ts)
    return {'ok': True, 'message': '已关闭出成绩邮件提醒。'}


def issue_unsubscribe_token(conn, username, target_email_hash, sub_version, *, now_ts=None):
    """签发不透明随机退订标识，数据库仅存 SHA-256 哈希。"""
    ts = _now_epoch(now_ts)
    token = generate_opaque_unsubscribe_token()
    thash = unsubscribe_token_hash(token)
    conn.execute(
        '''INSERT INTO grade_alert_unsubscribe_tokens
           (token_hash, username, email_hash, subscription_version, expires_at, used_at, created_at)
           VALUES (?, ?, ?, ?, ?, NULL, ?)''',
        (thash, username, target_email_hash, int(sub_version), ts + UNSUBSCRIBE_TOKEN_TTL_SECONDS, ts),
    )
    return token


def lookup_unsubscribe_token(token, *, now_ts=None):
    """只读校验不透明退订标识，用于 GET 确认页。"""
    thash = unsubscribe_token_hash(token)
    if not thash:
        return None
    ts = _now_epoch(now_ts)
    with get_db() as conn:
        row = conn.execute(
            'SELECT * FROM grade_alert_unsubscribe_tokens WHERE token_hash = ?',
            (thash,),
        ).fetchone()
        if not row or row['used_at'] is not None or int(row['expires_at']) <= ts:
            return None
        sub = conn.execute(
            'SELECT state, email_hash, version FROM grade_alert_subscriptions WHERE username = ?',
            (row['username'],),
        ).fetchone()
        if not sub or sub['version'] != row['subscription_version'] or sub['email_hash'] != row['email_hash']:
            return None
        return dict(row)


@_retry_short_transaction
def unsubscribe_by_token(token, *, now_ts=None):
    """通过不透明随机退订标识一键退订；条件更新防止旧邮箱令牌影响换绑后的新订阅。"""
    thash = unsubscribe_token_hash(token)
    if not thash:
        return False, '退订链接无效或已过期，请登录教务助手在成绩页关闭提醒。'
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)

    with get_db() as conn:
        row = conn.execute(
            'SELECT username, email_hash, expires_at, used_at FROM grade_alert_unsubscribe_tokens WHERE token_hash = ?',
            (thash,),
        ).fetchone()
    if not row or row['used_at'] is not None or int(row['expires_at']) <= ts:
        return False, '退订链接无效或已过期，请登录教务助手在成绩页关闭提醒。'

    username = row['username']
    token_ehash = row['email_hash']
    with get_db() as conn:
        _lock_account_row(conn, username)
        trow = conn.execute(
            'SELECT * FROM grade_alert_unsubscribe_tokens WHERE token_hash = ?' + _for_update_clause(conn),
            (thash,),
        ).fetchone()
        ts = _now_epoch(now_ts)
        if not trow or trow['used_at'] is not None or int(trow['expires_at']) <= ts:
            return False, '退订链接无效或已过期，请登录教务助手在成绩页关闭提醒。'
        sub = conn.execute(
            'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        if not sub or sub['state'] == 'off':
            conn.execute('UPDATE grade_alert_unsubscribe_tokens SET used_at = ? WHERE token_hash = ?', (ts, thash))
            return True, '该账号的出成绩邮件提醒已处于关闭状态。'
        if sub['version'] != trow['subscription_version'] or sub['email_hash'] != token_ehash:
            return False, '您已换绑新邮箱，旧邮件的退订链接已失效。'
        old_version = int(sub['version'] or 1)
        cursor = conn.execute(
            "UPDATE grade_alert_subscriptions SET state = 'off', pause_reason = 'user_unsubscribed', "
            "status_message = '您已通过邮件链接退订出成绩提醒。', version = version + 1, updated_at = ? "
            'WHERE username = ? AND email_hash = ? AND version = ?',
            (iso, username, token_ehash, old_version),
        )
        if cursor.rowcount != 1:
            return False, '订阅状态已变化，请刷新页面核对。'
        conn.execute('UPDATE grade_alert_unsubscribe_tokens SET used_at = ? WHERE token_hash = ?', (ts, thash))
        _cancel_user_pending_work(conn, username, reason='user_unsubscribed', now_iso=iso, now_ts=ts)
    return True, '已成功退订出成绩邮件提醒，系统不再发送通知。'


def equivalent_course_keys(row):
    keys = {row['course_key'], canonical_course_key('', '', row['course_name'], row['credit'])}
    if row['course_no']:
        keys.add(canonical_course_key(row['course_no'], '', ''))
    return keys


def _find_equivalent_baseline(existing_rows, item):
    """跨源校准基线：匹配同 course_key，或一方缺课序号时的同 course_no，或一方缺课号时的同规范课程名+学分。"""
    for row in existing_rows:
        if row['course_key'] == item.course_key:
            return row
    if item.course_no:
        for row in existing_rows:
            if row['course_no'] == item.course_no and (not row['course_seq'] or not item.course_seq):
                return row
    for row in existing_rows:
        if (not row['course_no'] or not item.course_no) and (
            normalize_course_name(row['course_name']) == item.course_name
            and normalize_credit(row['credit']) == item.credit
        ):
            return row
    return None


def diff_snapshot_and_queue_delivery(
    conn,
    username,
    snapshot,
    *,
    now_ts=None,
    foreground=False,
    expected_version=None,
):
    """将本人快照与基线比对（过滤空占位、未知学期不发、跨源校准基线、去重合并入队）。"""
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    sub = conn.execute(
        'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
        (username,),
    ).fetchone()
    if not sub or sub['state'] != 'active' or int(sub['baseline_ready'] or 0) != 1:
        return [], None
    sub_version = int(sub['version'] or 1)
    if expected_version is not None and sub_version != int(expected_version):
        return [], None

    # 未知/非规范学期绝不发送通知
    if (snapshot.source == 'unconfirmed' or not is_canonical_semester_key(snapshot.semester_key)
            or snapshot.semester_key != current_semester_key()):
        _logger.warning('grade_alert_unknown_semester_skipped')
        return [], None

    include_scores = bool(sub['include_scores'])
    existing_rows = list(conn.execute(
        'SELECT * FROM grade_alert_baselines WHERE username = ? AND semester = ?',
        (username, snapshot.semester_key),
    ).fetchall())
    # 前台和后台共享课程去重。只有后台完整快照才能更新检查时间和查分来源。
    # 提前开通且尚无成绩时，首次看到的成绩就是需要通知的成绩。
    calibrate = sub['baseline_semester'] != snapshot.semester_key or (
        not foreground and bool(existing_rows) and sub['baseline_source'] != 'unconfirmed'
        and sub['baseline_source'] != snapshot.source
    )

    # 过滤空占位成绩（'' / '--' / '暂未公布' 等），仅对已公布真实成绩做新增判定与基线更新
    published_items = _published_items(conn, username, snapshot)

    detected = []
    for item in published_items:
        prev = _find_equivalent_baseline(existing_rows, item)
        stored_score = item.score if include_scores else ''
        if prev is None:
            detected.append(item)
            conn.execute(
                '''INSERT OR REPLACE INTO grade_alert_baselines
                   (username, semester, course_key, course_no, course_seq, course_name,
                    credit, score, score_hash, source, first_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    username, item.semester, item.course_key, item.course_no, item.course_seq,
                    item.course_name, item.credit, stored_score, item.score_hash, item.source, iso, iso,
                ),
            )
            existing_rows.append({
                'course_key': item.course_key,
                'course_no': item.course_no,
                'course_seq': item.course_seq,
                'course_name': item.course_name,
                'credit': item.credit,
                'score_hash': item.score_hash,
            })
        else:
            # 若跨源键发生变化但分数指纹一致：校准基线标识而不重复告警
            if prev['course_key'] != item.course_key and item.course_no and (not prev['course_no'] or (item.course_seq and not prev['course_seq'])):
                conn.execute(
                    'DELETE FROM grade_alert_baselines WHERE username = ? AND semester = ? AND course_key = ?',
                    (username, snapshot.semester_key, prev['course_key']),
                )
                conn.execute(
                    '''INSERT OR REPLACE INTO grade_alert_baselines
                       (username, semester, course_key, course_no, course_seq, course_name,
                        credit, score, score_hash, source, first_seen_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (
                        username, item.semester, item.course_key, item.course_no, item.course_seq,
                        item.course_name, item.credit, stored_score, item.score_hash, item.source, iso, iso,
                    ),
                )
            elif prev['score_hash'] != item.score_hash:
                conn.execute(
                    '''UPDATE grade_alert_baselines
                       SET course_no = CASE WHEN ? != '' THEN ? ELSE course_no END,
                           course_seq = CASE WHEN ? != '' THEN ? ELSE course_seq END,
                           course_name = ?, credit = ?, score = ?, score_hash = ?, source = ?, updated_at = ?
                       WHERE username = ? AND semester = ? AND course_key = ?''',
                    (
                        item.course_no, item.course_no, item.course_seq, item.course_seq,
                        item.course_name, item.credit, stored_score, item.score_hash, item.source, iso,
                        username, item.semester, prev['course_key'],
                    ),
                )
            # 已发布课程仅更新基线，改分或旧摘要校准不触发通知。

    _sync_courses_from_items(conn, username, snapshot.semester_key, published_items, now_iso=iso)
    if not foreground:
        conn.execute(
            'UPDATE grade_alert_subscriptions SET last_checked_at=?, baseline_semester=?, '
            'baseline_source=?, baseline_updated_at=?, updated_at=? WHERE username=? AND version=?',
            (iso, snapshot.semester_key, snapshot.source, iso, iso, username, sub_version),
        )

    if calibrate:
        for item in detected:
            conn.execute(
                'INSERT OR IGNORE INTO grade_alert_notified_items '
                '(username, semester, course_key, score_hash, delivery_id, created_at) VALUES (?, ?, ?, ?, 0, ?)',
                (username, item.semester, item.course_key, item.score_hash, iso),
            )
        return [], None
    if not detected:
        return [], None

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

    # 隐藏分数时不将明文分数/学分写入 payload_json
    payload = json.dumps(
        {
            'semester_label': snapshot.semester_label,
            'items': [item.to_payload(include_scores=include_scores) for item in claimed],
        },
        ensure_ascii=False,
    )
    delivery_uid = uuid.uuid4().hex
    cursor = conn.execute(
        '''INSERT INTO grade_alert_deliveries
           (delivery_uid, username, subscription_version, email, include_scores, payload_json,
            status, handoff_stage, sending_owner, sending_lease_until,
            attempts, max_attempts, next_retry_at, last_error, bounce_type, reconciliation_note,
            created_at, sent_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'pending', '', '', NULL, 0, ?, ?, '', '', '', ?, NULL, ?)''',
        (
            delivery_uid, username, sub_version, sub['email'], 1 if include_scores else 0, payload,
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
    """当哨兵、个人保底、定向复查或主动查分发现新出分时，为同教学班或同 7 位班号前缀的活跃订阅者排队定向复查。"""
    if not detected_items or not is_canonical_semester_key(semester_key):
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

    course_rows = conn.execute(
        'SELECT username, course_no, course_seq FROM grade_alert_courses WHERE semester_key = ?',
        (semester_key,),
    ).fetchall()
    users_with_courses = {row['username'] for row in course_rows if row['course_seq']}
    by_teaching_class = {}
    for row in course_rows:
        if row['username'] in active_users and row['course_no']:
            key = (row['course_no'], row['course_seq'])
            by_teaching_class.setdefault(key, set()).add(row['username'])

    for item in detected_items:
        if not item.score:
            continue
        targets = set()
        if item.course_no and item.course_seq:
            group_key = f'tc:{semester_key}:{item.course_no}:{item.course_seq}'
            targets.update(by_teaching_class.get((item.course_no,item.course_seq), set()))
        else:
            group_key = src_prefix or f'course:{semester_key}:{item.course_key}'

        if src_prefix:
            # 仅缺序号的一侧可回退同前缀，已知不同教学班绝不跨班。
            fallback = active_users - users_with_courses
            if item.course_no:
                known = {u for (number, seq), members in by_teaching_class.items()
                         if number == item.course_no and seq for u in members}
                fallback |= by_teaching_class.get((item.course_no, ''), set()) - known
                if not item.course_seq:
                    for (number, _), members in by_teaching_class.items():
                        if number == item.course_no:
                            fallback = fallback | members
            targets.update(u for u in fallback if verified_class_group(u) == src_prefix)

        if not targets:
            continue
        # 按主键前缀分批读取候选人的基线，兼容 SQLite 参数上限。隐藏分数时仍按非空摘要判断。
        candidates = sorted(targets)
        batch_size = 400
        for start in range(0, len(candidates), batch_size):
            batch = candidates[start:start + batch_size]
            placeholders = ','.join('?' for _ in batch)
            rows = conn.execute(
                "SELECT username,course_key,course_no,course_seq,course_name,credit FROM grade_alert_baselines "
                f"WHERE username IN ({placeholders}) AND semester=? AND score_hash != ''",
                (*batch, semester_key),
            ).fetchall()
            # MySQL 排序规则可能忽略大小写，沿用原集合的精确账号比较。
            for row in rows:
                if row['username'] in targets and _find_equivalent_baseline([row], item):
                    targets.discard(row['username'])

        for target_user in candidates:
            if target_user not in targets:
                continue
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


def record_active_grade_observation(username, raw_items, *, semester='', source='current', failed_items=(), now_ts=None):
    """复用活跃订阅者在前台主动查分得到的实时结果，更新基线并触发同教学班免费哨兵扇出。"""
    if not username or raw_items is None or not is_grade_alert_service_available():
        return {'observed': False, 'new_count': 0, 'fanout': 0}
    try:
        cfg = get_config()
        target = current_semester_key(cfg)
        sem_key = normalize_semester_key(semester, cfg, strict=bool(semester) or source != 'current')
        if source == 'overview':
            failed = _current_failed_courses(failed_items, cfg)
            if sem_key != target and failed:
                # 及格总览可能仍指向上学期，不能把其中的课程当成本学期成绩。
                raw_items, semester, sem_key = [], target, target
            raw_items = list(raw_items) + failed
        if not is_canonical_semester_key(sem_key) or sem_key != target:
            return {'observed': False, 'new_count': 0, 'fanout': 0}
        items = normalize_grade_items(raw_items, semester_key=sem_key, source=source)
        snapshot = GradeSnapshot(
            semester_key=sem_key,
            semester_label=semester or sem_key,
            items=items,
            source=source,
        )
        ts = _now_epoch(now_ts)
        return _record_observation(username, snapshot, ts)
    except Exception as exc:
        message = str(exc).lower()
        if not any(marker in message for marker in ('no such table', "doesn't exist", 'does not exist')):
            _logger.warning('grade_alert_active_observation_skipped error=%s', type(exc).__name__)
        return {'observed': False, 'new_count': 0, 'fanout': 0}


@_retry_short_transaction
def _record_observation(username, snapshot, ts):
    sem_key = snapshot.semester_key
    with get_db() as conn:
        _lock_account_row(conn, username)
        sub = conn.execute(
            'SELECT state, baseline_ready FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
            (username,),
        ).fetchone()
        if not sub or sub['state'] != 'active' or int(sub['baseline_ready'] or 0) != 1:
            return {'observed': False, 'new_count': 0, 'fanout': 0}
        if not has_persistent_binding(conn, username, locking=True)[0] or not check_grade_alert_membership(conn, username)[0]:
            return {'observed': False, 'new_count': 0, 'fanout': 0}
        detected, _ = diff_snapshot_and_queue_delivery(
            conn, username, snapshot, now_ts=ts, foreground=True,
        )
        fanout = enqueue_fanout_for_detected(conn, username, sem_key, detected, now_ts=ts)
        return {'observed': True, 'new_count': len(detected), 'fanout': fanout}


def _scrub_payload_scores(payload_json):
    """投递终态后清理 payload_json 中的明文分数与学分，避免长期留存。"""
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return '{}'
    if not isinstance(data, dict):
        return '{}'
    items = data.get('items')
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                item.pop('score', None)
                item.pop('credit', None)
    return json.dumps(data, ensure_ascii=False)


def recover_stale_sending_deliveries(*, now_ts=None, lease_verifier=None):
    """恢复租期已过期的 sending 投递：未交接安全重入 retry，SMTP 已交接结果未知标为 unknown_outcome 绝不盲发。"""
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    reclaimed = 0
    unknown = 0
    with get_db() as conn:
        _begin_write(conn)
        if lease_verifier:
            lease_verifier(conn)
        rows = conn.execute(
            "SELECT id, handoff_stage FROM grade_alert_deliveries "
            "WHERE status = 'sending' AND (sending_lease_until IS NULL OR sending_lease_until <= ?)"
            + _for_update_clause(conn),
            (ts,),
        ).fetchall()
        for row in rows:
            did = int(row['id'])
            stage = str(row['handoff_stage'] or '')
            if stage != 'claimed':
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'unknown_outcome', "
                    "reconciliation_note = 'worker_crashed_during_smtp_handoff', "
                    "sending_lease_until = NULL, updated_at = ? WHERE id = ? AND status = 'sending'",
                    (iso, did),
                )
                unknown += 1
            else:
                conn.execute(
                    "UPDATE grade_alert_deliveries SET status = 'retry', handoff_stage = '', "
                    "sending_owner = '', sending_lease_until = NULL, next_retry_at = ?, "
                    "reconciliation_note = 'recovered_before_smtp_handoff', updated_at = ? "
                    "WHERE id = ? AND status = 'sending'",
                    (ts, iso, did),
                )
                reclaimed += 1
    return {'reclaimed': reclaimed, 'unknown_outcome': unknown}


def reconcile_unknown_delivery(delivery_id, *, outcome, note='', now_ts=None):
    """对 unknown_outcome 投递进行人工或外部回执对账（confirmed_sent / confirmed_unsent / abandoned）。"""
    if outcome not in ('confirmed_sent', 'confirmed_unsent', 'abandoned'):
        raise ValueError('无效对账结果，仅支持 confirmed_sent / confirmed_unsent / abandoned')
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _begin_write(conn)
        row = conn.execute(
            'SELECT * FROM grade_alert_deliveries WHERE id = ?' + _for_update_clause(conn),
            (delivery_id,),
        ).fetchone()
        if not row or row['status'] != 'unknown_outcome':
            return False
        if outcome == 'confirmed_sent':
            scrubbed = _scrub_payload_scores(row['payload_json'])
            conn.execute(
                "UPDATE grade_alert_deliveries SET status = 'sent', sent_at = ?, payload_json = ?, "
                "reconciliation_note = ?, updated_at = ? WHERE id = ?",
                (iso, scrubbed, (note or 'reconciled_sent')[:255], iso, delivery_id),
            )
        elif outcome == 'confirmed_unsent' and row['payload_json'] != '{}':
            conn.execute(
                "UPDATE grade_alert_deliveries SET status = 'retry', handoff_stage = '', "
                "sending_owner = '', sending_lease_until = NULL, next_retry_at = ?, "
                "reconciliation_note = ?, updated_at = ? WHERE id = ?",
                (ts, (note or 'reconciled_unsent')[:255], iso, delivery_id),
            )
        else:
            if outcome == 'confirmed_unsent':
                raise ValueError('投递内容已按保留策略清除，无法重发')
            scrubbed = _scrub_payload_scores(row['payload_json'])
            conn.execute(
                "UPDATE grade_alert_deliveries SET status = 'failed', payload_json = ?, "
                "reconciliation_note = ?, updated_at = ? WHERE id = ?",
                (scrubbed, (note or 'reconciled_abandoned')[:255], iso, delivery_id),
            )
        return True


def _delivery_authorized(conn, row, now_ts):
    username = row['username']
    sub = conn.execute('SELECT * FROM grade_alert_subscriptions WHERE username=?' + _for_update_clause(conn),
                       (username,)).fetchone()
    try:
        items = json.loads(row['payload_json'])['items']
        term = current_semester_key(get_config(fresh=True))
        if not term or not items or any(item.get('semester') != term for item in items):
            return False
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    if (not sub or sub['state'] != 'active' or not sub['email'] or sub['email'] != row['email']
            or sub['include_scores'] != row['include_scores'] or sub['version'] != row['subscription_version']
            or sub['email_hash'] != email_hash(row['email'])):
        return False
    if not has_persistent_binding(conn, username, locking=True)[0]:
        state, reason = 'unbound', 'account_unbound'
    elif not check_grade_alert_membership(conn, username)[0]:
        state, reason = 'expired', 'membership_expired'
    else:
        return True
    ts = _now_epoch(now_ts)
    conn.execute('UPDATE grade_alert_subscriptions SET version=version+1,state=?,pause_reason=?,status_message=?,'
                 'updated_at=? WHERE username=?', (state, reason, _DEFAULT_STATE_MESSAGES[state], _now_iso(ts), username))
    _cancel_user_pending_work(conn, username, reason=reason, now_iso=_now_iso(ts), now_ts=ts)
    return False


def _finish_delivery(conn, row, error, stats, now_ts):
    """按原授权版本接收结果。结果提交失败时保留 dispatched，等待对账。"""
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    status, bounce, retry_at, note = 'sent', '', None, ''
    identity = (row['username'], row['subscription_version'], email_hash(row['email']))
    if error is None:
        conn.execute("UPDATE grade_alert_subscriptions SET last_notified_at=?,bounce_count=0,updated_at=? "
                     "WHERE username=? AND version=? AND email_hash=? AND state='active'", (iso, iso, *identity))
        stats['sent'] += 1
    elif isinstance(error, MailOutcomeUnknown):
        status, note = 'unknown_outcome', 'smtp_response_unknown'
        stats['unknown_outcome'] += 1
    else:
        hard = isinstance(error, MailPermanentError)
        recipient = hard or isinstance(error, MailSoftBounceError)
        bounce = 'hard' if hard else 'soft' if recipient else 'system'
        if not _delivery_authorized(conn, row, now_ts):
            status = 'cancelled'
            stats['cancelled'] += 1
        elif not hard and row['attempts'] < row['max_attempts']:
            status = 'retry'
            retry_at = ts + DELIVERY_RETRY_BACKOFFS[min(row['attempts'] - 1, len(DELIVERY_RETRY_BACKOFFS)-1)]
            stats['retried'] += 1
        elif not recipient:
            status = 'failed'
            stats['system_failed'] += 1
        else:
            status = 'bounced'
            stats['bounced'] += 1
            conn.execute("UPDATE grade_alert_subscriptions SET bounce_count=bounce_count+1,last_bounce_at=?,updated_at=? "
                         "WHERE username=? AND version=? AND email_hash=? AND state='active'", (iso, iso, *identity))
            msg = '收件邮箱硬退信，提醒已自动暂停。' if hard else '收件邮箱多次软退信，提醒已自动暂停。'
            paused = conn.execute(
                "UPDATE grade_alert_subscriptions SET state='paused',version=version+1,pause_reason='email_bounced',"
                "status_message=? WHERE username=? AND version=? AND email_hash=? AND state='active' AND bounce_count>=?",
                (msg, *identity, 1 if hard else SOFT_BOUNCE_PAUSE_THRESHOLD))
            if paused.rowcount:
                _cancel_user_pending_work(conn, row['username'], reason='email_bounced', now_iso=iso, now_ts=ts)
    payload = row['payload_json'] if status in ('retry', 'unknown_outcome') else _scrub_payload_scores(row['payload_json'])
    conn.execute("UPDATE grade_alert_deliveries SET status=?,bounce_type=?,sending_owner='',sending_lease_until=NULL,"
                 "handoff_stage='',sent_at=?,payload_json=?,last_error=?,next_retry_at=?,reconciliation_note=?,updated_at=? "
                 "WHERE id=? AND status='sending' AND sending_owner=?",
                 (status, bounce, iso if status=='sent' else None, payload, type(error).__name__ if error else '',
                  retry_at, note, iso, row['id'], row['sending_owner']))


def deliver_pending_emails(*, limit=20, mail_transport=None, smtp_config=None, now_ts=None,
                           owner_id='deliverer', lease_verifier=None):
    stats = dict(sent=0, retried=0, bounced=0, system_failed=0, cancelled=0, unknown_outcome=0)
    if not is_grade_alert_service_available(smtp_config):
        return stats
    server_url = _public_site_url()
    stats['recovered'] = recover_stale_sending_deliveries(now_ts=now_ts, lease_verifier=lease_verifier)
    with get_db() as conn:
        due = conn.execute("SELECT id,username FROM grade_alert_deliveries WHERE status IN ('pending','retry') "
                           "AND (next_retry_at IS NULL OR next_retry_at<=?) ORDER BY id LIMIT ?",
                           (_now_epoch(now_ts), max(1, int(limit)))).fetchall()
    for candidate in due:
        did, username = candidate['id'], candidate['username']
        owner = f'{owner_id[:90]}:{uuid.uuid4().hex}'
        with get_db() as conn:
            _begin_write(conn)
            if lease_verifier:
                lease_verifier(conn)
            _lock_account_row(conn, username)
            row = conn.execute('SELECT * FROM grade_alert_deliveries WHERE id=?' + _for_update_clause(conn),
                               (did,)).fetchone()
            ts = _now_epoch(now_ts)
            if not row or row['status'] not in ('pending','retry') or (row['next_retry_at'] or 0) > ts:
                continue
            if not _delivery_authorized(conn, row, now_ts):
                conn.execute("UPDATE grade_alert_deliveries SET status='cancelled',payload_json='{}',updated_at=? WHERE id=?",
                             (_now_iso(ts), did))
                stats['cancelled'] += 1
                continue
            uid = row['delivery_uid'] or uuid.uuid4().hex
            token = issue_unsubscribe_token(conn, username, email_hash(row['email']), row['subscription_version'], now_ts=ts)
            conn.execute("UPDATE grade_alert_deliveries SET delivery_uid=?,status='sending',handoff_stage='claimed',"
                         "sending_owner=?,sending_lease_until=?,updated_at=? WHERE id=?",
                         (uid, owner, ts+SENDING_LEASE_SECONDS, _now_iso(ts), did))

        mail = build_grade_alert_email(row['email'], new_items=json.loads(row['payload_json'])['items'],
            include_scores=bool(row['include_scores']), unsubscribe_url=build_unsubscribe_url(server_url, token),
            site_url=server_url, delivery_uid=uid, config=smtp_config)
        @_retry_short_transaction
        def commit_handoff():
            # 与撤权共用账号锁。提交成功即不可撤回，不在数据库事务中连接、收发或退出 SMTP。
            with get_db() as conn:
                _begin_write(conn)
                if lease_verifier:
                    lease_verifier(conn)
                _lock_account_row(conn, username)
                current = conn.execute(
                    "SELECT * FROM grade_alert_deliveries WHERE id=? AND status='sending' "
                    "AND handoff_stage='claimed' AND sending_owner=?" + _for_update_clause(conn),
                    (did,owner)).fetchone()
                ts = _now_epoch(now_ts)
                if not current or current['sending_lease_until'] <= ts:
                    return False
                if (not is_grade_alert_service_available(smtp_config)
                        or current['email'] != row['email'] or current['include_scores'] != row['include_scores']
                        or current['subscription_version'] != row['subscription_version']
                        or current['payload_json'] != row['payload_json']
                        or not _delivery_authorized(conn, current, now_ts)):
                    conn.execute("UPDATE grade_alert_deliveries SET status='cancelled',payload_json='{}',updated_at=? "
                                 "WHERE id=?", (_now_iso(ts),did))
                    return False
                if lease_verifier:
                    lease_verifier(conn)
                ts = _now_epoch(now_ts)
                return conn.execute(
                    "UPDATE grade_alert_deliveries SET handoff_stage='smtp_dispatched',attempts=attempts+1,"
                    "sending_lease_until=?,updated_at=? WHERE id=? AND status='sending' AND handoff_stage='claimed' "
                    "AND sending_owner=? AND sending_lease_until>?",
                    (ts+SENDING_LEASE_SECONDS,_now_iso(ts),did,owner,ts)).rowcount == 1

        error = None
        try:
            with before_smtp_handoff(commit_handoff):
                if send_email(mail, config=smtp_config, transport=mail_transport) is False:
                    stats['cancelled'] += 1
                    continue
        except (MailDeliveryError, MailConfigError) as exc:
            error = exc

        with get_db() as conn:
            _lock_account_row(conn, username)
            current = conn.execute("SELECT * FROM grade_alert_deliveries WHERE id=? AND status='sending' AND sending_owner=?"
                                   + _for_update_clause(conn), (did,owner)).fetchone()
            if not current:
                continue
            current = dict(current)
            if current['handoff_stage'] == 'claimed':
                # 建连或认证失败，尚未交接，不应标记为结果未知。
                if error is None:
                    raise RuntimeError('邮件传输未执行交接检查')
                current['attempts'] += 1
                conn.execute('UPDATE grade_alert_deliveries SET attempts=? WHERE id=?', (current['attempts'],did))
            _finish_delivery(conn, current, error, stats, now_ts)
    return stats


def record_external_bounce(raw_email, *, delivery_uid=None, bounce_type='hard', reason='外部退信通知', now_ts=None):
    """只接受可定位到已发送投递的回执，每个 UID 最多计一次退信。"""
    if not isinstance(delivery_uid, str) or not delivery_uid.strip():
        raise ValueError('退信回执必须包含投递 UID')
    return _apply_bounce(raw_email, delivery_uid.strip(), bounce_type, reason, now_ts)


def block_bounced_email(raw_email, *, reason='管理员禁用收件邮箱', now_ts=None):
    """显式人工操作，停用所有仍向此邮箱发送的订阅。"""
    return _apply_bounce(raw_email, None, 'hard', reason, now_ts)


@_retry_short_transaction
def _apply_bounce(raw_email, delivery_uid, bounce_type, reason, now_ts):
    normalized = normalize_email(raw_email)
    ehash = email_hash(normalized)
    btype = 'hard' if str(bounce_type or 'hard').lower() == 'hard' else 'soft'
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    affected = 0
    with get_db() as conn:
        _begin_write(conn)
        where = "email_hash=? AND state='active'"
        params = [ehash]
        if delivery_uid is not None:
            hint = conn.execute('SELECT username FROM grade_alert_deliveries WHERE delivery_uid=?',
                                (delivery_uid,)).fetchone()
            if not hint:
                return 0
            _lock_account_row(conn, hint['username'])
            delivery = conn.execute(
                "SELECT id,username,subscription_version FROM grade_alert_deliveries "
                "WHERE delivery_uid=? AND email=? AND status='sent' AND bounce_type=''" + _for_update_clause(conn),
                (delivery_uid, normalized)).fetchone()
            if not delivery:
                return 0
            conn.execute('UPDATE grade_alert_deliveries SET bounce_type=?,updated_at=? WHERE id=?',
                         (btype,iso,delivery['id']))
            where += " AND username=? AND version=?"
            params.extend([delivery['username'],delivery['subscription_version']])
        rows = conn.execute(
            'SELECT username, bounce_count, state, version FROM grade_alert_subscriptions WHERE ' + where
            + _for_update_clause(conn),
            tuple(params),
        ).fetchall()
        for row in rows:
            new_bounces = int(row['bounce_count'] or 0) + 1
            should_pause = (btype == 'hard') or (new_bounces >= SOFT_BOUNCE_PAUSE_THRESHOLD)
            if should_pause and row['state'] == 'active':
                cursor = conn.execute(
                    "UPDATE grade_alert_subscriptions SET state = 'paused', pause_reason = 'email_bounced', "
                    "status_message = ?, bounce_count = ?, last_bounce_at = ?, version = version + 1, updated_at = ? "
                    'WHERE username = ? AND email_hash = ? AND version = ?',
                    (
                        f'收件邮箱退信（{reason[:80]}），提醒已自动暂停，请换绑邮箱后重新开启。',
                        new_bounces, iso, iso, row['username'], ehash, int(row['version'] or 1),
                    ),
                )
                if cursor.rowcount == 1:
                    _cancel_user_pending_work(conn, row['username'], reason='email_bounced', now_iso=iso, now_ts=ts)
                    affected += 1
            else:
                conn.execute(
                    'UPDATE grade_alert_subscriptions SET bounce_count = ?, last_bounce_at = ?, updated_at = ? '
                    'WHERE username = ? AND email_hash = ? AND version = ?',
                    (new_bounces, iso, iso, row['username'], ehash, int(row['version'] or 1)),
                )
    return affected


def cleanup_grade_alert_records(*, now_ts=None, retention_days=None, lease_verifier=None):
    """定期清理过期验证码、过期退订令牌以及超期终态投递/扇出记录。"""
    ts = _now_epoch(now_ts)
    days = int(retention_days or os.environ.get('GRADE_ALERT_RETENTION_DAYS', str(DEFAULT_RETENTION_DAYS)) or DEFAULT_RETENTION_DAYS)
    cutoff_iso = _now_iso(ts - max(1, days) * 86400)
    short_cutoff_ts = ts - 7 * 86400
    long_cutoff_ts = ts - max(1, days) * 86400
    deleted = {}
    with get_db() as conn:
        _begin_write(conn)
        if lease_verifier:
            lease_verifier(conn)
        # 跳过已清空的记录。MySQL 按字节比较，避免忽略尾部空格。
        if isinstance(conn, sqlite3.Connection):
            has_payload = "payload_json IS NOT '{}'"
            has_score = "score<>''"
        else:
            has_payload = "NOT (CAST(payload_json AS BINARY) <=> '{}')"
            has_score = "NOT (CAST(score AS BINARY) <=> '')"
        conn.execute("UPDATE grade_alert_deliveries SET payload_json='{}' "
                     "WHERE status='unknown_outcome' AND updated_at<? AND " + has_payload, (cutoff_iso,))
        conn.execute("UPDATE grade_alert_baselines SET score='' WHERE updated_at<? AND " + has_score,
                     (cutoff_iso,))
        conn.execute('DELETE FROM grade_alert_email_limits WHERE touched_at<?',(short_cutoff_ts,))
        deleted['codes'] = conn.execute(
            'DELETE FROM grade_alert_verification_codes WHERE expires_at < ? OR (used_at IS NOT NULL AND used_at < ?)',
            (short_cutoff_ts, short_cutoff_ts),
        ).rowcount
        if _table_exists(conn, 'grade_alert_unsubscribe_tokens'):
            deleted['unsub_tokens'] = conn.execute(
                'DELETE FROM grade_alert_unsubscribe_tokens WHERE expires_at < ? OR (used_at IS NOT NULL AND used_at < ?)',
                (short_cutoff_ts, short_cutoff_ts),
            ).rowcount
        deleted['fanout'] = conn.execute(
            "DELETE FROM grade_alert_fanout_tasks WHERE status IN ('done', 'expired') AND updated_at < ?",
            (long_cutoff_ts,),
        ).rowcount
        deleted['deliveries'] = conn.execute(
            "DELETE FROM grade_alert_deliveries WHERE status IN ('sent', 'cancelled', 'failed', 'bounced') AND updated_at < ?",
            (cutoff_iso,),
        ).rowcount
    return deleted
