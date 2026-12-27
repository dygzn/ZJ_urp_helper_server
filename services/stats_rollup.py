"""只读统计。按当前快照核对输入，复用未变化数据块的汇总，不给支付或登录增加写入。"""
from contextlib import contextmanager
from itertools import islice
import os
from pathlib import Path
import sqlite3
from threading import Lock


def batches(rows, size=256):
    stream = iter(rows)
    while block := tuple(islice(stream, size)):
        yield block


def table_blocks(conn, sql, columns):
    """SQLite 游标直接生成定序元组，MySQL 字典按相同列序投影。"""
    cursor = conn.execute(sql)
    if isinstance(cursor, sqlite3.Cursor):
        cursor.row_factory = None
        while rows := cursor.fetchmany(256):
            yield tuple(rows)
    else:
        yield from batches(tuple(row[key] for key in columns) for row in cursor)


class _Reader:
    """data_version 只能在同一连接上比较。每进程最多保留一个不持事务的只读连接。"""

    def __init__(self):
        self.lock = Lock()
        self.identity = None
        self.connection = None
        self.version = None
        self.values = {}

    def close(self):
        if self.connection is not None:
            self.connection.close()
        self.connection = self.identity = self.version = None
        self.values.clear()

    def unchanged(self, path):
        info = path.stat()
        identity = os.getpid(), path, info.st_dev, info.st_ino
        if identity != self.identity:
            self.close()
            self.connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.05, check_same_thread=False)
            self.connection.row_factory = sqlite3.Row
            self.identity = identity
        version = self.connection.execute('PRAGMA data_version').fetchone()[0]
        if version != self.version:
            self.values.clear()
            self.version = version
            return False
        return True


_reader = _Reader()


@contextmanager
def stats_snapshot(conn):
    """调用方连接仍是唯一业务读取来源，监视连接只比较两次提交版本。"""
    if not isinstance(conn, sqlite3.Connection) or conn.in_transaction:
        yield {}
        return
    path = conn.execute('PRAGMA database_list').fetchone()[2]
    conn.execute('BEGIN')
    locked = path and _reader.lock.acquire(blocking=False)
    try:
        if not locked:
            yield {}
            return
        try:
            # BEGIN 是延迟事务。先取代次，在主连接上锁定快照，再确认期间没有并发提交。
            path = Path(path)
            _reader.unchanged(path)
            conn.execute('PRAGMA schema_version').fetchone()
            reuse = _reader.unchanged(path)
        except (OSError, sqlite3.Error):
            _reader.close()
            reuse = False
        yield _reader.values if reuse else {}
    finally:
        if locked:
            _reader.lock.release()
        # 只结束自己开启的只读事务，避免复用连接时继续看到旧快照。
        conn.rollback()
