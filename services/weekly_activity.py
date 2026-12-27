"""同机共享的近七日活跃。账号仅保留最近一次活跃日，逐日趋势仅保留总数。"""
from contextlib import closing, contextmanager
from datetime import date
from functools import lru_cache
import hashlib
import os
import sqlite3

from constants import DATA_DIR


HISTORY_DAYS = 14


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
            # 同一事务内完成结构升级、换日和计数初始化，避免其他进程的写入被重复统计。
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS activity (digest BLOB PRIMARY KEY, day INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS coverage (id INTEGER PRIMARY KEY, start INTEGER NOT NULL)')
            db.execute('INSERT OR IGNORE INTO coverage VALUES (1, ?)', (day,))
            db.execute('CREATE TABLE IF NOT EXISTS daily (day INTEGER PRIMARY KEY, count INTEGER NOT NULL)')
            # 只在新账号写入或活跃日向前推进时累加，滚动升级期间旧进程的写入也在同一事务内统计。
            db.execute("""CREATE TRIGGER IF NOT EXISTS daily_on_insert AFTER INSERT ON activity
                          BEGIN UPDATE daily SET count = count + 1 WHERE day = NEW.day; END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS daily_on_update AFTER UPDATE OF day ON activity
                          WHEN NEW.day > OLD.day
                          BEGIN UPDATE daily SET count = count + 1 WHERE day = NEW.day; END""")
            # 迟到的请求不能把缺失日期补成零。
            latest = db.execute('SELECT MAX(day) FROM daily').fetchone()[0]
            if latest is not None and latest >= day:
                return
            # 旧进程可能已跨日，最后活跃日只能还原最新一天，不能反推更早的趋势。
            day, count = db.execute(
                'SELECT day, COUNT(*) FROM activity WHERE day >= ? GROUP BY day ORDER BY day DESC LIMIT 1',
                (day,)).fetchone() or (day, 0)
            db.execute('DELETE FROM activity WHERE day < ?', (day - 6,))
            db.execute('DELETE FROM daily WHERE day < ?', (day - HISTORY_DAYS,))
            db.execute('INSERT INTO daily VALUES (?, ?)', (day, count))

    def record(self, username, day):
        self._record(hashlib.sha256(username.encode('utf-8')).digest(), day)

    @lru_cache(maxsize=16384)
    def _record(self, digest, day):
        # 过期请求不能重新引入已清理的摘要，跨进程重复或倒序写入不会增加日计数。
        self._prepare(day)
        with self._connect() as db:
            db.execute(
                'INSERT INTO activity SELECT ?, ? WHERE ? >= (SELECT MAX(day) - 6 FROM daily) '
                'ON CONFLICT(digest) DO UPDATE SET day = excluded.day WHERE excluded.day > activity.day',
                (digest, day, day))

    @staticmethod
    def _weekly(db, day):
        start = db.execute('SELECT start FROM coverage WHERE id = 1').fetchone()[0]
        count = db.execute('SELECT COUNT(*) FROM activity WHERE day BETWEEN ? AND ?',
                           (day - 6, day)).fetchone()[0]
        return {'active_users': count, 'active_days': min(7, max(1, day - start + 1))}

    def snapshot(self, day):
        self._prepare(day)
        with self._connect() as db:
            return self._weekly(db, day)

    def admin_snapshot(self, day):
        """按北京日期升序返回此前 14 个完整自然日，未采集的日期保留为空。"""
        self._prepare(day)
        with self._connect() as db:
            db.execute('BEGIN')
            weekly = self._weekly(db, day)
            counts = dict(db.execute('SELECT day, count FROM daily WHERE day >= ? AND day < ?',
                                     (day - HISTORY_DAYS, day)))
        return {
            'weekly': weekly,
            'daily': [{'date': date.fromordinal(d).isoformat(), 'count': counts.get(d)}
                      for d in range(day - HISTORY_DAYS, day)],
        }


weekly_activity = WeeklyActivity(os.path.join(DATA_DIR, 'weekly_activity.db'))
