"""离线复测首页日程、实验上传清理和队列领取。每个版本单独启动进程。

python tests/bench_sqlite_requests.py --source /tmp/before > before.json
python tests/bench_sqlite_requests.py --source . --compare before.json > after.json
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import ceil
import os
from pathlib import Path
import socket
import sqlite3
from statistics import median
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch


NOW = datetime(2026, 9, 7, 7, 0, tzinfo=timezone(timedelta(hours=8)))
EPOCH = int(NOW.timestamp())
HISTORY = 30_000
QUEUED = 1_000


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def latency(samples):
    return dict(count=len(samples), p50_ms=round(median(samples), 4),
                p95_ms=round(sorted(samples)[ceil(.95 * len(samples)) - 1], 4))


def measure_home(database):
    from flask import Flask
    from routes.data_routes import data_bp
    from services import urp_service
    from services.user_service import bind_user

    app = Flask(__name__)
    app.testing = True
    database.init_database_connections(app)
    app.register_blueprint(data_bp)
    client = app.test_client()
    bind_user('demo-device', 'student', 'synthetic')
    account = Path('user_data/student')
    account.mkdir(parents=True, exist_ok=True)
    courses = [{'课程名': '程序设计', '课程号': 'A1', '星期': 1, '节次': 1, '节数': 2, '位置': '一教101'},
               {'课程名': '高等数学', '课程号': 'A2', '星期': 1, '节次': 5, '节数': 2, '位置': '二教202'}]
    schedule = {str(w): courses for w in range(1, 17)}
    exams = {'2': [{'课程': '大学英语', '考试星期': '1', '考试时间': '08:30-10:30', '位置': '三教303'}]}
    for name, data in [('schedule', schedule), ('exams', exams)]:
        path = account / f'{name}.json'
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        os.utime(path, (EPOCH, EPOCH))

    def query():
        return client.get('/api/urgent_event', headers={'X-Device-ID': 'demo-device'})

    original = database._connect_sqlite
    opens = 0

    def counted(*args, **kwargs):
        nonlocal opens
        opens += 1
        return original(*args, **kwargs)

    times = []
    with patch.object(urp_service, 'datetime', FixedClock):
        for _ in range(20):
            response = query()
        expected = response.get_json()
        event = expected['event']
        assert response.status_code == 200 and expected['success']
        assert event['current_week'] == 1 and not event['study_unavailable']
        assert event['next']['title'] == '程序设计' and event['upcoming_exams'][0]['title'] == '大学英语'
        with patch.object(database, '_connect_sqlite', counted):
            for _ in range(500):
                start = perf_counter()
                response = query()
                times.append((perf_counter() - start) * 1000)
                assert response.status_code == 200 and response.get_json() == expected
    return dict(**latency(times), opens=opens, opens_per_request=opens / len(times), response=expected)


def seed_tasks(database, count, status):
    def rows():
        for i in range(count):
            task_id = f'{i + (HISTORY if status == "queued" else 0):032x}'
            created = EPOCH * 1000 - (count - i) * 1000
            slot = task_id if status == 'queued' else None
            yield task_id, task_id, status, slot, created, created

    with database.get_db() as conn:
        conn.executemany("""INSERT INTO lab_upload_tasks
            (task_id,username,device_id,semester,task_key,kind,report_filename,status,active_slot,
             message,error_detail,result_json,worker_host,created_at,updated_at)
            VALUES (?, 'student', 'demo-device', '2026', ?, 'report', 'sample.pdf', ?, ?,
                    '', '', '', 'demo-host', ?, ?)""", rows())


def measure_queue(database):
    from services import lab_upload_queue as queue

    seed_tasks(database, HISTORY, 'succeeded')
    cleanup, claims = [], []
    with patch.object(queue, '_HOST_ID', 'demo-host'):
        # 保留期内没有任务应被删除。测量每轮真实的定时扫描和事务开销。
        for i in range(55):
            start = perf_counter()
            result = queue.cleanup_stale_tasks_and_staging(now=EPOCH)
            elapsed = (perf_counter() - start) * 1000
            assert result == dict(recovered_tasks=0, pruned_rows=0, removed_staging_entries=0)
            if i >= 5:
                cleanup.append(elapsed)
        seed_tasks(database, QUEUED, 'queued')
        # 队列逐步缩短。计时只覆盖领取和提交，绝不启动线程或执行上传。
        for i in range(QUEUED):
            start = perf_counter()
            task = queue.claim_next_task(now=EPOCH)
            claims.append((perf_counter() - start) * 1000)
            assert task['task_id'] == f'{HISTORY + i:032x}' and task['status'] == 'uploading'
            assert task['lease_until'] == EPOCH + queue.TASK_LEASE_SECONDS and task['worker_pid'] == os.getpid()
        assert queue.claim_next_task(now=EPOCH) is None
    digest = hashlib.sha256()
    with database.get_db() as conn:
        counts = dict(conn.execute('SELECT status, count(*) FROM lab_upload_tasks GROUP BY status').fetchall())
        assert counts == {'succeeded': HISTORY, 'uploading': QUEUED}
        for row in conn.execute('SELECT * FROM lab_upload_tasks ORDER BY task_id'):
            record = dict(row)
            # 独立进程的 PID 不同，先核对归属，再统一表示。
            if record['status'] == 'uploading':
                assert record['worker_pid'] == os.getpid()
                record['worker_pid'] = 'self'
            digest.update(json.dumps(record, sort_keys=True).encode())
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    return dict(cleanup=latency(cleanup), claims=latency(claims), counts=counts, sha256=digest.hexdigest())


def offline(*args, **kwargs):
    raise RuntimeError('离线基准禁止访问外部服务')


def run():
    from cryptography.fernet import Fernet
    os.environ['URP_CREDENTIAL_KEY'] = Fernet.generate_key().decode()
    config = {'semester_start': NOW.date().isoformat(),
              'database': {'type': 'sqlite', 'sqlite_path': 'data/demo.db'}}
    Path('data').mkdir(exist_ok=True)
    Path('data/config.json').write_text(json.dumps(config), encoding='utf-8')
    import database
    database.init_db()
    return dict(sqlite=sqlite3.sqlite_version, home=measure_home(database), queue=measure_queue(database))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--compare', type=Path)
    args = parser.parse_args()
    if not __debug__ or not (args.source / 'database.py').is_file():
        parser.error('请指定项目源码目录，并启用 assert')
    baseline = json.loads(args.compare.read_text()) if args.compare else None
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.source.resolve()))
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as folder, patch.object(socket.socket, 'connect', offline), \
            patch.object(socket.socket, 'connect_ex', offline), patch.object(socket, 'getaddrinfo', offline):
        try:
            os.chdir(folder)
            report = run()
        finally:
            os.chdir(cwd)
    if baseline is not None:
        assert baseline['sqlite'] == report['sqlite']
        assert baseline['home']['response'] == report['home']['response'], '首页日程响应变化'
        assert baseline['queue']['sha256'] == report['queue']['sha256'], '队列最终状态变化'
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
