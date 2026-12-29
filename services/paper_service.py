"""试卷共享。文件、配额、审核状态和举报在同一数据库事务中变更。"""

import hashlib
import io
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
from contextlib import ExitStack, closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone

from database import get_db
from services import paper_pdf
from services.user_service import binding_is_current

BEIJING = timezone(timedelta(hours=8))
CHUNK_SIZE = 512 * 1024
DOWNLOAD_MEMORY_LIMIT = 1024 * 1024
MAX_PENDING = 5
MAX_DAILY = 10
REPORT_BATCH = 5
STATUSES = ('pending', 'published', 'withdrawn', 'rejected', 'removed')
ACTIVE = ('pending', 'published')
REPORTED = """p.status = 'published' AND EXISTS
    (SELECT 1 FROM exam_paper_reports r WHERE r.paper_id = p.id AND r.handled_at IS NULL)"""
# 概览和审核页共用口径。按试卷去重，不读取文件正文。
QUEUE_COUNTS = f"""
    (SELECT COUNT(*) FROM exam_papers WHERE status = 'pending') AS pending_count,
    (SELECT COUNT(*) FROM exam_papers p WHERE {REPORTED}) AS reported_count"""


class PaperError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


def _now():
    return time.time_ns() // 1_000_000


def _iso(value):
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, BEIJING).isoformat(timespec='milliseconds')


def _text(value, label, limit, *, multiline=False):
    if isinstance(value, str):
        value = unicodedata.normalize('NFC', value).replace('\u3000', ' ').replace('\xa0', ' ').strip()
        if multiline:
            value = '\n'.join(value.splitlines())
        if (0 < len(value) <= limit
                and all((multiline and ch == '\n') or ch.isprintable() for ch in value)):
            return value
    raise PaperError('INVALID_INPUT', f'请填写有效的{label}，最多 {limit} 字。')


def _metadata(data):
    title = _text(data.get('title'), '试卷名称', 104)
    title = re.sub(r'(?:\.pdf)+$', '', title, flags=re.I).strip(' .')
    if not title or len(title) > 100 or not re.search(r'\w', title):
        raise PaperError('INVALID_INPUT', '请输入试卷名称，最多 100 字，不含扩展名。')
    course = _text(data.get('course'), '课程名称', 60)
    year = data.get('year')
    if year in (None, ''):
        year = None
    elif (type(year) not in (int, str) or not re.fullmatch('[0-9]{4}', str(year))
          or not 1900 <= int(year) <= datetime.now(BEIJING).year):
        raise PaperError('INVALID_INPUT', '年份请填写 1900 年至今年之间的四位数字，或留空。')
    else:
        year = int(year)
    return title, course, year


def _download_name(title):
    # 标题只是展示文本，同时兼容 Windows 设备名、路径分隔符和文件系统的字节上限。
    name = re.sub(r'[/\\:*?"<>|]', '_', title)
    if re.match(r'^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)', name, re.I):
        name = '_' + name
    return name.encode('utf-8')[:240].decode('utf-8', 'ignore').strip(' .') + '.pdf'


def _storage_limit():
    limit = os.environ.get('URP_PAPER_STORAGE_MB', '5120').strip()
    return int(limit) * 1024 * 1024 if re.fullmatch('[0-9]{1,9}', limit) else None


@contextmanager
def _transaction(user=None, *, write=False, storage=False):
    with get_db() as conn:
        sqlite = isinstance(conn, sqlite3.Connection)
        locking = ' FOR UPDATE' if write and not sqlite else ''
        if sqlite:
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        elif not write:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            conn.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
        if storage:
            # 上传、删除和历史导入均先锁定同一配额行，避免多进程同时突破账号或总量限制。
            if not conn.execute('SELECT used_bytes FROM exam_paper_storage WHERE id = 1' + locking).fetchone():
                raise PaperError('STORAGE_UNAVAILABLE', '无法读取试卷存储配额，请联系管理员。', 503)
        if user is not None and not binding_is_current(conn, user, lock=write):
            raise PaperError('AUTH_EXPIRED', '账号已切换或登录已失效，请重新登录。', 401)
        yield conn, locking


def _not_found():
    return PaperError('PAPER_NOT_FOUND', '试卷不存在或已不可用，请刷新列表。', 404)


def _conflict():
    return PaperError('PAPER_CHANGED', '试卷状态或举报已变化，请刷新后重新核对。', 409)


def _get(conn, paper_id, locking=''):
    if not 0 < paper_id <= 2**53 - 1:
        raise _not_found()
    row = conn.execute('SELECT * FROM exam_papers WHERE id = ?' + locking, (paper_id,)).fetchone()
    if not row:
        raise _not_found()
    return row


def _public(row):
    return {
        'id': row['id'], 'title': row['title'], 'course': row['course'], 'year': row['exam_year'],
        'size': row['file_size'], 'published_at': _iso(row['published_at']),
        'download_name': _download_name(row['title']),
    }


def _personal(row):
    return {
        **_public(row), 'status': row['status'], 'reason': row['reason'],
        'created_at': _iso(row['created_at']), 'original_name': row['original_name'],
        'version': row['version'],
    }


def _reports(conn, paper_id):
    return conn.execute('''SELECT id, reason, created_at FROM exam_paper_reports
                           WHERE paper_id = ? AND handled_at IS NULL ORDER BY id DESC LIMIT ?''',
                        (paper_id, REPORT_BATCH)).fetchall()


def _admin(conn, row):
    count = row['report_count'] if 'report_count' in row.keys() else conn.execute(
        'SELECT COUNT(*) AS n FROM exam_paper_reports WHERE paper_id = ? AND handled_at IS NULL',
        (row['id'],),
    ).fetchone()['n']
    reports = _reports(conn, row['id']) if count else []
    return {
        **_personal(row), 'username': row['username'], 'report_count': count,
        'reports': [{'reason': item['reason'], 'created_at': _iso(item['created_at'])} for item in reports],
    }


def list_papers(user, *, page, page_size, query, mine=False, admin_status=None):
    admin = admin_status is not None
    where, params = [], []
    if admin:
        if admin_status == 'reported':
            where.append(REPORTED)
        elif admin_status in STATUSES:
            where.append('p.status = ?')
            params.append(admin_status)
        elif admin_status != 'all':
            raise PaperError('INVALID_INPUT', '请选择有效的试卷状态。')
    elif mine:
        where.append('p.username = ?')
        params.append(user['username'])
    else:
        where.append("p.status = 'published'")

    if query:
        fields = ['p.title', 'p.course', 'CAST(p.exam_year AS CHAR)']
        if admin:
            fields.append('p.username')
        for part in _text(query, '搜索词', 80).split(maxsplit=5):
            value = part.replace('!', '!!').replace('%', '!%').replace('_', '!_')
            where.append('(' + ' OR '.join(f"{field} LIKE ? ESCAPE '!'" for field in fields) + ')')
            params.extend([f'%{value}%'] * len(fields))
    clause = ' WHERE ' + ' AND '.join(where) if where else ''
    columns = 'p.*'
    if admin:
        columns += ''', (SELECT COUNT(*) FROM exam_paper_reports r
                          WHERE r.paper_id = p.id AND r.handled_at IS NULL) AS report_count'''
    order = 'p.id DESC' if mine or admin else 'p.published_at DESC, p.id DESC'
    if admin_status == 'pending':
        order = 'p.id ASC'
    elif admin_status == 'reported':
        order = 'p.updated_at DESC, p.id DESC'
    with _transaction(user) as (conn, _):
        counts = conn.execute(f'''SELECT COUNT(*) AS n,
                                  (SELECT used_bytes FROM exam_paper_storage WHERE id = 1) AS used_bytes
                                  FROM exam_papers p{clause}''', params).fetchone()
        rows = conn.execute(f'''SELECT {columns} FROM exam_papers p{clause}
                               ORDER BY {order} LIMIT ? OFFSET ?''',
                            (*params, page_size, (page - 1) * page_size)).fetchall()
        result = {'page': page, 'page_size': page_size, 'total': counts['n']}
        capacity = _storage_limit()
        if admin:
            result['items'] = [_admin(conn, row) for row in rows]
            result.update(dict(conn.execute('SELECT ' + QUEUE_COUNTS).fetchone()),
                          used_bytes=counts['used_bytes'], limit_bytes=capacity)
        else:
            result['items'] = [_personal(row) if mine else _public(row) for row in rows]
            result['upload_paused'] = (not capacity or counts['used_bytes'] is None
                                       or counts['used_bytes'] >= capacity)
        return result


def _check_quota(conn, username, now):
    pending = conn.execute("SELECT COUNT(*) AS n FROM exam_papers WHERE username = ? AND status = 'pending'",
                           (username,)).fetchone()['n']
    if pending >= MAX_PENDING:
        raise PaperError('PENDING_LIMIT', f'同时最多有 {MAX_PENDING} 份待审核试卷，请等待审核或撤回后再试。', 429)
    recent = conn.execute('SELECT COUNT(*) AS n FROM exam_papers WHERE username = ? AND created_at > ?',
                          (username, now - 86400000)).fetchone()['n']
    if recent >= MAX_DAILY:
        raise PaperError('DAILY_LIMIT', f'每个账号 24 小时内最多上传 {MAX_DAILY} 份试卷。', 429)


def submit(user, data, upload):
    if data.get('confirmed') != '1':
        raise PaperError('INVALID_INPUT', '请先确认分享权限和试卷内容。')
    title, course, year = _metadata(data)
    original = _text((upload.filename or '').replace('\\', '/').rsplit('/', 1)[-1], '原文件名', 255)
    if not original.lower().endswith('.pdf') or not original[:-4].strip():
        raise PaperError('INVALID_FILE', '请上传一份 PDF 试卷。')
    capacity = _storage_limit()
    if not capacity:
        raise PaperError('UPLOAD_UNAVAILABLE', '当前暂停接收新试卷，请稍后再试。', 503)
    with _transaction(user) as (conn, _):
        _check_quota(conn, user['username'], _now())
    # 文件校验和重写在写事务外完成，不占数据库写锁。
    try:
        content = paper_pdf.prepare_pdf(upload.stream)
    except paper_pdf.PaperTooLarge as error:
        raise PaperError('TOO_LARGE', str(error), 413) from None
    except paper_pdf.InvalidPaper as error:
        raise PaperError('INVALID_FILE', str(error)) from None
    except subprocess.TimeoutExpired:
        raise PaperError('INVALID_FILE', '处理时间过长，请简化文件后重新导出 PDF。') from None
    digest = hashlib.sha256(content).hexdigest()
    size = len(content)
    with _transaction(user, write=True, storage=True) as (conn, _):
        now = _now()
        _check_quota(conn, user['username'], now)
        if conn.execute('SELECT 1 FROM exam_papers WHERE content_sha256 = ?', (digest,)).fetchone():
            raise PaperError('DUPLICATE_PAPER', '这份试卷已在审核中或已发布，无需重复上传。', 409)
        if not conn.execute('''UPDATE exam_paper_storage SET used_bytes = used_bytes + ?
                               WHERE id = 1 AND used_bytes <= ?''', (size, capacity - size)).rowcount:
            raise PaperError('STORAGE_FULL', '试卷存储空间不足，请联系管理员。', 507)
        paper_id = conn.execute('''INSERT INTO exam_papers
            (username, title, course, exam_year, original_name, file_size, content_sha256,
             status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)''',
            (user['username'], title, course, year, original, size, digest, now, now)).lastrowid
        for index, start in enumerate(range(0, size, CHUNK_SIZE)):
            conn.execute('INSERT INTO exam_paper_chunks (paper_id, chunk_no, payload) VALUES (?, ?, ?)',
                         (paper_id, index, content[start:start + CHUNK_SIZE]))
        return _personal(_get(conn, paper_id))


def _check_pdf(conn, row, output=None):
    # SQLite 已按行读取。MySQL 默认游标会一次缓存所有 BLOB，须使用无缓冲游标。
    sql = 'SELECT chunk_no, payload FROM exam_paper_chunks WHERE paper_id = ? ORDER BY chunk_no'
    params = (row['id'],)
    chunks = (closing(conn.execute(sql, params)) if isinstance(conn, sqlite3.Connection)
              else conn.stream(sql, params))
    digest = hashlib.sha256()
    size = 0
    with chunks as cursor:
        for number, chunk in enumerate(cursor):
            payload = chunk['payload']
            size += len(payload)
            if not payload or chunk['chunk_no'] != number or size > row['file_size']:
                raise PaperError('FILE_UNAVAILABLE', '试卷文件不完整，请联系管理员。', 503)
            digest.update(payload)
            if output is not None and output.write(payload) != len(payload):
                raise OSError('试卷文件写入不完整')
    if not size or size != row['file_size'] or digest.hexdigest() != row['content_sha256']:
        raise PaperError('FILE_UNAVAILABLE', '试卷文件不完整，请联系管理员。', 503)


def discard_download(output):
    # 仅用于失败后的清理，关闭时的 I/O 错误不能覆盖原异常。
    with suppress(OSError):
        output.close()


def download(user, paper_id, *, admin=False):
    # 校验、写入及事务提交全部成功后才把文件移交给响应，慢速下载不占用连接。
    with ExitStack() as cleanup:
        with _transaction(user) as (conn, _):
            row = _get(conn, paper_id)
            if row['status'] != 'published' and not (admin and row['status'] == 'pending'):
                raise _not_found()
            name = _download_name(row['title'])
            size = row['file_size']
            try:
                # 分块已足够大。直接写入可及时发现磁盘空间不足，避免关闭时重复刷写尾块。
                output = io.BytesIO() if size <= DOWNLOAD_MEMORY_LIMIT else tempfile.TemporaryFile(buffering=0)
                cleanup.callback(discard_download, output)
                _check_pdf(conn, row, output)
                output.seek(0)
            except OSError:
                raise PaperError('FILE_UNAVAILABLE', '暂时无法读取试卷，请稍后重试。', 503) from None
        cleanup.pop_all()
        return output, name, size


def _retire(conn, row, status, now, reason=None):
    """在元数据、附件和所有未结举报之间保持原子性。"""
    conn.execute('''UPDATE exam_papers SET status = ?, reason = ?, content_sha256 = NULL,
                    updated_at = ?, version = version + 1 WHERE id = ?''', (status, reason, now, row['id']))
    conn.execute('DELETE FROM exam_paper_chunks WHERE paper_id = ?', (row['id'],))
    conn.execute('UPDATE exam_paper_storage SET used_bytes = used_bytes - ? WHERE id = 1',
                 (row['file_size'],))
    conn.execute('UPDATE exam_paper_reports SET handled_at = ? WHERE paper_id = ? AND handled_at IS NULL',
                 (now, row['id']))


def withdraw(user, paper_id):
    with _transaction(user, write=True, storage=True) as (conn, locking):
        row = _get(conn, paper_id, locking)
        if row['username'] != user['username']:
            raise _not_found()
        if row['status'] not in ACTIVE:
            raise _conflict()
        _retire(conn, row, 'withdrawn', _now())


def report(user, paper_id, data):
    reason = _text(data.get('reason'), '举报原因', 300, multiline=True)
    with _transaction(user, write=True) as (conn, locking):
        row = _get(conn, paper_id, locking)
        if row['status'] != 'published':
            raise _not_found()
        if conn.execute('SELECT 1 FROM exam_paper_reports WHERE paper_id = ? AND username = ?',
                        (paper_id, user['username'])).fetchone():
            raise PaperError('ALREADY_REPORTED', '你已举报过这份试卷。', 409)
        now = _now()
        conn.execute('''INSERT INTO exam_paper_reports (paper_id, username, reason, created_at)
                        VALUES (?, ?, ?, ?)''', (paper_id, user['username'], reason, now))
        # 让管理员已打开的旧弹窗失效，不会误处理尚未看过的新举报。
        conn.execute('UPDATE exam_papers SET version = version + 1, updated_at = ? WHERE id = ?',
                     (now, paper_id))


def review(admin_user, paper_id, data):
    action, version = data.get('action'), data.get('version')
    if (action not in ('publish', 'edit', 'reject', 'remove', 'dismiss_reports')
            or type(version) is not int or version < 1):
        raise PaperError('INVALID_INPUT', '审核操作或版本无效，请刷新后重试。')
    retiring = action in ('reject', 'remove')
    with _transaction(admin_user, write=True, storage=retiring) as (conn, locking):
        row = _get(conn, paper_id, locking)
        expected = 'pending' if action in ('publish', 'reject') else 'published'
        if row['version'] != version or row['status'] != expected:
            raise _conflict()
        now = _now()
        if retiring:
            reason = _text(data.get('reason'), '退回或下架原因', 300, multiline=True)
            _retire(conn, row, 'rejected' if action == 'reject' else 'removed', now, reason)
        elif action == 'dismiss_reports':
            ids = [report['id'] for report in _reports(conn, paper_id)]
            if not ids:
                raise _conflict()
            marks = ','.join('?' for _ in ids)
            conn.execute(f'UPDATE exam_paper_reports SET handled_at = ? WHERE id IN ({marks})', (now, *ids))
            conn.execute('UPDATE exam_papers SET updated_at = ?, version = version + 1 WHERE id = ?',
                         (now, paper_id))
        else:
            title, course, year = _metadata(data)
            if action == 'publish':
                _check_pdf(conn, row)
            conn.execute('''UPDATE exam_papers SET status = 'published', title = ?, course = ?,
                            exam_year = ?, published_at = COALESCE(published_at, ?),
                            updated_at = ?, version = version + 1 WHERE id = ?''',
                         (title, course, year, now, now, paper_id))
        return _admin(conn, _get(conn, paper_id))
