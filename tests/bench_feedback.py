"""离线 Flask 首批对照。python tests/bench_feedback.py [旧版源码目录] [--mysql-socket 专用临时实例套接字]。"""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta
import getpass
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch


def measure(client, count, admin, paged, rounds):
    path = '/api/admin/feedback' if admin else '/api/feedback'
    headers = {'X-Admin-Key': 'offline'} if admin else {'X-Device-ID': 'offline'}
    if not admin and paged:
        # 新版页面在首批请求中同时读取未读提示。旧服务会忽略这个请求头。
        headers['X-Feedback-Summary'] = '1'
    field = 'feedbacks' if admin else 'public_feedbacks'
    query = {'page_size': 20} if paged else {}
    elapsed = []
    for n in range(rounds + 2):
        start = perf_counter_ns()
        response = client.get(path, headers=headers, query_string=query)
        body = response.data
        ms = (perf_counter_ns() - start) / 1e6
        assert response.status_code == 200
        if n >= 2:
            elapsed.append(ms)
    result = {'bytes': len(body), 'p50_ms': round(median(elapsed), 3), 'rows': len(response.json[field]),
              'samples_ms': [round(t, 3) for t in elapsed]}
    assert result['rows'] == (min(20, count) if paged else count)
    if 'feedback_summary' in response.json:
        summary = response.json['feedback_summary']
        assert summary['account'] == 'reader' and summary['unread_count'] == 0
        result['includes_summary'] = True
    # 在计时以外顺序遍历，首批及后续各批的每个旧字段、顺序、回复均须一致。
    digest = hashlib.sha256()
    seen = 0
    while True:
        data = response.json
        assert data['success'] and not data.get('my_feedbacks') and data[field]
        for row in data[field]:
            assert row['id'] == count - seen and row.pop('reply_count', 1) == len(row['replies']) == 1
            digest.update(json.dumps(row, sort_keys=True).encode())
            seen += 1
        if not paged:
            break
        cursor = data['next'] if admin else data['pages']['public']['next']
        if not cursor:
            break
        query['cursor'] = cursor
        if not admin:
            query['scope'] = 'public'
            headers.pop('X-Feedback-Summary', None)
        response = client.get(path, headers=headers, query_string=query)
    assert seen == count
    result.update(verified=seen, sha256=digest.hexdigest())
    return result


def measure_pending(client, database, count, paged, rounds):
    """偶数帖最后由本人发言。一次真实写入使快照失效，紧接着重读相同结果。"""
    with database.get_db() as conn:
        conn.execute("UPDATE feedback_replies SET device_id='device', username='writer' WHERE (id & 1) = 0")
    headers = {'X-Admin-Key': 'offline'}
    query = {'page_size': 20, 'filter': 'pending'} if paged else {}
    cold, warm = [], []
    for n in range(rounds + 2):
        with database.get_db() as conn:
            # 修改不返回给客户端的字段，避免改动比较内容或排序。
            conn.execute('UPDATE feedbacks SET device_id = ? WHERE id = 1', (f'device-{n}',))
        for series in (cold, warm):
            start = perf_counter_ns()
            response = client.get('/api/admin/feedback', headers=headers, query_string=query)
            body = response.data
            ms = (perf_counter_ns() - start) / 1e6
            assert response.status_code == 200
            if n >= 2:
                series.append(ms)
            rows = response.json['feedbacks']
            assert len(rows) == (20 if paged else count)
            pending = [r for r in rows if r['needs_reply']]
            assert [r['id'] for r in pending[:20]] == list(range(count, count - 40, -2))
    result = {'bytes': len(body), 'rows': len(rows), 'cold_p50_ms': round(median(cold), 3),
              'warm_p50_ms': round(median(warm), 3), 'cold_samples_ms': [round(t, 3) for t in cold],
              'warm_samples_ms': [round(t, 3) for t in warm]}
    digest = hashlib.sha256()
    seen = 0
    while True:
        data = response.json
        for row in data['feedbacks']:
            if not paged and not row['needs_reply']:
                continue
            assert row['needs_reply'] and row['id'] == count - 2 * seen
            assert row.pop('reply_count', 1) == len(row['replies']) == 1
            digest.update(json.dumps(row, sort_keys=True).encode())
            seen += 1
        if not paged or not data['next']:
            break
        query['cursor'] = data['next']
        response = client.get('/api/admin/feedback', headers=headers, query_string=query)
    assert seen == count // 2
    result.update(verified=seen, sha256=digest.hexdigest())
    with database.get_db() as conn:
        conn.execute("UPDATE feedback_replies SET device_id='admin', username='管理员' WHERE (id & 1) = 0")
    return result


def worker(source, paged, rounds, socket, user):
    sys.path.insert(0, str(source))
    from flask import Flask
    import database
    from routes.misc_routes import misc_bp

    app = Flask(__name__)
    app.testing = True
    database.init_database_connections(app)
    app.register_blueprint(misc_bp)
    with ExitStack() as stack, \
            patch('auth.get_admin_key', return_value='offline'), \
            patch('auth.get_user_by_device', return_value={'device_id': 'offline', 'username': 'reader', 'bind_time': 'now'}):
        if socket:
            from helpers.bench_mysql import mysql_database
            server = stack.enter_context(mysql_database(socket, user, pool_size=8))
        else:
            server = 'sqlite'
            config = {'database': {'type': 'sqlite', 'sqlite_path': str(Path.cwd() / 'feedback.db')}}
            stack.enter_context(patch.object(database, 'get_config', return_value=config))
        database.init_db()
        # 首批未读摘要会在事务内复核绑定，使用和模拟身份一致的测试记录。
        with database.get_db() as conn:
            conn.execute("""INSERT INTO user_account (username, password, registered_at, last_bind_time, archived_at)
                            VALUES ('reader', '', 'now', 'now', 'now')""")
            conn.execute("""INSERT INTO users (device_id, username, password, bind_time)
                            VALUES ('offline', 'reader', '', 'now')""")
        client = app.test_client()
        previous, report = 0, {}
        for count in [50, 1000, 5000]:
            times = [(i, (datetime(2026, 1, 1) + timedelta(seconds=i)).isoformat())
                     for i in range(previous + 1, count + 1)]
            with database.get_db() as conn:
                conn.executemany("INSERT INTO feedbacks VALUES(?,'device','writer',?,'public',?)",
                                 [(i, '课表更新后仍显示上周的教室。' * 6, t) for i, t in times])
                conn.executemany("INSERT INTO feedback_replies VALUES(?,?,'admin','管理员',?,?)",
                                 [(i, i, '已检查，请重试。' * 3, t) for i, t in times])
            report[count] = {key: measure(client, count, admin, paged, rounds)
                             for key, admin in [('student', False), ('admin', True)]}
            report[count]['pending'] = measure_pending(client, database, count, paged, rounds)
            previous = count
    print(json.dumps({'server': server, 'sizes': report}))


def compare(before, after, rounds, socket, user):
    report = {'rounds': rounds, 'warmup': 2}
    extra = ['--mysql-socket', str(socket.resolve()), '--mysql-user', user] if socket else []
    for label, source in [('before', before), ('after', after)]:
        with TemporaryDirectory(prefix='urp-feedback-') as temp:
            run = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), str(source),
                                  '--worker', label, '--rounds', str(rounds), *extra],
                                 cwd=temp, stdout=subprocess.PIPE, text=True, check=True)
            data = json.loads(run.stdout.splitlines()[-1])
            assert report.setdefault('server', data['server']) == data['server']
            report[label] = data['sizes']
    for size, baseline in report['before'].items():
        for side, sample in baseline.items():
            assert sample['sha256'] == report['after'][size][side]['sha256']
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1]
    parser.add_argument('source', type=Path, nargs='?', default=root)
    parser.add_argument('--rounds', type=int, default=9)
    parser.add_argument('--mysql-socket', type=Path)
    parser.add_argument('--mysql-user', default=getpass.getuser())
    parser.add_argument('--worker', choices=['before', 'after'], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rounds < 1 or not __debug__ or not (args.source / 'routes/misc_routes.py').is_file():
        parser.error('需要正整数轮次、有效源码目录和启用 assert')
    if args.worker:
        worker(args.source.resolve(), args.worker == 'after', args.rounds, args.mysql_socket, args.mysql_user)
    else:
        compare(args.source.resolve(), root, args.rounds, args.mysql_socket, args.mysql_user)
