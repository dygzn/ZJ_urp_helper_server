"""离线基准。分别对旧、新源码运行本脚本，以 --compare 校验已有 JSON 的完整计划摘要。"""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import random
import socket
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch


NOW = 1798500000
TERM = '2026-2027-1'
URL = 'https://example.invalid/'
INTERVAL = 900
LIMIT = 12
MIXED_CASES = 30


def iso(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':')).encode('ascii')).hexdigest()


def fixture(database, cookie_path, size, *, mixed_seed=None):
    mixed = mixed_seed is not None
    rng = random.Random(mixed_seed if mixed else 109)
    first_account = 8000000000 + ((mixed_seed + 1) * 100000 if mixed else 0)
    subscribers_per_section = 1 + mixed_seed % 12 if mixed else 10
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    database._create_grade_alert_schema(conn, 'sqlite')
    conn.execute('CREATE INDEX idx_grade_alert_sub_state ON grade_alert_subscriptions(state, last_checked_at)')
    conn.execute('CREATE INDEX idx_grade_alert_courses_group ON grade_alert_courses(semester_key, course_no, course_seq)')
    conn.execute('CREATE INDEX idx_grade_alert_fanout_due ON grade_alert_fanout_tasks(status, due_at)')
    users = []
    subscriptions = []
    initial = iso(5000)
    for i in range(size):
        username = f'guest{first_account}_{i}' if mixed and i % 13 == 0 else str(first_account + i)
        users.append(username)
        state = 'off' if mixed and i % 19 == 3 else 'active'
        baseline = 0 if mixed and i % 37 == 2 else 1
        checked = iso(100 if mixed and rng.random() < .12 else 3600)
        sentinel = None if rng.random() < .35 else iso(rng.randint(1, 50) * 300)
        next_check = iso(-300) if mixed and i % 17 == 1 else None
        subscriptions.append((username, state, baseline, checked, sentinel, next_check, TERM, initial, initial))
        if i % 5 == 0:
            path = cookie_path(username, URL)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    conn.executemany(
        'INSERT INTO grade_alert_subscriptions '
        '(username,state,baseline_ready,last_checked_at,last_sentinel_at,next_check_after,schedule_semester,created_at,updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?)', subscriptions,
    )
    for course in range(6):
        shuffled = users[:]
        rng.shuffle(shuffled)
        code = str(course)
        conn.executemany(
            'INSERT INTO grade_alert_courses VALUES (?,?,?,?,?,?,?)',
            ((name, TERM, code, code, str(i // subscribers_per_section), '模拟课程', initial)
             for i, name in enumerate(shuffled)
             if not mixed or (i % 8 and not name.endswith('0') and not name.startswith('guest'))),
        )
    conn.commit()
    return conn


def select_plan(scheduler, conn):
    return scheduler._select_sentinel_plan(conn, TERM, sentinel_interval=INTERVAL, now_ts=NOW, urp_url=URL)


def forbid_external_call(*_args, **_kwargs):
    raise RuntimeError('离线基准禁止访问外部服务')


def measure_idle_tick(scheduler, service, conn):
    # 最近检查过的订阅没有到期工作。覆盖存在的未变化课表和无课表的两种 mtime。
    users = [row['username'] for row in conn.execute('SELECT username FROM grade_alert_subscriptions ORDER BY username')]
    files = []
    for username in users[::3]:
        path = Path('user_data') / username / 'schedule.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}', encoding='utf-8')
        files.append((path.stat().st_mtime_ns, username))
    with conn:
        conn.execute('UPDATE grade_alert_subscriptions SET last_checked_at = ?', (iso(100),))
        conn.executemany('UPDATE grade_alert_subscriptions SET schedule_mtime_ns = ? WHERE username = ?', files)

    @contextmanager
    def get_db():
        with conn:
            yield conn

    transactions = Counter()

    def trace(sql):
        if sql.startswith(('BEGIN', 'COMMIT', 'ROLLBACK')):
            transactions[sql] += 1

    def skip_delivery(*, mail_transport, **_kwargs):
        if mail_transport is not forbid_external_call:
            raise RuntimeError('离线基准要求禁用邮件传输')
        return dict(sent=0, retried=0, bounced=0, cancelled=0)

    config = {'semester_start': '2026-09-07'}
    cfg = scheduler.SchedulerConfig(max_checks_per_tick=LIMIT, min_request_interval=0, night_multiplier=1)
    with patch.multiple(
        scheduler, get_db=get_db, get_config=lambda: config, get_current_urp_url=lambda: URL,
        is_grade_alert_service_available=lambda _: True, deliver_pending_emails=skip_delivery,
        _process_single_user_check=forbid_external_call,
    ), patch.multiple(service, get_db=get_db, get_config=lambda **_: config):
        conn.set_trace_callback(trace)
        start = perf_counter()
        try:
            summary = scheduler.run_scheduler_tick(
                scheduler_config=cfg, now_ts=NOW, urp_fetcher=forbid_external_call,
                mail_transport=forbid_external_call, sleep_fn=forbid_external_call,
            )
        finally:
            elapsed = (perf_counter() - start) * 1000
            conn.set_trace_callback(None)
    assert summary['acquired_lease'] and not summary.get('lease_lost'), summary
    assert all(summary[f'{role}_checks'] == 0 for role in ('fanout', 'personal', 'sentinel')), summary
    assert sum(count for sql, count in transactions.items() if sql.startswith('BEGIN')) == transactions['COMMIT']
    return dict(idle_tick_ms=elapsed, write_transactions=transactions['BEGIN IMMEDIATE'], schedules=len(files))


def sample(source, size):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    with patch.object(socket.socket, 'connect', forbid_external_call), \
            patch.object(socket.socket, 'connect_ex', forbid_external_call), \
            patch.object(socket, 'getaddrinfo', forbid_external_call):
        import database
        from services import grade_alert_scheduler as scheduler, grade_alert_service as service
        from urp.session_store import user_cookie_path

        if size == 0:
            plans = []
            for seed in range(MIXED_CASES):
                with closing(fixture(database, user_cookie_path, 17 + 3 * seed, mixed_seed=seed)) as conn:
                    plans.append(select_plan(scheduler, conn))
            return dict(cases=len(plans), sha256=digest(plans))
        with closing(fixture(database, user_cookie_path, size)) as conn:
            start = perf_counter()
            plan = select_plan(scheduler, conn)
            full_ms = (perf_counter() - start) * 1000

            # 旧调度器会先算完整计划。新调度器只取本轮最多可使用的 12 项。
            prefix = plan[:LIMIT]
            prefix_ms = full_ms
            if hasattr(scheduler, '_iter_sentinel_plan'):
                start = perf_counter()
                prefix = list(islice(scheduler._iter_sentinel_plan(
                    conn, TERM, sentinel_interval=INTERVAL, now_ts=NOW, urp_url=URL,
                ), LIMIT))
                prefix_ms = (perf_counter() - start) * 1000
                assert prefix == plan[:LIMIT]
            course_rows = conn.execute('SELECT COUNT(*) FROM grade_alert_courses').fetchone()[0]
            return dict(subscribers=size, course_rows=course_rows, cookie_files=len(range(0, size, 5)),
                        selected=len(plan), first_12=prefix, sha256=digest(plan), full_plan_ms=full_ms,
                        prefix_ms=prefix_ms, **measure_idle_tick(scheduler, service, conn))


IDENTITY_KEYS = ('subscribers', 'course_rows', 'cookie_files', 'schedules', 'selected', 'first_12', 'sha256')
SAMPLE_KEYS = ('full_plan_ms', 'prefix_ms', 'idle_tick_ms')


def identity(row):
    return {key: row[key] for key in IDENTITY_KEYS}


def run(args):
    def isolated_sample(size):
        command = [sys.executable, str(Path(__file__).resolve()), str(args.source), '--sample', str(size)]
        if args.work_dir:
            command.extend(['--work-dir', str(args.work_dir)])
        out = subprocess.check_output(command, text=True, timeout=180)
        return json.loads(out)

    report = dict(source=str(args.source), repeats=args.repeat, mixed=isolated_sample(0), sizes=[])
    for size in args.sizes:
        samples = [isolated_sample(size) for _ in range(args.repeat)]
        sequence = identity(samples[0])
        transactions = samples[0]['write_transactions']
        assert all(identity(row) == sequence and row['write_transactions'] == transactions for row in samples)
        timings = {key: [round(row[key], 3) for row in samples] for key in SAMPLE_KEYS}
        report['sizes'].append(dict(**sequence, write_transactions=transactions,
                                    median_ms={key: median(values) for key, values in timings.items()},
                                    samples_ms=timings))
    if args.compare:
        before = json.loads(args.compare.read_text(encoding='utf-8'))
        baseline_by_size = {row['subscribers']: identity(row) for row in before['sizes']}
        assert report['mixed'] == before['mixed'], '混合输入的完整计划摘要不同'
        for row in report['sizes']:
            assert identity(row) == baseline_by_size.get(row['subscribers']), f"{row['subscribers']} 人的完整计划摘要不同"
        report['matched_baseline'] = True
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', nargs='?', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--sizes', type=int, nargs='+', default=[300, 1500, 5000])
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--compare', type=Path, help='已保存的旧版 JSON 结果')
    parser.add_argument('--work-dir', type=Path, help='样本临时目录的父目录')
    parser.add_argument('--sample', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.source = args.source.resolve()
    if not __debug__ or not (args.source / 'services/grade_alert_scheduler.py').is_file():
        parser.error('请指定可用源码目录并开启 assert')
    if args.repeat < 1 or any(size < 1 for size in args.sizes):
        parser.error('人数和轮数必须为正整数')
    if args.sample is None:
        result = run(args)
    else:
        original = Path.cwd()
        with tempfile.TemporaryDirectory(dir=args.work_dir, prefix='grade-alert-') as folder:
            try:
                os.chdir(folder)
                result = sample(args.source, args.sample)
            finally:
                os.chdir(original)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
