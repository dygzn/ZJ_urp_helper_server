"""出成绩邮件提醒独立低并发调度器。

实现跨进程/多机数据库租约锁、教学班最小覆盖集温热哨兵轮换、经核实班号前缀兜底、
命中定向逐人确认、分批录分尾随复查、个人最大静默间隔硬保底、夜间降频限流与前台隔离。
"""
from dataclasses import dataclass
from datetime import datetime
from heapq import heapify, heappop, heappush
import threading
import logging
import os
import socket
import time
import uuid

from database import get_db
from services.activity_service import BEIJING_TIME
from services.config_service import get_config, get_current_urp_url, normalize_urp_url
from services.grade_alert_mail import is_grade_alert_service_available
from services.grade_alert_service import (
    FANOUT_FOLLOWUP_DELAYS,
    GradeAlertFetchError,
    _DEFAULT_STATE_MESSAGES,
    _begin_write,
    _lock_account_row,
    cleanup_grade_alert_records,
    sync_user_courses_from_schedule,
    equivalent_course_keys,
    _cancel_user_pending_work,
    _for_update_clause,
    _now_dt,
    _now_epoch,
    _now_iso,
    _schedule_file_mtime_ns,
    check_grade_alert_membership,
    current_semester_key,
    deliver_pending_emails,
    diff_snapshot_and_queue_delivery,
    enqueue_fanout_for_detected,
    fetch_trusted_grade_snapshot,
    has_persistent_binding,
    verified_class_group,
)
from urp.session_store import user_cookie_exists
from urp.login import URPRequestCancelled, guard_urp_requests

_logger = logging.getLogger(__name__)

SCHEDULER_LEASE_KEY = 'grade_alert_scheduler'


@dataclass(frozen=True)
class SchedulerConfig:
    tick_seconds: int = 300
    lease_seconds: int = 240
    max_checks_per_tick: int = 12
    min_request_interval: float = 1.5
    sentinel_interval_seconds: int = 900
    personal_ttl_seconds: int = 21600
    night_start_hour: int = 0
    night_end_hour: int = 7
    night_multiplier: int = 3
    eval_backoff_seconds: int = 14400
    transient_backoff_seconds: int = 1800
    max_consecutive_transient: int = 3
    delivery_batch_limit: int = 20


def _env_int(name, default, minimum=0):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name, default, minimum=0.0):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def load_scheduler_config():
    return SchedulerConfig(
        tick_seconds=_env_int('GRADE_ALERT_TICK_SECONDS', 300, 10),
        lease_seconds=_env_int('GRADE_ALERT_LEASE_SECONDS', 240, 30),
        max_checks_per_tick=_env_int('GRADE_ALERT_MAX_CHECKS_PER_TICK', 12, 1),
        min_request_interval=_env_float('GRADE_ALERT_MIN_REQUEST_INTERVAL', 1.5, 0.0),
        sentinel_interval_seconds=_env_int('GRADE_ALERT_SENTINEL_INTERVAL_SECONDS', 900, 60),
        personal_ttl_seconds=_env_int('GRADE_ALERT_PERSONAL_TTL_SECONDS', 21600, 300),
        night_start_hour=_env_int('GRADE_ALERT_NIGHT_START_HOUR', 0, 0) % 24,
        night_end_hour=_env_int('GRADE_ALERT_NIGHT_END_HOUR', 7, 0) % 24,
        night_multiplier=_env_int('GRADE_ALERT_NIGHT_MULTIPLIER', 3, 1),
        eval_backoff_seconds=_env_int('GRADE_ALERT_EVAL_BACKOFF_SECONDS', 14400, 300),
        transient_backoff_seconds=_env_int('GRADE_ALERT_TRANSIENT_BACKOFF_SECONDS', 1800, 60),
        max_consecutive_transient=_env_int('GRADE_ALERT_MAX_CONSECUTIVE_TRANSIENT', 3, 1),
        delivery_batch_limit=_env_int('GRADE_ALERT_DELIVERY_BATCH_LIMIT', 20, 1),
    )


def default_owner_id():
    return f'{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}'


def is_night_window(now_ts, cfg):
    dt = _now_dt(now_ts)
    hour = dt.hour
    start, end = cfg.night_start_hour, cfg.night_end_hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _parse_iso_epoch(value):
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BEIJING_TIME)
        return int(dt.timestamp())
    except (ValueError, TypeError):
        return 0


def acquire_lease(lease_key, owner_id, *, lease_seconds=240, now_ts=None):
    """跨进程/多机原子抢占数据库租约锁。"""
    with get_db() as conn:
        _begin_write(conn)
        conn.execute("INSERT OR IGNORE INTO grade_alert_leases (lease_key,owner_id,lease_until,heartbeat_at) "
                     "VALUES (?, '', 0, 0)", (lease_key,))
        row = conn.execute('SELECT lease_until FROM grade_alert_leases WHERE lease_key=?' + _for_update_clause(conn),
                           (lease_key,)).fetchone()
        ts = _now_epoch(now_ts)
        if int(row['lease_until']) > ts:
            return False
        conn.execute('UPDATE grade_alert_leases SET owner_id=?, lease_until=?, heartbeat_at=? WHERE lease_key=?',
                     (owner_id, ts + max(1, lease_seconds), ts, lease_key))
        return True


def renew_lease(lease_key, owner_id, *, lease_seconds=240, now_ts=None):
    with get_db() as conn:
        _begin_write(conn)
        row = conn.execute('SELECT owner_id,lease_until FROM grade_alert_leases WHERE lease_key=?' +
                           _for_update_clause(conn), (lease_key,)).fetchone()
        ts = _now_epoch(now_ts)
        if not row or row['owner_id'] != owner_id or row['lease_until'] <= ts:
            return False
        conn.execute('UPDATE grade_alert_leases SET lease_until=?, heartbeat_at=? WHERE lease_key=? AND owner_id=?',
                     (ts + max(1, lease_seconds), ts, lease_key, owner_id))
        return True


class LeaseLost(Exception):
    pass


class _TickLease:
    """网络查询期间独立续租，写入时在同一事务锁定租约并校验持有者和实时期限。"""
    def __init__(self, owner, seconds, clock):
        self.owner, self.seconds, self.clock = owner, seconds, clock
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self.heartbeat, daemon=True)

    def heartbeat(self):
        while not self.stop.wait(max(.1, self.seconds / 3)):
            try:
                if renew_lease(SCHEDULER_LEASE_KEY, self.owner, lease_seconds=self.seconds, now_ts=self.clock):
                    continue
            except Exception:
                _logger.exception('grade_alert_heartbeat_failed')
            self.lost.set()
            break

    def verify(self, conn=None):
        if conn is None:
            with get_db() as owned:
                return self.verify(owned)
        row = conn.execute('SELECT owner_id, lease_until FROM grade_alert_leases WHERE lease_key=?' +
                           _for_update_clause(conn), (SCHEDULER_LEASE_KEY,)).fetchone()
        if self.lost.is_set() or not row or row['owner_id'] != self.owner or row['lease_until'] <= _now_epoch(self.clock):
            self.lost.set()
            raise LeaseLost
        return True


def release_lease(lease_key, owner_id):
    with get_db() as conn:
        _begin_write(conn)
        conn.execute(
            'DELETE FROM grade_alert_leases WHERE lease_key = ? AND owner_id = ?',
            (lease_key, owner_id),
        )


def _check_query_eligibility(conn, username, *, now_ts, expected_version=None, expected_password=None):
    """查分前实时复核本人绑定、订阅授权与会员有效性；失效立即收敛状态并停查停发。"""
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    _lock_account_row(conn, username)
    sub = conn.execute(
        'SELECT * FROM grade_alert_subscriptions WHERE username = ?' + _for_update_clause(conn),
        (username,),
    ).fetchone()
    if not sub or sub['state'] != 'active' or int(sub['baseline_ready'] or 0) != 1:
        return False, None, 'inactive'
    if expected_version is not None and sub['version'] != expected_version:
        return False, None, 'stale'
    next_after = _parse_iso_epoch(sub['next_check_after'])
    if next_after > ts:
        return False, None, 'backoff'
    bound, stored_password = has_persistent_binding(conn, username, locking=True)
    if not bound or not stored_password:
        conn.execute(
            "UPDATE grade_alert_subscriptions SET version = version + 1, state = 'unbound', pause_reason = 'account_unbound', "
            "status_message = ?, updated_at = ? WHERE username = ?",
            (_DEFAULT_STATE_MESSAGES['unbound'], iso, username),
        )
        _cancel_user_pending_work(conn, username, reason='account_unbound', now_iso=iso, now_ts=ts)
        return False, None, 'unbound'
    member_ok, _, _ = check_grade_alert_membership(conn, username)
    if not member_ok:
        conn.execute(
            "UPDATE grade_alert_subscriptions SET version = version + 1, state = 'expired', pause_reason = 'membership_expired', "
            "status_message = ?, updated_at = ? WHERE username = ?",
            (_DEFAULT_STATE_MESSAGES['expired'], iso, username),
        )
        _cancel_user_pending_work(conn, username, reason='membership_expired', now_iso=iso, now_ts=ts)
        return False, None, 'expired'
    if expected_password is not None and stored_password != expected_password:
        return False, None, 'stale'
    return True, stored_password, sub['version']


def _apply_fetch_failure(username, exc, *, cfg, now_ts, lease, version, password):
    """按故障类型执行熔断（密码错误/锁号）或退避（未评教/拒访/临时故障）。"""
    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _begin_write(conn)
        lease.verify(conn)
        if not _check_query_eligibility(conn, username, now_ts=now_ts, expected_version=version,
                                        expected_password=password)[0]:
            return
        conn.execute('UPDATE grade_alert_subscriptions SET last_attempt_at=? WHERE username=?', (iso,username))
        if exc.kind in ('credentials', 'locked'):
            reason = 'account_locked' if exc.kind == 'locked' else 'credentials_rejected'
            msg = (
                '教务账号暂时被限制登录，提醒已自动暂停，请确认账号状态并重新登录后再开启。'
                if exc.kind == 'locked'
                else '教务密码已变更或校验未通过，提醒已自动暂停，请重新验证登录后再开启。'
            )
            conn.execute(
                "UPDATE grade_alert_subscriptions SET version = version + 1, state = 'relogin', pause_reason = ?, "
                "status_message = ?, updated_at = ? WHERE username = ? AND state = 'active'",
                (reason, msg, iso, username),
            )
            _cancel_user_pending_work(conn, username, reason=reason, now_iso=iso, now_ts=ts)
        elif exc.kind == 'access_denied':
            conn.execute(
                "UPDATE grade_alert_subscriptions SET version = version + 1, state = 'paused', pause_reason = 'access_denied', "
                "status_message = '教务系统提示当前账号无成绩查询权限，提醒已自动暂停。', updated_at = ? "
                "WHERE username = ? AND state = 'active'",
                (iso, username),
            )
            _cancel_user_pending_work(conn, username, reason='access_denied', now_iso=iso, now_ts=ts)
        elif exc.kind == 'evaluation_required':
            backoff_iso = _now_iso(ts + cfg.eval_backoff_seconds)
            conn.execute(
                'UPDATE grade_alert_subscriptions SET next_check_after = ?, '
                "status_message = '教学评估尚未完成，暂缓后台查分，完成评教后将自动恢复。', updated_at = ? "
                'WHERE username = ?',
                (backoff_iso, iso, username),
            )
        else:
            backoff_iso = _now_iso(ts + cfg.transient_backoff_seconds)
            conn.execute(
                'UPDATE grade_alert_subscriptions SET next_check_after = ?, updated_at = ? WHERE username = ?',
                (backoff_iso, iso, username),
            )


def _select_sentinel_plan(conn, semester_key, *, sentinel_interval, now_ts, urp_url):
    """需要完整有序名单的调用仍返回列表。"""
    return list(_iter_sentinel_plan(conn, semester_key, sentinel_interval=sentinel_interval,
                                    now_ts=now_ts, urp_url=urp_url))


def _iter_sentinel_plan(conn, semester_key, *, sentinel_interval, now_ts, urp_url):
    """一次读完订阅和教学班。返回的迭代器只使用内存快照，查分期间无需持有连接。"""
    subs = conn.execute(
        "SELECT username, last_checked_at, last_sentinel_at, next_check_after "
        "FROM grade_alert_subscriptions WHERE state = 'active' AND baseline_ready = 1"
    ).fetchall()
    eligible = {
        row['username']: (_parse_iso_epoch(row['last_checked_at']), _parse_iso_epoch(row['last_sentinel_at']))
        for row in subs if _parse_iso_epoch(row['next_check_after']) <= now_ts
    }
    if not eligible:
        return iter(())

    user_groups = {}
    for row in conn.execute(
        'SELECT username, course_no, course_seq FROM grade_alert_courses WHERE semester_key = ?',
        (semester_key,),
    ):
        name = row['username']
        if name in eligible and row['course_no'] and row['course_seq']:
            key = f"tc:{semester_key}:{row['course_no']}:{row['course_seq']}"
            user_groups.setdefault(name, set()).add(key)

    # 只要有一名组员近期查过，整个教学班就还没到期。无课表者使用经核实的学号前缀。
    due, recent = set(), set()
    for name, (checked, _) in eligible.items():
        if name not in user_groups:
            prefix = verified_class_group(name)
            if not prefix:
                continue
            user_groups[name] = {prefix}
        target = due if now_ts - checked >= sentinel_interval else recent
        target.update(user_groups[name])
    due.difference_update(recent)
    return _rank_sentinels(user_groups, eligible, due, urp_url)


def _rank_sentinels(user_groups, eligible, uncovered, urp_url):
    if not uncovered:
        return
    # 最久未轮换、覆盖最多、热 Cookie、学号升序。热度在第一次选人前固定。
    heap = []
    for name, groups in user_groups.items():
        count = len(groups & uncovered)
        if count:
            warm = bool(urp_url and user_cookie_exists(name, urp_url))
            heap.append((eligible[name][1], -count, -int(warm), name))
    heapify(heap)
    while heap and uncovered:
        last, negative_count, warmth, name = heappop(heap)
        covered = user_groups[name] & uncovered
        if not covered:
            continue
        # 剩余覆盖数只会变小，旧分数是上界。队首失效才重排，命中即为本轮最优。
        if negative_count != -len(covered):
            heappush(heap, (last, -len(covered), warmth, name))
            continue
        uncovered.difference_update(covered)
        yield name


def _sync_schedule_if_changed(row, semester_key, app_config, now_ts, lease):
    # 每轮核对全员文件版本（含删除转为 0），不依赖进程缓存或前台更新通知。
    name = row['username']
    if row['schedule_semester'] and row['schedule_mtime_ns'] == _schedule_file_mtime_ns(name):
        # 换学期后保留原学期标记，清理一次旧索引即可，不能重标旧文件或删除成绩补录的课程。
        if row['schedule_semester'] == semester_key or not row['has_old_courses']:
            return
    with get_db() as conn:
        _begin_write(conn)
        lease.verify(conn)
        _lock_account_row(conn, name)
        sync_user_courses_from_schedule(conn, name, config=app_config, now_ts=now_ts,
                                        expected_version=row['version'])


def _process_single_user_check(
    username,
    *,
    role,
    cfg,
    app_config,
    now_ts,
    urp_fetcher=None,
    lease,
    smtp_config=None,
    fanout_task_ids=None,
):
    """执行单用户的资格复核、URP 查分、本人基线 diff 合并入队与哨兵扇出。"""
    with get_db() as conn:
        _begin_write(conn)
        lease.verify(conn)
        eligible, stored_password, reason = _check_query_eligibility(conn, username, now_ts=now_ts)
    if not eligible:
        return {'checked': False, 'reason': reason, 'detected': 0, 'fanout': 0, 'transient': False}

    version = reason

    def still_authorized():
        if not is_grade_alert_service_available(smtp_config) or current_semester_key(get_config(fresh=True)) != current_semester_key(app_config):
            return False
        with get_db() as conn:
            _begin_write(conn)
            lease.verify(conn)
            return _check_query_eligibility(conn, username, now_ts=now_ts, expected_version=version,
                                            expected_password=stored_password)[0]

    try:
        with guard_urp_requests(still_authorized):
            snapshot = fetch_trusted_grade_snapshot(
                username, stored_password, config=app_config, urp_fetcher=urp_fetcher,
            )
        if snapshot.waiting_for_term:
            # 预先开通的账号尚无本学期入口是正常结果，不占用连续故障预算。
            # 已经取过完整快照的账号若突然缺学期，仍按异常退避。
            with get_db() as conn:
                waiting = conn.execute(
                    "SELECT 1 FROM grade_alert_subscriptions WHERE username=? AND version=? "
                    "AND baseline_semester=? AND baseline_source='unconfirmed'",
                    (username, version, snapshot.semester_key),
                ).fetchone()
            if not waiting:
                raise GradeAlertFetchError('transient', '本学期成绩暂时不可查询。')
        elif snapshot.source == 'unconfirmed' or not snapshot.semester_key:
            raise GradeAlertFetchError('transient', '学期尚未确认')
    except URPRequestCancelled:
        return {'checked': True, 'reason': 'cancelled', 'detected': 0, 'fanout': 0, 'transient': False}
    except GradeAlertFetchError as exc:
        _logger.warning('grade_alert_check_failed role=%s kind=%s', role, exc.kind)
        _apply_fetch_failure(username, exc, cfg=cfg, now_ts=now_ts, lease=lease, version=reason, password=stored_password)
        return {
            'checked': True,
            'reason': exc.kind,
            'detected': 0,
            'fanout': 0,
            'transient': exc.kind == 'transient',
        }

    ts = _now_epoch(now_ts)
    iso = _now_iso(ts)
    with get_db() as conn:
        _begin_write(conn)
        lease.verify(conn)
        if (not is_grade_alert_service_available(smtp_config) or snapshot.semester_key != current_semester_key(get_config(fresh=True)) or
                not _check_query_eligibility(conn, username, now_ts=now_ts, expected_version=reason,
                                             expected_password=stored_password)[0]):
            return {'checked': True, 'reason': 'stale', 'detected': 0, 'fanout': 0, 'transient': False}
        # 若此前处于短暂退避或未评教提示，恢复正常状态说明
        conn.execute(
            "UPDATE grade_alert_subscriptions SET next_check_after = NULL, "
            "status_message = CASE WHEN state = 'active' THEN '' ELSE status_message END, "
            "last_sentinel_at = CASE WHEN ? THEN ? ELSE last_sentinel_at END, updated_at = ?,last_attempt_at=? "
            "WHERE username = ?",
            (1 if role == 'sentinel' else 0, iso, iso, iso, username),
        )
        if snapshot.waiting_for_term:
            conn.execute('UPDATE grade_alert_subscriptions SET last_checked_at=? WHERE username=?', (iso, username))
            detected, delivery_id = [], None
        else:
            detected, delivery_id = diff_snapshot_and_queue_delivery(
                conn, username, snapshot, now_ts=ts, expected_version=version,
            )
        fanout_enqueued = 0
        if detected:
            fanout_enqueued = enqueue_fanout_for_detected(
                conn, username, snapshot.semester_key, detected, now_ts=ts,
            )

        # 处理本人的定向复查与分批录分尾随任务
        if fanout_task_ids:
            detected_keys = {item.course_key for item in detected}
            baseline_rows = conn.execute(
                'SELECT * FROM grade_alert_baselines WHERE username = ? AND semester = ?',
                (username, snapshot.semester_key),
            ).fetchall()
            baseline_keys = {key for row in baseline_rows for key in equivalent_course_keys(row)}
            no_sequence = {row['course_no'] for row in baseline_rows if row['course_no'] and not row['course_seq']}
            for tid in fanout_task_ids:
                task = conn.execute(
                    'SELECT * FROM grade_alert_fanout_tasks WHERE id = ?',
                    (tid,),
                ).fetchone()
                if not task or task['status'] != 'pending':
                    continue
                tkey = task['trigger_course_key']
                found_course = (
                    (not tkey and bool(detected)) or tkey in detected_keys or tkey in baseline_keys
                    or (tkey.startswith('cno:') and tkey[4:].partition('|')[0] in no_sequence)
                )
                new_attempt = int(task['attempt']) + 1
                max_attempts = int(task['max_attempts'] or 3)
                if found_course or new_attempt >= max_attempts:
                    conn.execute(
                        "UPDATE grade_alert_fanout_tasks SET status = 'done', attempt = ?, updated_at = ? WHERE id = ?",
                        (new_attempt, ts, tid),
                    )
                else:
                    delay = FANOUT_FOLLOWUP_DELAYS[min(new_attempt - 1, len(FANOUT_FOLLOWUP_DELAYS) - 1)]
                    conn.execute(
                        'UPDATE grade_alert_fanout_tasks SET attempt = ?, due_at = ?, updated_at = ? WHERE id = ?',
                        (new_attempt, ts + delay, ts, tid),
                    )

    return {
        'checked': True,
        'reason': 'ok',
        'detected': len(detected),
        'delivery_id': delivery_id,
        'fanout': fanout_enqueued,
        'transient': False,
    }


def run_scheduler_tick(
    *,
    owner_id=None,
    scheduler_config=None,
    smtp_config=None,
    urp_fetcher=None,
    mail_transport=None,
    now_ts=None,
    sleep_fn=time.sleep,
):
    """执行单轮低并发出成绩提醒调度（带跨进程租约锁）。"""
    cfg = scheduler_config or load_scheduler_config()
    ts = _now_epoch(now_ts)
    owner = f'{(owner_id or default_owner_id())[:90]}:{uuid.uuid4().hex}'
    summary = {
        'acquired_lease': False,
        'skipped_unavailable': False,
        'night_mode': is_night_window(ts, cfg),
        'fanout_checks': 0,
        'personal_checks': 0,
        'sentinel_checks': 0,
        'detected_items': 0,
        'fanout_enqueued': 0,
        'aborted_transient': False,
        'deliveries': {'sent': 0, 'retried': 0, 'bounced': 0, 'cancelled': 0},
    }

    if not is_grade_alert_service_available(smtp_config):
        summary['skipped_unavailable'] = True
        return summary

    if not acquire_lease(SCHEDULER_LEASE_KEY, owner, lease_seconds=cfg.lease_seconds, now_ts=ts):
        return summary
    summary['acquired_lease'] = True

    lease = _TickLease(owner, cfg.lease_seconds, now_ts)
    lease.thread.start()
    try:
        app_config = get_config()
        semester_key = current_semester_key(app_config)
        if not semester_key:
            summary['skipped_unknown_semester'] = True
            return summary
        urp_url = normalize_urp_url(get_current_urp_url())
        factor = cfg.night_multiplier if summary['night_mode'] else 1
        checked = set()
        failures = 0

        def available():
            return len(checked) < cfg.max_checks_per_tick and failures < cfg.max_consecutive_transient

        def check(name, role, task_ids=None):
            nonlocal failures
            if name in checked or not available():
                return
            if checked and cfg.min_request_interval:
                sleep_fn(cfg.min_request_interval)
            result = _process_single_user_check(name, role=role, cfg=cfg, app_config=app_config,
                now_ts=now_ts, urp_fetcher=urp_fetcher, fanout_task_ids=task_ids, lease=lease, smtp_config=smtp_config)
            if result['checked']:
                checked.add(name)
                summary[role + '_checks'] += 1
                summary['detected_items'] += result['detected']
                summary['fanout_enqueued'] += result['fanout']
                failures = failures + 1 if result['transient'] else 0

        def fanout():
            # 新发现的其他课程也可触发本轮确认。每人每轮最多一次。
            while available():
                now = _now_epoch(now_ts)
                with get_db() as conn:
                    rows = conn.execute(
                        "SELECT t.id,t.username,s.next_check_after FROM grade_alert_fanout_tasks t "
                        "JOIN grade_alert_subscriptions s ON s.username=t.username "
                        "WHERE t.status='pending' AND t.due_at<=? AND t.semester_key=? "
                        "AND s.state='active' AND s.baseline_ready=1 ORDER BY t.due_at,t.id",
                        (now, semester_key)).fetchall()
                grouped = {}
                for row in rows:
                    if row['username'] not in checked and _parse_iso_epoch(row['next_check_after']) <= now:
                        grouped.setdefault(row['username'], []).append(row['id'])
                before = len(checked)
                for name, ids in grouped.items():
                    if not available():
                        break
                    check(name, 'fanout', ids)
                if before == len(checked):
                    break

        with get_db() as conn:
            _begin_write(conn)
            lease.verify(conn)
            conn.execute("UPDATE grade_alert_fanout_tasks SET status='expired', updated_at=? "
                         "WHERE status='pending' AND semester_key<>?", (ts, semester_key))
            rows = conn.execute(
                "SELECT username,last_checked_at,next_check_after,version,schedule_mtime_ns,schedule_semester, "
                "CASE WHEN schedule_semester<>? THEN EXISTS (SELECT 1 FROM grade_alert_courses c "
                "WHERE c.username=s.username AND c.semester_key<>?) ELSE 0 END AS has_old_courses "
                "FROM grade_alert_subscriptions s WHERE state='active' AND baseline_ready=1 "
                "ORDER BY COALESCE(last_attempt_at,last_checked_at,''),username", (semester_key, semester_key),
            ).fetchall()
        personal = []
        for row in rows:
            if _parse_iso_epoch(row['next_check_after']) > ts:
                continue
            name = row['username']
            _sync_schedule_if_changed(row, semester_key, app_config, now_ts, lease)
            if not row['last_checked_at'] or ts - _parse_iso_epoch(row['last_checked_at']) >= cfg.personal_ttl_seconds * factor:
                personal.append(name)
        # 留出至少一个最久未查的个人名额，剩余先给到期定向复查。
        if personal:
            check(personal[0], 'personal')
        fanout()
        for name in personal[1:]:
            if not available():
                break
            check(name, 'personal')
        if available():
            with get_db() as conn:
                sentinels = _iter_sentinel_plan(conn, semester_key,
                    sentinel_interval=cfg.sentinel_interval_seconds * factor, now_ts=_now_epoch(now_ts), urp_url=urp_url)
            while available():
                name = next(sentinels, None)
                if name is None:
                    break
                check(name, 'sentinel')
        if summary['fanout_enqueued']:
            fanout()
        summary['aborted_transient'] = failures >= cfg.max_consecutive_transient
        lease.verify()
        summary['deliveries'] = deliver_pending_emails(limit=cfg.delivery_batch_limit, mail_transport=mail_transport,
            smtp_config=smtp_config, now_ts=now_ts, owner_id=owner, lease_verifier=lease.verify)
        lease.verify()
        cleanup_grade_alert_records(now_ts=now_ts, lease_verifier=lease.verify)
    except LeaseLost:
        summary['lease_lost'] = True
    finally:
        lease.stop.set()
        lease.thread.join()
        release_lease(SCHEDULER_LEASE_KEY, owner)
    return summary
