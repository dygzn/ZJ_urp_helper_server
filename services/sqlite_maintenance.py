"""本机 SQLite 业务库的日志模式和检查点检查。仅在显式调用时操作指定的现有文件。"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def _connect(path, *, readonly=False):
    uri = Path(path).resolve().as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    return sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)


def inspect_database(path, *, checkpoint=False):
    """默认只读状态。PASSIVE 只将能安全写回的页面写回主库，不等待现有读者。"""
    with closing(_connect(path, readonly=not checkpoint)) as conn:
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        info = {
            'journal_mode': mode,
            'synchronous': conn.execute('PRAGMA synchronous').fetchone()[0],
            'page_size': conn.execute('PRAGMA page_size').fetchone()[0],
            'wal_autocheckpoint': conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0],
        }
        if checkpoint and mode == 'wal':
            busy, frames, completed = conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            info.update(busy=busy, wal_frames=frames, checkpointed_frames=completed)
        return info


def set_journal_mode(path, mode):
    """在停写维护窗口切换，遇到活动事务或文件系统限制时明确报错。"""
    modes = {'wal': 'PRAGMA journal_mode=WAL', 'delete': 'PRAGMA journal_mode=DELETE'}
    if mode not in modes:
        raise ValueError('只支持 wal 或 delete')
    with closing(_connect(path)) as conn:
        if conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise RuntimeError('数据库完整性检查失败，未切换日志模式')
        actual = conn.execute(modes[mode]).fetchone()[0]
        if actual != mode:
            raise RuntimeError(f'未切换日志模式，当前为 {actual}')
    return inspect_database(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'checkpoint', 'wal', 'delete'])
    parser.add_argument('--path', type=Path, required=True, help='已有 SQLite 业务库的路径')
    args = parser.parse_args()
    if args.action in ('wal', 'delete'):
        result = set_journal_mode(args.path, args.action)
    else:
        result = inspect_database(args.path, checkpoint=args.action == 'checkpoint')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
