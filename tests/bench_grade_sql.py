"""离线对照。运行 .venv/bin/python tests/bench_grade_sql.py 旧版源码目录 --rounds 20。"""
import argparse
import hashlib
import json
from math import ceil
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch


TERM = '2026-2027-1'
NOW = 1798500000
WARMUP = 3
USERS = 2000


def fixture(db, database, alerts):
    db.row_factory = sqlite3.Row
    database._create_schema_sqlite(db)
    database._create_grade_alert_schema(db, 'sqlite')
    database._create_indexes(db)
    db.executemany("INSERT INTO grade_alert_subscriptions (username,state,baseline_ready,created_at,updated_at) "
                   "VALUES (?,'active',1,'','')", ((f'user{i}',) for i in range(USERS)))
    db.executemany("INSERT INTO grade_alert_courses VALUES (?,?,?,?,?,'','')",
                   ((f'user{i}', TERM, f'cno:{k}|{i // 40}', str(k), str(i // 40))
                    for i in range(USERS) for k in range(6)))
    old, fresh = alerts._now_iso(NOW - 60 * 86400), alerts._now_iso(NOW)
    db.executemany(
        "INSERT INTO grade_alert_baselines (username,semester,course_key,course_no,course_seq,course_name,"
        "score,score_hash,first_seen_at,updated_at) VALUES (?,?,?,?,?,?,'80','hash','',?)",
        ((f'user{i}', TERM, f'cno:{k}|{i // 40}', str(k), str(i // 40), str(k), fresh if i % 5 == 0 else old)
         for i in range(USERS) for k in range(i % 3, 12)),
    )
    db.commit()


def digest(rows):
    return hashlib.sha256(json.dumps([tuple(row) for row in rows]).encode()).hexdigest()


def measure(operation, rounds):
    timings = []
    for _ in range(WARMUP + rounds):
        start = perf_counter_ns()
        operation()
        timings.append((perf_counter_ns() - start) / 1e6)
    durations = sorted(timings[WARMUP:])
    return {'p50_ms': round(median(durations), 5), 'p95_ms': round(durations[ceil(.95 * rounds) - 1], 5)}


def worker(source, rounds):
    sys.path.insert(0, str(source))
    import database
    from services import grade_alert_service as alerts

    db = sqlite3.connect(':memory:')
    fixture(db, database, alerts)
    items = [alerts.NormalizedGradeItem(TERM, f'cno:{k}|0', str(k), '0', str(k), '2', '80', 'hash', 'current')
             for k in range(2)]

    def fanout():
        db.execute('BEGIN IMMEDIATE')
        count = alerts.enqueue_fanout_for_detected(db, 'user0', TERM, items, now_ts=NOW)
        db.rollback()
        if count != 39:
            raise AssertionError(f'复查任务数量异常 {count}')

    result = {'fanout': measure(fanout, rounds)}
    # 另跑一次保存全部任务字段，用于比对目标、顺序、时间、状态和重试参数。
    with db:
        db.execute('BEGIN IMMEDIATE')
        alerts.enqueue_fanout_for_detected(db, 'user0', TERM, items, now_ts=NOW)
    result['tasks_sha256'] = digest(db.execute('SELECT * FROM grade_alert_fanout_tasks ORDER BY id'))

    def cleanup():
        return alerts.cleanup_grade_alert_records(now_ts=NOW, retention_days=30)

    with patch.object(alerts, 'get_db', new=lambda: db):
        result['first_cleanup'] = cleanup()
        result['cleanup_repeat'] = measure(cleanup, rounds)
        before = db.total_changes
        result['repeat_cleanup'] = cleanup()
        result['repeat_writes'] = db.total_changes - before
    result['baselines_sha256'] = digest(db.execute('SELECT * FROM grade_alert_baselines ORDER BY rowid'))
    result['baselines'] = db.execute('SELECT COUNT(*) FROM grade_alert_baselines').fetchone()[0]
    db.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--rounds', type=int, default=20)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('轮数必须为正数')
    if args.worker:
        print(json.dumps(worker(args.source.resolve(), args.rounds)))
        return
    script = Path(__file__).resolve()
    report = dict(users=USERS, courses=USERS * 6, warmup=WARMUP, rounds=args.rounds)
    for label, source in [('before', args.source.resolve()), ('after', script.parents[1])]:
        with TemporaryDirectory() as tmp:
            run = subprocess.run([sys.executable, '-IB', str(script), str(source), '--worker', '--rounds', str(args.rounds)],
                                 cwd=tmp, check=True, text=True, stdout=subprocess.PIPE)
            report[label] = json.loads(run.stdout)
    for key in ('tasks_sha256', 'baselines_sha256', 'baselines', 'first_cleanup', 'repeat_cleanup'):
        if report['before'][key] != report['after'][key]:
            raise AssertionError(f'新旧结果不一致 {key}')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
