"""离线对照后台两个只读路由，校验完整响应。用法见 README。"""
from datetime import datetime, timedelta
import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch


NOW = datetime.fromisoformat('2026-12-27T11:30:00+08:00')


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def seed(conn, size):
    def stamp(i):
        return (NOW - timedelta(days=i % 365, seconds=i)).isoformat()

    def name(i):
        return f'24{i % size:08d}'

    conn.executemany('INSERT INTO user_account VALUES (?, ?, ?, ?, ?)',
                     ((name(i), '', stamp(i), stamp(i), stamp(i)) for i in range(size)))
    conn.executemany('INSERT INTO users (device_id,username,password,bind_time) VALUES (?,?,?,?)',
                     ((f'd{i}', name(i), '', stamp(i)) for i in range(size)))
    conn.executemany('INSERT INTO orders (order_no,device_id,username,member_type,amount,status,create_time,pay_time) '
                     "VALUES (?, 'd', ?, ?, ?, 'paid', ?, ?)",
                     ((f'o{i}', name(i), 'basic' if i % 3 else 'advanced', '3.99' if i % 2 else '7.88',
                       stamp(i), stamp(i)) for i in range(size * 2)))
    conn.executemany('INSERT INTO invitation_earnings (username,order_no,invitee_username,amount,rate,create_time) '
                     "VALUES ('a',?,?, '0.05','0.1',?)", ((f'o{i}', name(i), stamp(i)) for i in range(size // 2)))
    conn.executemany('INSERT INTO invitation_milestone_rewards (username,milestone_id,amount,create_time) '
                     "VALUES (?, '1','0.10',?)", ((name(i),stamp(i)) for i in range(size // 10)))
    conn.executemany("INSERT INTO feedbacks (device_id,username,content,create_time) VALUES ('d',?,'test',?)",
                     ((name(i),stamp(i)) for i in range(size // 4)))
    conn.executemany("INSERT INTO feedback_replies (feedback_id,content,create_time) VALUES (?,'reply',?)",
                     ((i+1,NOW.isoformat()) for i in range(size // 8)))
    conn.executemany("INSERT INTO memberships VALUES (?, 'basic', ?, ?)",
                     ((name(i), (NOW + timedelta(days=i%30)).isoformat(),
                       (NOW - timedelta(days=170)).isoformat()) for i in range(0, size, 5)))


def measure(client, database, iterations):
    result = {}
    digest = hashlib.sha256()
    for case in ['first', 'unchanged', 'after_write']:
        for endpoint in ('overview', 'users'):
            times = []
            for n in range(1 if case == 'first' else iterations):
                if case == 'after_write':
                    with database.get_db() as conn:
                        if endpoint == 'overview':
                            conn.execute("UPDATE orders SET amount=? WHERE order_no='o0'", (str(6+n),))
                        else:
                            conn.execute('INSERT INTO user_account VALUES (?, ?, ?, ?, ?)',
                                         (f'user-{n}', '', NOW.isoformat(), '', ''))
                start = perf_counter_ns()
                response = client.get('/api/admin/' + endpoint, headers={'X-Admin-Key': 'bench-offline'})
                data = response.data
                times.append((perf_counter_ns() - start) / 1e6)
                payload = json.loads(data)
                assert response.status_code == 200 and payload['success']
                if endpoint == 'overview':
                    p = payload['data']['payments']
                    assert p['week']['after_rewards'] is not None
                    assert payload['data']['tasks']['feedback'] is not None
                digest.update(json.dumps(payload, sort_keys=True).encode())
            result[case + '_' + endpoint] = round(median(times), 3)
    return {'p50_ms': result, 'digest': digest.hexdigest()}


def run(size, iterations):
    from flask import Flask
    import database
    from routes import admin_routes
    from services import admin_overview

    Path('data/config.json').write_text(json.dumps({'database':{'type':'sqlite','sqlite_path':'data/fixture.db'}}))
    database.init_db()
    with database.get_db() as conn:
        seed(conn, size)
    app = Flask(__name__)
    app.testing = True
    database.init_database_connections(app)
    app.register_blueprint(admin_routes.admin_bp)
    with patch.object(admin_routes, 'datetime', Clock), patch('auth.get_admin_key', return_value='bench-offline'), \
            patch.object(admin_overview, '_routing', return_value=None):
        return measure(app.test_client(), database, iterations)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path, nargs='?', default=Path(__file__).resolve().parents[1])
    parser.add_argument('--size', type=int, default=5000)
    parser.add_argument('--iterations', type=int, default=12)
    parser.add_argument('--compare', type=Path)
    args = parser.parse_args()
    root = args.source.resolve()
    if not __debug__ or not (root / 'routes/admin_routes.py').exists():
        parser.error('请指定源码目录并启用 assert')
    sys.path.insert(0, str(root))
    sys.dont_write_bytecode = True
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.chdir(tmp)
            result = run(args.size, args.iterations)
        finally:
            os.chdir(cwd)
    result.update(users=args.size, iterations=args.iterations)
    if args.compare:
        assert result['digest'] == json.loads(args.compare.read_text())['digest'], '后台统计响应不一致'
    print(json.dumps(result, indent=2))
