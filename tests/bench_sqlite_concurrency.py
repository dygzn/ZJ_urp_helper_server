"""离线 SQLite 对照，每个版本单独启动进程。只在临时目录建库。

python tests/bench_sqlite_concurrency.py --source /tmp/before > before.json
python tests/bench_sqlite_concurrency.py --source . --compare before.json > after.json
另加 --wal 在初始化后离线切换日志。旧版用 PRAGMA，新版用维护工具。

每次事务调用 get_db 一次，不复用 Flask 请求内连接。吞吐取各轮中位数，
不计建库和事后 checkpoint。写事务包含连接、SQL、提交和关闭，另计 commit。
snapshot 强制同步，只用于量化读锁影响。cold 指每次新开连接，不清空系统文件缓存。
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import hashlib
from importlib.util import find_spec
import json
from math import ceil
import os
from pathlib import Path
import sqlite3
from statistics import median
import sys
import tempfile
import threading
from time import perf_counter, sleep
from typing import NamedTuple


# 读线程数、每线程查询数、单写线程提交数、强制读写重叠时保留快照的秒数。
CASES = {
    'mixed': (5, 192, 96, 0),
    'snapshot': (1, 96, 96, .002),
    'read_only': (6, 176, 0, 0),
    'cold': (1, 256, 0, 0),
}
USERS = [(f'd{i:04}', f'u{i:04}') for i in range(2048)]


class Sample(NamedTuple):
    times: list
    errors: list
    digest: str
    commits: list


def measure(database, name, path, switch):
    readers, count, writes, hold = CASES[name]
    config = {'database': {'type': 'sqlite', 'sqlite_path': str(path)}}
    database.init_db(config)
    if switch == 'maintenance':
        from services.sqlite_maintenance import set_journal_mode
        set_journal_mode(str(path), 'wal')
    elif switch == 'pragma':
        with database.get_db(config) as conn:
            conn.execute('PRAGMA journal_mode=WAL').fetchone()
    with database.get_db(config) as conn:
        conn.executemany("INSERT INTO users(device_id, username, password, bind_time) VALUES (?, ?, '', '0')",
                         USERS)
        conn.execute("INSERT INTO announcements(title, content, create_time) VALUES ('test', 'test', '0')")
    with database.get_db(config) as conn:
        journal = conn.execute('PRAGMA journal_mode').fetchone()[0]
        if switch and journal != 'wal':
            raise RuntimeError('无法开启 WAL')
        if conn.execute('PRAGMA synchronous').fetchone()[0] != 2:
            raise RuntimeError('需要 SQLite synchronous=FULL 才能比较')
    threads = readers + int(bool(writes))
    ready = threading.Barrier(threads + 1)
    overlap = threading.Barrier(threads, timeout=10) if hold else None

    def work(worker):
        writer = worker == readers
        times, errors, commits = [], [], []
        digest = hashlib.sha256()
        ready.wait(timeout=10)
        for i in range(writes if writer else count):
            device, username = USERS[worker * count + i]
            try:
                if overlap:
                    overlap.wait()
                start = perf_counter()
                with database.get_db(config) as conn:
                    if writer:
                        conn.execute('INSERT INTO user_read_announcements(device_id, announcement_id, read_time) '
                                     'VALUES (?, 1, ?)', (device, str(i)))
                        if overlap:
                            overlap.wait()
                        # 单测 commit 本身，另保留含开关连接的端到端时间。
                        commit_start = perf_counter()
                        conn.commit()
                        commits.append((perf_counter() - commit_start) * 1000)
                    else:
                        if overlap:
                            conn.execute('BEGIN')
                        row = conn.execute('SELECT username FROM users WHERE device_id=?', (device,)).fetchone()
                        if overlap:
                            # 读事务已拿到快照，写事务已完成 INSERT。仅压力组强制两者同时就绪。
                            overlap.wait()
                            sleep(hold)
                times.append((perf_counter() - start) * 1000)
                if not writer:
                    if not row or row[0] != username:
                        raise ValueError('设备查询结果有误')
                    digest.update(row[0].encode())
            except (sqlite3.Error, threading.BrokenBarrierError) as exc:
                errors.append(f'{type(exc).__name__}: {exc}')
                if overlap:
                    overlap.abort()
                    break
        return Sample(times, errors, digest.hexdigest(), commits)

    # 并发组保留一个空闲连接观察 checkpoint，冷连接组每次关闭最后一个连接。
    checkpoint = None
    with (closing(sqlite3.connect(path)) if name != 'cold' else nullcontext()) as observer:
        if observer:
            observer.execute('SELECT count(*) FROM users').fetchone()
        with ThreadPoolExecutor(max_workers=threads) as pool:
            jobs = [pool.submit(work, t) for t in range(threads)]
            start = perf_counter()
            ready.wait(timeout=10)
            results = [job.result() for job in jobs]
            elapsed = perf_counter() - start
        if observer and journal == 'wal':
            checkpoint = observer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
    with closing(sqlite3.connect(path)) as check:
        rows = check.execute('SELECT device_id, announcement_id, read_time, never_show '
                             'FROM user_read_announcements ORDER BY device_id').fetchall()
        expected = [(USERS[readers * count + i][0], 1, str(i), 0) for i in range(writes)]
        valid = (rows == expected and check.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                 and check.execute('SELECT device_id, username FROM users ORDER BY device_id').fetchall() == USERS
                 and checkpoint in (None, (0, 0, 0)))
    reads = [ms for r in results[:readers] for ms in r.times]
    transactions = results[-1].times if writes else []
    errors = [error for r in results for error in r.errors]
    valid = valid and len(reads) == readers * count and len(transactions) == writes
    signature = hashlib.sha256(json.dumps(([r.digest for r in results], rows)).encode()).hexdigest()
    return dict(journal=journal, checkpoint=checkpoint, valid=valid, errors=errors, signature=signature,
                ops_s=(len(reads) + len(transactions)) / elapsed, reads=reads, writes=transactions,
                commits=results[-1].commits)


def latency(samples):
    if not samples:
        return {'count': 0}
    return dict(count=len(samples), p50_ms=round(median(samples), 4),
                p95_ms=round(sorted(samples)[ceil(.95 * len(samples)) - 1], 4))


def run(database, args):
    switch = None
    if args.wal:
        switch = 'maintenance' if find_spec('services.sqlite_maintenance') else 'pragma'
    report = dict(sqlite=sqlite3.sqlite_version, synchronous='FULL', switch=switch, rounds=args.rounds, scenarios={})
    for name, params in CASES.items():
        runs = [measure(database, name, Path.cwd() / f'{name}-{r}.db', switch) for r in range(args.rounds)]
        errors = [error for run in runs for error in run['errors']]
        rates = [round(r['ops_s'], 2) for r in runs]
        report['scenarios'][name] = dict(
            params=list(params), journal=runs[0]['journal'], checkpoints=[r['checkpoint'] for r in runs],
            valid=all(r['valid'] and r['signature'] == runs[0]['signature']
                      and r['journal'] == runs[0]['journal'] for r in runs),
            signature=runs[0]['signature'], failures=len(errors), first_error=next(iter(errors), None),
            ops_s=median(rates), rates=rates,
            reads=latency([ms for r in runs for ms in r['reads']]),
            writes=latency([ms for r in runs for ms in r['writes']]),
            commits=latency([ms for r in runs for ms in r['commits']]))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--rounds', default=3, type=int)
    parser.add_argument('--wal', action='store_true')
    parser.add_argument('--compare', type=Path)
    args = parser.parse_args()
    if args.rounds < 1 or not (args.source / 'database.py').is_file():
        parser.error('请指定有效源码目录和正整数轮次')
    baseline = json.loads(args.compare.read_text()) if args.compare else None
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.source.resolve()))
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.chdir(folder)
            import database
            report = run(database, args)
        finally:
            os.chdir(cwd)
    print(json.dumps(report, indent=2))
    for name, result in report['scenarios'].items():
        if result['failures'] or not result['valid']:
            sys.exit(f'{name} 数据或 checkpoint 异常')
        if baseline is not None:
            before = baseline['scenarios'][name]
            if (any(baseline[key] != report[key] for key in ('sqlite', 'synchronous', 'rounds'))
                    or any(before[key] != result[key] for key in ('params', 'signature', 'valid', 'failures'))):
                sys.exit(f'{name} 负载或业务结果不一致')


if __name__ == '__main__':
    main()
