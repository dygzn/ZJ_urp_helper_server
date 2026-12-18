"""同机共享的近七日活跃。仅保存账号摘要及最近一次活跃的北京时间日期。"""
from contextlib import closing, contextmanager
from functools import lru_cache
import hashlib
import os
import sqlite3

from constants import DATA_DIR


class WeeklyActivity:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=0.2)) as db, db:
            yield db

    @lru_cache(maxsize=4)
    def _prepare(self, day):
        # SQLite 默认跟随 umask，先限制新统计文件的访问权限。
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with self._connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS activity (digest BLOB PRIMARY KEY, day INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS coverage (id INTEGER PRIMARY KEY, start INTEGER NOT NULL)')
            db.execute('INSERT OR IGNORE INTO coverage VALUES (1, ?)', (day,))
            db.execute('DELETE FROM activity WHERE day < ?', (day - 6,))

    def record(self, username, day):
        self._record(hashlib.sha256(username.encode('utf-8')).digest(), day)

    @lru_cache(maxsize=16384)
    def _record(self, digest, day):
        # 每个进程每天只写一次，旧请求不能覆盖更新的日期。
        self._prepare(day)
        with self._connect() as db:
            db.execute('INSERT INTO activity VALUES (?, ?) ON CONFLICT(digest) DO UPDATE '
                       'SET day = excluded.day WHERE excluded.day > activity.day', (digest, day))

    def snapshot(self, day):
        self._prepare(day)
        with self._connect() as db:
            start = db.execute('SELECT start FROM coverage WHERE id = 1').fetchone()[0]
            count = db.execute('SELECT COUNT(*) FROM activity WHERE day BETWEEN ? AND ?',
                               (day - 6, day)).fetchone()[0]
            return {'active_users': count, 'active_days': min(7, max(1, day - start + 1))}


weekly_activity = WeeklyActivity(os.path.join(DATA_DIR, 'weekly_activity.db'))
