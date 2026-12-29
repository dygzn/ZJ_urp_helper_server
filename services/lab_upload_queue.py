"""实验报告后台静默上传队列、受控私有暂存与多进程可靠执行。

核心流程：
1. Web 上传接口完成鉴权、文件校验后，写入受控私有暂存目录并原子落库（status='queued'），立即返回 202；
2. 每进程守护线程（由 Gunicorn post_worker_init / before_request / 入队事件唤醒）通过数据库原子 CAS 抢占任务；
3. 后台复用 lab_service.upload 提交至学校实验站并刷新状态，更新任务终态（succeeded / unverified / failed）；
4. 任务进入终态时立即删除暂存文件，并定期兜底清理僵尸租约与孤儿暂存文件。
"""
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import threading
import time
import uuid
from pathlib import Path

from database import get_db
from services import lab_service as lab
from services.temporary_session_service import get_temporary_session


STAGING_ROOT = Path('data/lab-upload-staging')
TASK_LEASE_SECONDS = 240
LEASE_RENEW_INTERVAL_SECONDS = 60
QUEUED_TTL_SECONDS = 30 * 60
TEMP_ORPHAN_SECONDS = 30
STAGING_ORPHAN_GRACE_SECONDS = 60
STAGING_HARD_TTL_SECONDS = 2 * 3600
TASK_RETENTION_SECONDS = 7 * 86400
POLL_INTERVAL_SECONDS = 2.5
CLEANUP_INTERVAL_SECONDS = 60

INTERRUPTED_MESSAGE = '后台上传意外中断，请刷新任务或到实验站核对后再决定是否重新提交'
INTERRUPTED_DETAIL = '服务器处理进程中断，未能确认实验站是否已收到文件，请刷新任务或到实验站核对后再决定是否重新提交'

ACTIVE_STATUSES = ('queued', 'uploading')
TERMINAL_STATUSES = ('succeeded', 'unverified', 'failed')
ACCEPTED_MESSAGE = '文件已传至服务器，正在后台提交至教务，现在可以离开页面'
UPLOADING_MESSAGE = '正在后台提交至教务，现在可以离开页面'
IN_PROGRESS_MESSAGE = '该报告正在后台提交中，无需重复上传'

_HOST_ID = (socket.gethostname() or 'local')[:128]
_TASK_ID_RE = re.compile(r'^[a-f0-9]{32}$')
_worker_lock = threading.Lock()
_worker_pid = None
_worker_thread = None
_wake_event = threading.Event()
_stop_event = threading.Event()
_logger = logging.getLogger(__name__)


class LabUploadInProgress(lab.LabError):
    def __init__(self, message, task=None):
        super().__init__(message)
        self.task = task


class LabTaskNotFound(lab.LabError):
    pass


class LabTaskConflict(lab.LabError):
    pass


def _now_ms():
    return int(time.time() * 1000)


def _is_local_pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_dead_temp_worker_task(row, now_ms):
    if not row['is_temporary']:
        return False
    if row['worker_host'] != _HOST_ID:
        return False
    worker_pid = row['worker_pid']
    if worker_pid == os.getpid():
        return False
    age_sec = (now_ms - int(row['created_at'])) / 1000.0
    if age_sec < TEMP_ORPHAN_SECONDS:
        return False
    return not _is_local_pid_alive(worker_pid)


def _is_unique_violation(exc):
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return (
        'integrityerror' in name
        or 'unique constraint' in text
        or 'duplicate entry' in text
        or 'duplicate key' in text
    )


def _slot_hash(username, semester, mode, course, task_key, kind):
    payload = [username, semester, mode or '', '' if course is None else course, task_key, kind]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode('utf-8')).hexdigest()


def _clean_text(value, limit=200):
    text = ''.join(ch for ch in str(value or '') if ch.isprintable()).strip()
    return text[:limit]


def _safe_staging_dir(relpath):
    if not isinstance(relpath, str) or not _TASK_ID_RE.fullmatch(relpath):
        raise lab.LabError('暂存目录标识无效')
    root = STAGING_ROOT.resolve()
    target = (root / relpath).resolve()
    if target.parent != root:
        raise lab.LabError('暂存目录路径越界')
    return target


def _write_private_file(path, payload):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _write_staging_files(task_id, report_bytes, attachment_bytes=None):
    os.makedirs(STAGING_ROOT, mode=0o700, exist_ok=True)
    try:
        os.chmod(STAGING_ROOT, 0o700)
    except OSError:
        pass
    task_dir = _safe_staging_dir(task_id)
    os.makedirs(task_dir, mode=0o700, exist_ok=False)
    try:
        _write_private_file(task_dir / 'report.pdf', report_bytes)
        if attachment_bytes is not None:
            _write_private_file(task_dir / 'attachment.bin', attachment_bytes)
    except Exception:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    return task_id


def _read_staging_files(relpath, has_attachment):
    task_dir = _safe_staging_dir(relpath)
    report_path = task_dir / 'report.pdf'
    if not report_path.is_file():
        return None, None
    report_bytes = report_path.read_bytes()
    attachment_bytes = None
    if has_attachment:
        attachment_path = task_dir / 'attachment.bin'
        if not attachment_path.is_file():
            return None, None
        attachment_bytes = attachment_path.read_bytes()
    return report_bytes, attachment_bytes


def _cleanup_staging_dir(relpath):
    if not relpath:
        return
    try:
        target = _safe_staging_dir(relpath)
    except lab.LabError:
        return
    shutil.rmtree(target, ignore_errors=True)


def _derive_task_title(listing, item):
    if not item:
        return ''
    cells = item.get('cells') or []
    headers = (listing or {}).get('headers') or []
    mode = (listing or {}).get('mode') or ''
    preferred = r'课程名称|^课程$' if mode == '按课程' else r'项目名称|实验项目|实验名称|^项目$'
    for index, header in enumerate(headers):
        if index < len(cells) and cells[index] and re.search(preferred, str(header)):
            return _clean_text(cells[index], 200)
    for index, header in enumerate(headers):
        if index < len(cells) and cells[index] and re.search(r'课程|项目|实验名称', str(header)):
            return _clean_text(cells[index], 200)
    for cell in cells:
        if cell and not re.fullmatch(r'\d+', str(cell).strip()):
            return _clean_text(cell, 200)
    return ''


def _serialize_task(row):
    if row is None:
        return None
    record = dict(row)
    report_status = None
    raw_result = record.get('result_json') or ''
    if raw_result:
        try:
            parsed = json.loads(raw_result)
            if isinstance(parsed, dict):
                report_status = parsed
        except ValueError:
            report_status = None
    # 旧版本可能把“读到表单”写成成功。只修正显示，不改历史记录或重新入队。
    if record['status'] == 'succeeded' and report_status and not lab.report_is_submitted(report_status):
        record.update(status='unverified', message=lab.UNVERIFIED_UPLOAD,
                      error_code='LAB_UPLOAD_UNVERIFIED', error_detail=lab.UNVERIFIED_UPLOAD)
    return {
        'task_id': record['task_id'],
        'semester': record['semester'],
        'mode': record['mode'] or '',
        'course': record['course'],
        'item_id': record['item_id'] or '',
        'task_key': record['task_key'],
        'task_title': record['task_title'] or '',
        'kind': record['kind'],
        'report_filename': record['report_filename'],
        'report_size': int(record.get('report_size') or 0),
        'attachment_filename': record['attachment_filename'] or '',
        'attachment_size': int(record.get('attachment_size') or 0),
        'status': record['status'],
        'active': record['status'] in ACTIVE_STATUSES,
        'can_leave': record['status'] in ACTIVE_STATUSES,
        'message': record['message'] or '',
        'error_code': record['error_code'] or '',
        'error_detail': record['error_detail'] or '',
        'report_status': report_status,
        'created_at': record['created_at'],
        'started_at': record['started_at'],
        'finished_at': record['finished_at'],
        'updated_at': record['updated_at'],
    }


def _recover_stale_active_slot(conn, slot, now_sec, now_ms, cleanup_after_commit):
    row = conn.execute(
        'SELECT * FROM lab_upload_tasks WHERE active_slot = ?',
        (slot,),
    ).fetchone()
    if not row:
        return None
    status = row['status']
    if status == 'uploading' and row['lease_until'] and int(row['lease_until']) < now_sec:
        updated = conn.execute(
            '''UPDATE lab_upload_tasks
               SET status = 'unverified', active_slot = NULL, staging_relpath = '',
                   error_code = 'LAB_UPLOAD_INTERRUPTED',
                   message = ?, error_detail = ?, lease_until = NULL, finished_at = ?, updated_at = ?
               WHERE task_id = ? AND status = 'uploading' AND lease_until < ?''',
            (
                INTERRUPTED_MESSAGE,
                INTERRUPTED_DETAIL,
                now_ms, now_ms, row['task_id'], now_sec,
            ),
        ).rowcount
        if updated:
            cleanup_after_commit.append(row['staging_relpath'])
            return None
    elif status == 'queued':
        age_sec = (now_ms - int(row['created_at'])) / 1000.0
        temp_dead = _is_dead_temp_worker_task(row, now_ms)
        if temp_dead or age_sec >= QUEUED_TTL_SECONDS:
            code = 'TEMP_SESSION_EXPIRED' if temp_dead else 'TASK_EXPIRED'
            msg = ('临时登录的实验站会话已失效，请重新登录实验站后再提交'
                   if temp_dead else '后台上传等待超时，请重新提交')
            detail = ('临时登录会话仅在原服务进程内有效，未能完成后台提交'
                      if temp_dead else '任务排队超时，暂存文件已清理')
            updated = conn.execute(
                '''UPDATE lab_upload_tasks
                   SET status = 'failed', active_slot = NULL, staging_relpath = '',
                       error_code = ?, message = ?, error_detail = ?, finished_at = ?, updated_at = ?
                   WHERE task_id = ? AND status = 'queued' ''',
                (code, msg, detail, now_ms, now_ms, row['task_id']),
            ).rowcount
            if updated:
                cleanup_after_commit.append(row['staging_relpath'])
                return None
    return row


def enqueue_upload_task(
    user,
    device_id,
    *,
    item_id,
    kind,
    filename,
    data,
    semester=None,
    task_key=None,
    mode=None,
    course=None,
    task_title=None,
    attachment=None,
    auto_start=True,
):
    """同步校验并暂存文件，原子落库后立即返回受理结果，不等待教务上传。"""
    username = (user or {}).get('username', '').strip()
    if not username:
        raise lab.LabError('请先绑定账号后使用此功能')
    if kind not in ('pre', 'report'):
        raise lab.LabError('无效的报告类型')

    clean_filename = lab._clean_upload_name(filename, 'file')
    if (not clean_filename.lower().endswith('.pdf')
            or len(data) > lab.MAX_PDF or len(data) < 8 or not data.startswith(b'%PDF-')):
        raise lab.LabUploadValidation('file', '请选择有效的 PDF 报告，文件大小不超过 20 MB')

    attachment_name = ''
    attachment_bytes = None
    if attachment is not None:
        raw_att_name, raw_att_bytes = attachment
        attachment_name = lab._clean_upload_name(raw_att_name, 'attachment')
        if not raw_att_bytes:
            raise lab.LabUploadValidation('attachment', '附件是空文件，请重新选择')
        if len(raw_att_bytes) > lab.MAX_ATTACHMENT:
            raise lab.LabUploadValidation('attachment', '附件大小不能超过 20 MB')
        attachment_bytes = raw_att_bytes

    is_temp = bool(user.get('temporary'))
    key = (username, ('temporary', device_id)) if is_temp else (username, device_id)
    previous = lab.cached_listing_snapshot(key)

    semester = (semester or '').strip()
    task_key = (task_key or '').strip()
    item_id = '' if item_id is None else str(item_id).strip()
    mode_value = (mode or '').strip()
    if len(mode_value) > 64:
        raise lab.LabError('报告类型参数无效')
    if course is not None:
        course = str(course).strip()
        if len(course) > 128:
            raise lab.LabError('课程参数无效')

    matched_item = None
    if previous:
        if task_key:
            matched_item = next((it for it in previous.get('items', []) if it.get('task_key') == task_key), None)
        elif item_id:
            matched_item = next((it for it in previous.get('items', []) if str(it.get('id')) == item_id), None)
            if matched_item:
                task_key = matched_item.get('task_key') or ''
                if not semester:
                    semester = previous.get('semester') or ''
        if not mode_value and previous.get('mode'):
            mode_value = previous.get('mode') or ''

    if (mode_value or course is not None) and not (task_key and semester):
        raise lab.LabError('缺少实验任务信息，请重新查询后选择报告')
    if not semester or len(semester) > 128:
        raise lab.LabError('缺少学期信息，请重新查询后选择报告')
    if not task_key or len(task_key) > 128:
        raise lab.LabError('缺少实验任务信息，请重新查询后选择报告')

    if attachment_bytes is not None and matched_item:
        cached_report = (matched_item.get('reports') or {}).get(kind) or {}
        if cached_report.get('status_read') is True and cached_report.get('supports_attachment') is False:
            raise lab.LabUploadValidation('attachment', '实验站当前表单不支持附件，本次未提交文件')

    temp_session_id = ''
    if is_temp:
        temp_session = get_temporary_session(device_id)
        if not temp_session or temp_session['username'] != username:
            raise lab.LabSessionExpired('临时登录已失效，请重新登录后再提交')
        if not lab.has_active_memory_session(key):
            raise lab.LabSessionExpired('实验站会话已过期，请重新登录查询')
        temp_session_id = temp_session['session_id']
    else:
        if not lab.can_restore_or_relogin(key):
            raise lab.LabSessionExpired('实验站会话已过期，请重新登录查询')

    clean_title = _clean_text(task_title, 200) or _derive_task_title(previous, matched_item)
    slot = _slot_hash(username, semester, mode_value, course, task_key, kind)
    task_id = uuid.uuid4().hex
    now_sec = int(time.time())
    now_ms = _now_ms()

    staging_relpath = _write_staging_files(task_id, data, attachment_bytes)
    duplicate_conflict = False
    cleanup_after_commit = []
    created = None
    try:
        with get_db() as conn:
            existing = _recover_stale_active_slot(conn, slot, now_sec, now_ms, cleanup_after_commit)
            if existing is not None:
                raise LabUploadInProgress(IN_PROGRESS_MESSAGE, task=_serialize_task(existing))
            try:
                conn.execute(
                    '''INSERT INTO lab_upload_tasks (
                        task_id, username, device_id, is_temporary, temp_session_id,
                        semester, mode, course, item_id, task_key, task_title, kind,
                        report_filename, report_size, attachment_filename, attachment_size,
                        staging_relpath, status, active_slot, message, error_code, error_detail,
                        result_json, worker_host, worker_pid, lease_until,
                        created_at, started_at, finished_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?
                    )''',
                    (
                        task_id, username, device_id, 1 if is_temp else 0, temp_session_id,
                        semester, mode_value, course, item_id, task_key, clean_title, kind,
                        clean_filename, len(data), attachment_name,
                        len(attachment_bytes) if attachment_bytes is not None else 0,
                        staging_relpath, 'queued', slot, ACCEPTED_MESSAGE, '', '',
                        '', _HOST_ID, os.getpid(), None,
                        now_ms, None, None, now_ms,
                    ),
                )
            except Exception as exc:
                if _is_unique_violation(exc):
                    duplicate_conflict = True
                else:
                    raise
            if not duplicate_conflict:
                created = conn.execute(
                    'SELECT * FROM lab_upload_tasks WHERE task_id = ?',
                    (task_id,),
                ).fetchone()
    except Exception:
        _cleanup_staging_dir(staging_relpath)
        raise

    for old_path in cleanup_after_commit:
        _cleanup_staging_dir(old_path)
    if duplicate_conflict:
        _cleanup_staging_dir(staging_relpath)
        # 在独立新事务中查询最新活跃任务，避免 MySQL REPEATABLE READ 读到旧快照返回 None。
        with get_db() as lookup_conn:
            active = lookup_conn.execute(
                'SELECT * FROM lab_upload_tasks WHERE active_slot = ? AND username = ?',
                (slot, username),
            ).fetchone()
        raise LabUploadInProgress(IN_PROGRESS_MESSAGE, task=_serialize_task(active))

    task_payload = _serialize_task(created)
    if auto_start:
        start_lab_upload_worker()
        _wake_event.set()
    return task_payload


def list_user_tasks(username, *, semester=None, mode=None, course=None, active_only=False, limit=50):
    """查询当前登录账号的后台上传任务，严格按 username 隔离。"""
    if not username:
        return {'tasks': [], 'has_active': False}
    clauses = ['username = ?']
    params = [username]
    if semester:
        clauses.append('semester = ?')
        params.append(semester)
    if mode:
        clauses.append('mode = ?')
        params.append(mode)
    if course is not None and course != '':
        clauses.append('course = ?')
        params.append(course)
    if active_only:
        clauses.append("status IN ('queued', 'uploading')")
    where = ' AND '.join(clauses)
    with get_db() as conn:
        rows = conn.execute(
            f'SELECT * FROM lab_upload_tasks WHERE {where} ORDER BY updated_at DESC, created_at DESC LIMIT ?',
            (*params, int(limit)),
        ).fetchall()
    tasks = [_serialize_task(row) for row in rows]
    has_active = any(task['active'] for task in tasks)
    return {'tasks': tasks, 'has_active': has_active}


def get_user_task(username, task_id):
    """按 task_id 查询单个任务；非本人或无效 ID 统一按不存在处理。"""
    if not username or not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise LabTaskNotFound('上传任务不存在')
    with get_db() as conn:
        row = conn.execute(
            'SELECT * FROM lab_upload_tasks WHERE task_id = ? AND username = ?',
            (task_id, username),
        ).fetchone()
    if not row:
        raise LabTaskNotFound('上传任务不存在')
    return _serialize_task(row)


def dismiss_user_task(username, task_id):
    """删除当前用户的已结束任务记录；进行中任务禁止删除，他人任务返回不存在。"""
    if not username or not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise LabTaskNotFound('上传任务不存在')
    with get_db() as conn:
        row = conn.execute(
            'SELECT status FROM lab_upload_tasks WHERE task_id = ? AND username = ?',
            (task_id, username),
        ).fetchone()
        if not row:
            raise LabTaskNotFound('上传任务不存在')
        if row['status'] in ACTIVE_STATUSES:
            raise LabTaskConflict('任务正在后台提交中，无法删除')
        conn.execute(
            "DELETE FROM lab_upload_tasks WHERE task_id = ? AND username = ? AND status NOT IN ('queued', 'uploading')",
            (task_id, username),
        )
    return True


def cancel_queued_tasks(
    username,
    *,
    device_id=None,
    temporary_only=False,
    non_temporary_only=False,
    error_code='TASK_CANCELLED',
    reason='后台提交已取消',
    conn=None,
):
    """在解绑设备、解除密码绑定、撤销会员或临时登录失效时取消尚未开始的 queued 任务并清理暂存文件。"""
    now_ms = _now_ms()
    clauses = ["status = 'queued'", 'username = ?']
    params = [username]
    if device_id is not None:
        clauses.append('device_id = ?')
        params.append(device_id)
    if temporary_only:
        clauses.append('is_temporary = 1')
    elif non_temporary_only:
        clauses.append('is_temporary = 0')
    where = ' AND '.join(clauses)
    cancelled = []

    def _apply(target_conn):
        rows = target_conn.execute(
            f'SELECT task_id, staging_relpath FROM lab_upload_tasks WHERE {where}',
            tuple(params),
        ).fetchall()
        for row in rows:
            updated = target_conn.execute(
                '''UPDATE lab_upload_tasks
                   SET status = 'failed', active_slot = NULL, staging_relpath = '',
                       error_code = ?, message = ?, error_detail = ?, finished_at = ?, updated_at = ?
                   WHERE task_id = ? AND status = 'queued' ''',
                (error_code, reason, reason, now_ms, now_ms, row['task_id']),
            ).rowcount
            if updated:
                cancelled.append(row['staging_relpath'])

    try:
        if conn is not None:
            _apply(conn)
        else:
            with get_db() as owned_conn:
                _apply(owned_conn)
    except Exception as exc:
        message = str(exc).lower()
        if 'no such table' in message or "doesn't exist" in message or 'does not exist' in message:
            return 0
        raise

    for relpath in cancelled:
        _cleanup_staging_dir(relpath)
    return len(cancelled)


def claim_next_task(*, task_id=None, now=None):
    """原子抢占一条可执行任务（跨多 Gunicorn worker 互斥）。"""
    pid = os.getpid()
    claimed = None
    cleanup_after_commit = []
    with get_db() as conn:
        now_ms = _now_ms() if now is None else int(now * 1000)
        sql = """SELECT task_id FROM lab_upload_tasks
                 WHERE status = 'queued' AND worker_host = ?
                   AND (is_temporary = 0 OR worker_pid = ?) AND created_at > ?"""
        params = [_HOST_ID, pid, now_ms - QUEUED_TTL_SECONDS * 1000]
        if task_id is not None:
            sql += ' AND task_id = ?'
            params.append(task_id)
        candidates = conn.execute(sql + ' ORDER BY created_at ASC LIMIT 5', tuple(params)).fetchall()
        for row in candidates:
            # 候选查询与抢占之间也可能跨过排队期限。
            now_ms = _now_ms() if now is None else int(now * 1000)
            lease_until = now_ms // 1000 + TASK_LEASE_SECONDS
            updated = conn.execute(
                '''UPDATE lab_upload_tasks
                   SET status = 'uploading', worker_pid = ?, lease_until = ?,
                       started_at = ?, updated_at = ?, message = ?
                   WHERE task_id = ? AND status = 'queued' AND created_at > ?''',
                (pid, lease_until, now_ms, now_ms, UPLOADING_MESSAGE, row['task_id'],
                 now_ms - QUEUED_TTL_SECONDS * 1000),
            ).rowcount
            if updated != 1:
                continue
            candidate = conn.execute(
                'SELECT * FROM lab_upload_tasks WHERE task_id = ?',
                (row['task_id'],),
            ).fetchone()
            # UPDATE 可能等待写锁。持锁后再核对期限，事务提交前不让过期任务进入执行阶段。
            claimed_ms = _now_ms() if now is None else int(now * 1000)
            if candidate['created_at'] + QUEUED_TTL_SECONDS * 1000 > claimed_ms:
                claimed = dict(candidate)
                break
            conn.execute(
                """UPDATE lab_upload_tasks
                   SET status = 'failed', active_slot = NULL, staging_relpath = '',
                       error_code = 'TASK_EXPIRED', message = ?, error_detail = ?,
                       started_at = NULL, lease_until = NULL, finished_at = ?, updated_at = ?
                   WHERE task_id = ? AND status = 'uploading'""",
                ('后台上传等待超时，请重新提交', '任务排队超时，暂存文件已清理',
                 claimed_ms, claimed_ms, row['task_id']),
            )
            cleanup_after_commit.append(candidate['staging_relpath'])
    for relpath in cleanup_after_commit:
        _cleanup_staging_dir(relpath)
    return claimed


def _renew_task_lease(task_id, now_sec=None):
    """续期正在执行中的上传任务租约，避免慢速校园网长上传被误判为中断。"""
    now_sec = int(time.time() if now_sec is None else now_sec)
    now_ms = int(now_sec * 1000)
    lease_until = now_sec + TASK_LEASE_SECONDS
    with get_db() as conn:
        updated = conn.execute(
            '''UPDATE lab_upload_tasks
               SET lease_until = ?, updated_at = ?
               WHERE task_id = ? AND status = 'uploading' ''',
            (lease_until, now_ms, task_id),
        ).rowcount
    return updated == 1


def _finish_task(task_id, *, status, message, error_code='', error_detail='', report_status=None):
    now_ms = _now_ms()
    result_json = json.dumps(report_status, ensure_ascii=False) if isinstance(report_status, dict) else ''
    with get_db() as conn:
        conn.execute(
            '''UPDATE lab_upload_tasks
               SET status = ?, active_slot = NULL, staging_relpath = '',
                   message = ?, error_code = ?, error_detail = ?, result_json = ?,
                   lease_until = NULL, finished_at = ?, updated_at = ?
               WHERE task_id = ? AND status = 'uploading' ''',
            (status, message, error_code, error_detail, result_json, now_ms, now_ms, task_id),
        )
        row = conn.execute('SELECT * FROM lab_upload_tasks WHERE task_id = ?', (task_id,)).fetchone()
    return _serialize_task(row)


def _check_execution_authorization(username, device_id, is_temp, temp_session_id):
    """在真正向学校实验站发送文件前复核会员权限、账号绑定与持久化实验站凭证边界。"""
    from auth import _check_member_access

    allowed, _ = _check_member_access(username, 'basic')
    if not allowed:
        return (
            'MEMBER_REQUIRED',
            '会员已失效，未能提交至教务',
            '当前账号会员已到期或被撤销，请续费后再提交',
        )

    if is_temp:
        temp_session = get_temporary_session(device_id)
        if (not temp_session
                or temp_session['username'] != username
                or temp_session['session_id'] != temp_session_id):
            return (
                'TEMP_SESSION_EXPIRED',
                '临时登录已失效，未能提交至教务',
                '临时登录已过期或已退出，请重新登录后再次提交',
            )
        key = (username, ('temporary', device_id))
        if not lab.has_active_memory_session(key):
            return (
                'TEMP_SESSION_EXPIRED',
                '临时登录的实验站会话已失效，未能提交至教务',
                '临时登录会话仅保留在当前登录周期内，请重新登录实验站后提交',
            )
        return None

    with get_db() as conn:
        bound = conn.execute(
            'SELECT username FROM users WHERE device_id = ?',
            (device_id,),
        ).fetchone()
    if not bound or bound['username'] != username:
        lab.discard_memory_session((username, device_id))
        return (
            'ACCOUNT_UNBOUND',
            '设备账号绑定已变更，后台提交已取消',
            '当前设备已解绑或切换账号，请重新登录后再提交',
        )

    key = (username, device_id)
    if not lab.has_persisted_auth(key):
        lab.discard_memory_session(key)
        return (
            'LAB_SESSION_EXPIRED',
            '实验站登录已失效，后台提交失败',
            '实验站密码绑定或会话已清除，请重新登录实验站后再提交',
        )
    return None


def execute_claimed_task(task):
    """执行已抢占的后台上传任务，并在终态立即删除暂存文件。"""
    task_id = task['task_id']
    staging_relpath = task.get('staging_relpath') or ''
    username = task['username']
    device_id = task['device_id']
    is_temp = bool(task.get('is_temporary'))
    kind = task['kind']

    try:
        report_bytes, attachment_bytes = _read_staging_files(
            staging_relpath,
            has_attachment=bool(task.get('attachment_filename')),
        )
        if report_bytes is None:
            return _finish_task(
                task_id,
                status='failed',
                message='暂存文件已失效，请重新提交',
                error_code='STAGING_MISSING',
                error_detail='服务器暂存文件缺失，请重新选择文件上传',
            )

        auth_failure = _check_execution_authorization(
            username,
            device_id,
            is_temp,
            task.get('temp_session_id') or '',
        )
        if auth_failure is not None:
            error_code, msg, detail = auth_failure
            return _finish_task(
                task_id,
                status='failed',
                message=msg,
                error_code=error_code,
                error_detail=detail,
            )

        key = (username, ('temporary', device_id)) if is_temp else (username, device_id)

        attachment = (
            (task['attachment_filename'], attachment_bytes)
            if task.get('attachment_filename') and attachment_bytes is not None
            else None
        )
        mode_arg = task['mode'] if task.get('mode') else None
        course_arg = task['course']

        stop_heartbeat = threading.Event()

        def _lease_heartbeat():
            interval = max(0.01, float(LEASE_RENEW_INTERVAL_SECONDS))
            while not stop_heartbeat.wait(interval):
                try:
                    if not _renew_task_lease(task_id):
                        break
                except Exception:
                    _logger.warning('实验报告后台上传续约失败 task_id=%s', task_id)

        heartbeat_thread = threading.Thread(
            target=_lease_heartbeat,
            name=f'lab-lease-{task_id[:8]}',
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            result = lab.upload(
                key,
                task.get('item_id') or '0',
                kind,
                task['report_filename'],
                report_bytes,
                semester=task['semester'],
                task_key=task['task_key'],
                mode=mode_arg,
                course=course_arg,
                web=True,
                attachment=attachment,
            )
        except lab.LabUploadUnverified as exc:
            return _finish_task(
                task_id,
                status='unverified',
                message=str(exc) or lab.UNVERIFIED_UPLOAD,
                error_code='LAB_UPLOAD_UNVERIFIED',
                error_detail=str(exc) or lab.UNVERIFIED_UPLOAD,
            )
        except lab.LabSessionExpired as exc:
            error_code = 'TEMP_SESSION_EXPIRED' if is_temp else 'LAB_SESSION_EXPIRED'
            detail = (
                '临时登录的实验站会话已过期，请重新登录实验站后再提交'
                if is_temp else (str(exc) or '实验站登录已过期，请重新登录实验站后再提交')
            )
            return _finish_task(
                task_id,
                status='failed',
                message='实验站登录已过期，后台提交失败',
                error_code=error_code,
                error_detail=detail,
            )
        except lab.LabUploadValidation as exc:
            return _finish_task(
                task_id,
                status='failed',
                message=str(exc),
                error_code='LAB_UPLOAD_VALIDATION',
                error_detail=str(exc),
            )
        except lab.LabError as exc:
            return _finish_task(
                task_id,
                status='failed',
                message=str(exc),
                error_code='LAB_UPLOAD_FAILED',
                error_detail=str(exc),
            )
        except Exception:
            _logger.exception('后台上传实验报告异常 task_id=%s', task_id)
            return _finish_task(
                task_id,
                status='failed',
                message='后台提交发生异常，请刷新确认后重试',
                error_code='INTERNAL_ERROR',
                error_detail='服务器后台处理时发生异常，请先刷新任务状态确认',
            )
        finally:
            stop_heartbeat.set()
            heartbeat_thread.join(timeout=1.0)

        report_status = None
        listing = result.get('listing') if isinstance(result, dict) else None
        if isinstance(listing, dict):
            matched = next(
                (item for item in listing.get('items', []) if item.get('task_key') == task['task_key']),
                None,
            )
            if matched and isinstance(matched.get('reports'), dict):
                candidate = matched['reports'].get(kind)
                if isinstance(candidate, dict):
                    report_status = candidate

        if result.get('confirmed') is True and lab.report_is_submitted(report_status):
            return _finish_task(
                task_id,
                status='succeeded',
                message='已提交至教务并刷新状态',
                report_status=report_status,
            )
        return _finish_task(
            task_id,
            status='unverified',
            message=result.get('message') or lab.UNVERIFIED_UPLOAD,
            error_code='LAB_UPLOAD_UNVERIFIED',
            error_detail=result.get('message') or lab.UNVERIFIED_UPLOAD,
            report_status=report_status,
        )
    finally:
        _cleanup_staging_dir(staging_relpath)


def process_next_task(*, task_id=None, now=None):
    """领取并同步执行下一条待处理任务；无任务返回 None。"""
    claimed = claim_next_task(task_id=task_id, now=now)
    if claimed is None:
        return None
    return execute_claimed_task(claimed)


def cleanup_stale_tasks_and_staging(*, now=None):
    """兜底回收僵尸租约、超时排队任务、孤儿暂存目录与过期历史记录。"""
    now_ms = _now_ms() if now is None else int(now * 1000)
    now_sec = now_ms // 1000
    pid = os.getpid()
    recovered = 0
    removed_dirs = 0
    pruned_rows = 0
    cleanup_after_commit = []

    with get_db() as conn:
        # 1. 回收租约过期的 uploading 任务（绝不自动重发，置为 unverified）
        stale_uploading = conn.execute(
            '''SELECT task_id, staging_relpath FROM lab_upload_tasks
               WHERE status = 'uploading' AND lease_until IS NOT NULL AND lease_until < ?''',
            (now_sec,),
        ).fetchall()
        for row in stale_uploading:
            updated = conn.execute(
                '''UPDATE lab_upload_tasks
                   SET status = 'unverified', active_slot = NULL, staging_relpath = '',
                       error_code = 'LAB_UPLOAD_INTERRUPTED',
                       message = ?, error_detail = ?, lease_until = NULL, finished_at = ?, updated_at = ?
                   WHERE task_id = ? AND status = 'uploading' AND lease_until < ?''',
                (
                    INTERRUPTED_MESSAGE,
                    INTERRUPTED_DETAIL,
                    now_ms, now_ms, row['task_id'], now_sec,
                ),
            ).rowcount
            if updated:
                recovered += 1
                cleanup_after_commit.append(row['staging_relpath'])

        # 2. 回收超时排队任务或确认已退出的本机临时任务原进程
        queued_cutoff_ms = now_ms - QUEUED_TTL_SECONDS * 1000
        temp_cutoff_ms = now_ms - TEMP_ORPHAN_SECONDS * 1000
        stale_queued = conn.execute(
            '''SELECT task_id, is_temporary, worker_host, worker_pid, staging_relpath, created_at
               FROM lab_upload_tasks
               WHERE status = 'queued'
                 AND (created_at <= ? OR (is_temporary = 1 AND worker_host = ? AND worker_pid != ? AND created_at < ?))''',
            (queued_cutoff_ms, _HOST_ID, pid, temp_cutoff_ms),
        ).fetchall()
        for row in stale_queued:
            is_temp_dead = _is_dead_temp_worker_task(row, now_ms)
            is_expired = int(row['created_at']) <= queued_cutoff_ms
            if not is_temp_dead and not is_expired:
                continue
            code = 'TEMP_SESSION_EXPIRED' if is_temp_dead else 'TASK_EXPIRED'
            msg = ('临时登录的实验站会话已失效，未能提交至教务'
                   if is_temp_dead else '后台上传等待超时，请重新提交')
            detail = ('临时登录会话仅在原服务进程内有效，请重新登录实验站后提交'
                      if is_temp_dead else '任务排队超时，暂存文件已清理')
            updated = conn.execute(
                '''UPDATE lab_upload_tasks
                   SET status = 'failed', active_slot = NULL, staging_relpath = '',
                       error_code = ?, message = ?, error_detail = ?, finished_at = ?, updated_at = ?
                   WHERE task_id = ? AND status = 'queued' ''',
                (code, msg, detail, now_ms, now_ms, row['task_id']),
            ).rowcount
            if updated:
                recovered += 1
                cleanup_after_commit.append(row['staging_relpath'])

        # 3. 清理超过保留期的终态任务记录
        retention_cutoff_ms = now_ms - TASK_RETENTION_SECONDS * 1000
        pruned_rows = conn.execute(
            '''DELETE FROM lab_upload_tasks
               WHERE status NOT IN ('queued', 'uploading') AND updated_at < ?''',
            (retention_cutoff_ms,),
        ).rowcount

        active_relpaths = {
            row['staging_relpath']
            for row in conn.execute(
                "SELECT staging_relpath FROM lab_upload_tasks WHERE status IN ('queued', 'uploading') AND staging_relpath != ''"
            ).fetchall()
        }

    # 文件删除可能阻塞。提交成功后再执行，回滚时保留仍可用的原任务文件。
    for relpath in cleanup_after_commit:
        _cleanup_staging_dir(relpath)

    # 4. 扫描并清理孤儿或超时的暂存文件/目录
    if STAGING_ROOT.is_dir():
        root = STAGING_ROOT.resolve()
        for entry in list(STAGING_ROOT.iterdir()):
            try:
                resolved = entry.resolve()
                if resolved.parent != root:
                    continue
                age_sec = now_sec - entry.stat().st_mtime
            except OSError:
                continue
            is_active = entry.name in active_relpaths
            if (not is_active and age_sec >= STAGING_ORPHAN_GRACE_SECONDS) or age_sec >= STAGING_HARD_TTL_SECONDS:
                try:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                    removed_dirs += 1
                except OSError:
                    pass

    return {
        'recovered_tasks': recovered,
        'removed_staging_entries': removed_dirs,
        'pruned_rows': pruned_rows,
    }


def _worker_loop(stop_event):
    next_cleanup = 0.0
    while not stop_event.is_set():
        try:
            now_mono = time.monotonic()
            if now_mono >= next_cleanup:
                next_cleanup = now_mono + CLEANUP_INTERVAL_SECONDS
                cleanup_stale_tasks_and_staging()
            if stop_event.is_set():
                break
            if process_next_task() is not None:
                continue
        except Exception:
            _logger.warning('实验报告后台上传工作线程本轮未完成')
        _wake_event.wait(POLL_INTERVAL_SECONDS)
        _wake_event.clear()


def start_lab_upload_worker():
    """每个服务进程启动一个后台守护线程，负责执行入队上传任务与过期清理。"""
    global _worker_pid, _worker_thread, _stop_event
    with _worker_lock:
        pid = os.getpid()
        if _worker_pid == pid and _worker_thread is not None and _worker_thread.is_alive():
            return
        _stop_event = threading.Event()
        _worker_pid = pid
        _worker_thread = threading.Thread(
            target=_worker_loop,
            args=(_stop_event,),
            name='lab-upload-worker',
            daemon=True,
        )
        try:
            _worker_thread.start()
        except RuntimeError:
            _worker_thread = None
            _worker_pid = None
            _logger.warning('无法启动实验报告后台上传线程')


def stop_lab_upload_worker(timeout=2.0):
    """停止本进程的后台上传工作线程（主要用于测试隔离与优雅关闭）。"""
    global _worker_pid, _worker_thread
    with _worker_lock:
        thread = _worker_thread
        _stop_event.set()
        _wake_event.set()
        _worker_thread = None
        _worker_pid = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
