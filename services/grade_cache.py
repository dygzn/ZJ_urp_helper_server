"""每个账号（或临时会话）单独保存最近成功的成绩查询。"""

import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.temporary_session_service import current_temporary_session, user_data_file


_MAX_ENTRIES = 64
_BEIJING = timezone(timedelta(hours=8))
_logger = logging.getLogger(__name__)


def _path(username):
    if not username or username.startswith('.') or any(c in username for c in '/\\:\0'):
        raise ValueError('无效账号目录')
    path = Path(user_data_file(username, 'grade_snapshots.sqlite3'))
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('无效缓存路径')
    return path


def _has_results(data):
    if data.get('success') is not True or data.get('stale'):
        return False
    if data.get('code') == 'EVALUATION_REQUIRED' or data.get('errors'):
        return False
    if 'gpa' in data:
        return any(value or value == 0 for value in (data['gpa'] or {}).values())
    if 'latest_published' in data:
        return bool((data['latest_published'] or {}).get('results'))
    if 'exams' in data:
        return bool(data['exams'])
    failed = data.get('failed') or {}
    return any(data.get(field) for field in ('grades', 'semesters', 'passed', 'current', 'past')) or bool(
        failed.get('current') or failed.get('past')
    )


def save_grade_snapshot(username, key, data):
    """SQLite 事务同时完成替换与淘汰，避免多进程更新不同查询时互相覆盖。"""
    try:
        if not key or not _has_results(data):
            return
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
        path = _path(username)
        # 临时会话结束后不能重建已清理的目录。
        if not current_temporary_session(username):
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        uri = path.absolute().as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS snapshots (
                username TEXT, query_key TEXT, payload TEXT, cached_at TEXT,
                UNIQUE(username, query_key))''')
            db.execute('INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?)',
                       (username, key, payload, datetime.now(_BEIJING).isoformat()))
            db.execute('''DELETE FROM snapshots WHERE rowid IN (
                SELECT rowid FROM snapshots ORDER BY rowid DESC LIMIT -1 OFFSET ?)''',
                       (_MAX_ENTRIES,))
    except Exception as error:
        _logger.warning('成绩快照写入失败 (%s)', type(error).__name__)


def load_grade_snapshot(username, key):
    """只读打开，缺失或损坏时按未命中处理。"""
    try:
        path = _path(username)
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=2.0)) as db:
            row = db.execute('SELECT payload, cached_at FROM snapshots WHERE username=? AND query_key=?',
                             (username, key)).fetchone()
        if row:
            data = json.loads(row[0])
            if _has_results(data):
                return {**data, 'stale': True, 'cached_at': row[1]}
    except Exception as error:
        _logger.warning('成绩快照读取失败 (%s)', type(error).__name__)
    return None
