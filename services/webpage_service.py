"""单文件网页的校验、存储和发布。正文只作为数据返回，不在服务端渲染。"""

import re
import secrets
import sqlite3
import time
from contextlib import contextmanager

from database import get_db
from services.user_service import binding_is_current


MAX_BYTES = 2 * 1024 * 1024
MAX_INTEGER = 2**53 - 1
_CATEGORIES = {
    'scenery': '观景',
    'game': '小游戏',
    'quiz': '趣味测试',
    'tool': '实用工具',
    'other': '其他',
}
_PUBLIC = 'id, title, description, category, published, updated_at'
_ADMIN = _PUBLIC + ', revision, filename, size_bytes'
_NOT_FOUND = '网页不存在或已下架，请刷新列表。'


class WebpageError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _read_file(upload):
    filename = (upload.filename or '').replace('\\', '/').rsplit('/', 1)[-1].strip()
    if (len(filename) > 255 or not filename.isprintable()
            or not re.fullmatch(r'.+\.html?', filename, re.I)):
        raise WebpageError('请上传 .html 或 .htm 格式的网页文件。')
    raw = upload.stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise WebpageError('网页文件不能超过 2 MB。', 413)
    try:
        html = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise WebpageError('请将网页文件保存为 UTF-8 编码后重试。') from None
    # 只识别明显的非 HTML 输入，允许片段和内嵌脚本。运行隔离由浏览器的沙箱负责。
    if (re.search(r'[\x00-\x08\x0b\x0e-\x1f\x7f]', html)
            or not re.search(r'<[a-z][a-z0-9:_-]*(?:\s[^<>]*)?/?>', html, re.I | re.ASCII)):
        raise WebpageError('文件中未找到有效的 HTML 网页内容。')
    return filename, len(raw), html


@contextmanager
def _transaction(user, *, write=False):
    with get_db() as conn:
        if isinstance(conn, sqlite3.Connection):
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        # 密钥登录不依赖设备。免密登录需防止读取上传文件或等锁期间设备换号。
        if user is not None and not binding_is_current(conn, user, lock=write):
            raise WebpageError('登录已失效，请重新登录。', 401)
        yield conn


def _serialize(row):
    item = dict(row)
    item['published'] = bool(item['published'])
    # 库内保留毫秒，便于同一秒内多次编辑时排序。
    item['updated_at'] //= 1000
    return item


def list_pages(user, *, admin=False):
    columns = _ADMIN if admin else _PUBLIC
    where = '' if admin else 'WHERE published = 1'
    with _transaction(user) as conn:
        rows = conn.execute(f'SELECT {columns} FROM webpages {where} ORDER BY updated_at DESC, id DESC')
        return {
            'categories': [{'value': value, 'label': label} for value, label in _CATEGORIES.items()],
            'items': [_serialize(row) for row in rows],
        }


def _check_id(page_id):
    if not 1 <= page_id <= MAX_INTEGER:
        raise WebpageError(_NOT_FOUND, 404)


def _get(conn, page_id, *, admin, detail=False):
    _check_id(page_id)
    columns = _ADMIN if admin else _PUBLIC
    if detail:
        columns += ', html'
    where = '' if admin else 'AND published = 1'
    row = conn.execute(f'SELECT {columns} FROM webpages WHERE id = ? {where}', (page_id,)).fetchone()
    if not row:
        raise WebpageError(_NOT_FOUND, 404)
    return _serialize(row)


def get_page(user, page_id, *, admin=False):
    with _transaction(user) as conn:
        return _get(conn, page_id, admin=admin, detail=True)


def _check_change(conn, page_id, cursor):
    if cursor.rowcount != 1:
        if not conn.execute('SELECT 1 FROM webpages WHERE id = ?', (page_id,)).fetchone():
            raise WebpageError(_NOT_FOUND, 404)
        raise WebpageError('网页已被修改，请刷新列表后重新确认。', 409)


def _update(user, page_id, revision, assignments, values):
    _check_id(page_id)
    with _transaction(user, write=True) as conn:
        # 文件、发布状态和版本一起变更，防止旧标签页发布未预览过的替换文件。
        cursor = conn.execute(
            f'UPDATE webpages SET {assignments}, revision = revision + 1, updated_at = ? '
            'WHERE id = ? AND revision = ?',
            (*values, time.time_ns() // 1_000_000, page_id, revision),
        )
        _check_change(conn, page_id, cursor)
        return _get(conn, page_id, admin=True)


def save_page(user, title, description, upload, *, category=None, page_id=None, revision=None):
    title = title.strip()
    description = description.replace('\r\n', '\n').strip()
    if not title or len(title) > 60 or not title.isprintable():
        raise WebpageError('请填写网页标题，最多 60 字。')
    if len(description) > 200 or not description.replace('\n', '').isprintable():
        raise WebpageError('请填写有效的网页简介，最多 200 字。')
    if (page_id is None or category is not None) and category not in _CATEGORIES:
        raise WebpageError('请选择网页分类。')

    # 旧版编辑表单没有分类字段，在同一次带版本校验的更新中保留原分类。
    metadata = 'title = ?, description = ?, category = COALESCE(?, category)'
    values = (title, description, category)
    if upload is None:
        if page_id is None:
            raise WebpageError('请选择一个网页文件。')
        return _update(user, page_id, revision, metadata, values)

    values += _read_file(upload)
    if page_id is not None:
        return _update(user, page_id, revision,
                       metadata + ', filename = ?, size_bytes = ?, html = ?, published = 0', values)
    with _transaction(user, write=True) as conn:
        # 换库后可能重用已删除的 id。每份草稿独立起始版本，让旧标签页的发布或删除失效。
        revision = secrets.randbelow(2**52) + 1
        cursor = conn.execute(
            'INSERT INTO webpages (title, description, category, filename, size_bytes, html, revision, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (*values, revision, time.time_ns() // 1_000_000),
        )
        return _get(conn, cursor.lastrowid, admin=True)


def set_visibility(user, page_id, revision, published):
    return _update(user, page_id, revision, 'published = ?', (int(published),))


def delete_page(user, page_id, revision):
    _check_id(page_id)
    with _transaction(user, write=True) as conn:
        cursor = conn.execute('DELETE FROM webpages WHERE id = ? AND revision = ?', (page_id, revision))
        _check_change(conn, page_id, cursor)
