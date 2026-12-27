"""离线对照。用同一虚拟环境运行 python tests/bench_read_paths.py [要测的源码目录]。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
from statistics import median
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))


def course(i, day, period):
    return dict(校区='仙林', 教学楼=f'楼{i // 50}', 教室=str(201 + i % 50), 星期=day, 节次=period,
                节数=2, 课程号=f'{i}-{day}-{period}', 课程名=f'测试课{day}-{period}', 教师='模拟教师')


def make_data():
    database.init_db()
    for i in range(64):
        name = f'demo{i}'
        bind_user(f'dev{i}', name, 'fake')
        folder = Path('user_data') / name
        folder.mkdir(parents=True, exist_ok=True)
        slots = [course(i, d, p) for d in range(1, 6) for p in (1, 3, 5)]
        (folder / 'schedule.json').write_text(json.dumps({str(w): slots for w in range(1, 17)},
                                                       ensure_ascii=False, indent=2), encoding='utf-8')
        exam = dict(校区='仙林', 教学楼='楼0', 教室=str(201+i), 考试星期='1', 考试周次=1,
                    课程='考试', 考试时间='08:00-10:00', 座位号=str(i))
        (folder / 'exams.json').write_text(json.dumps({'1': [exam]}), encoding='utf-8')

    def records(_):
        for i in range(500):
            slots = [course(i, day, 1 + 2 * ((day + i + j) % 5)) for day in range(1, 6) for j in range(3)]
            yield f'room{i}', {str(w): slots for w in range(1, 17)}, []

    with patch.object(rooms, '_raw_calendars', records):
        rooms._index(config, datetime.now(rooms.CHINA))


def stats(times):
    return dict(p50_ms=round(median(times), 4), p95_ms=round(sorted(times)[int(.95*len(times))-1], 4))


def measure(client, kind, count):
    rng = random.Random(741)
    versions, bodies = {}, {}
    times, sizes, compressed = [], [], []
    digest = hashlib.sha256()
    for j in range(count + 64):
        i = j if j < 64 else rng.randrange(64)
        path = '/api/' + kind
        headers = {'X-Device-ID': f'dev{i}'}
        if kind == 'classrooms':
            path += f'?mode=once&date=2026-09-0{7 + j%3}&period={1 + j%10}'
        else:
            headers['X-Calendar-Version'] = versions.get(i, '1')
        start = time.perf_counter_ns()
        response = client.get(path, headers=headers)
        raw = response.data
        elapsed = (time.perf_counter_ns() - start) / 1e6
        payload = response.json
        assert response.status_code == 200 and payload['success'] and payload['account'] == f'demo{i}'
        if payload.get('unchanged'):
            assert versions[i] == payload['version']
            payload = bodies[i]
        elif kind != 'classrooms':
            if 'version' in payload:
                versions[i] = payload.pop('version')
            if i in bodies:
                assert bodies[i] == payload
            bodies[i] = payload
        else:
            # 只剔除与两次独立运行时钟相关的字段。
            payload['data'].pop('updated_at')
            payload['data'].pop('today')
        if j >= 64:
            times.append(elapsed)
            sizes.append(len(raw))
            compressed.append(len(gzip.compress(raw, compresslevel=6)))
            digest.update(json.dumps(payload, sort_keys=True).encode())
    return dict(**stats(times), samples=count, body_bytes=median(sizes), gzip6_bytes=median(compressed),
                data_digest=digest.hexdigest()[:16])


def grade_burst(app, distinct):
    calls = []
    barrier = threading.Barrier(8)

    def transport(query, *a, **kw):
        calls.append(query.account)
        time.sleep(.05)
        response = requests.Response()
        response.status_code = 200
        response._content = b'<input style="width:60px;" value="3.75">'
        return response

    def read(i):
        with app.test_request_context('/api/grades/gpa'):
            query = URP_query('https://example.invalid/', f'demo{i if distinct else 0}')
            with query.x:
                barrier.wait(timeout=5)
                return query.score_gpa()['学分绩点']

    with patch('urp.query.load_user_cookies', return_value=({'id': 'synthetic'}, 'v1')), \
            patch.object(URP_query, '_request', transport), ThreadPoolExecutor(max_workers=8) as pool:
        for _ in range(5):
            assert list(pool.map(read, range(8))) == ['3.75'] * 8
    return dict(grade_page_reads=40, upstream_calls=len(calls))


def run():
    make_data()
    app = Flask(__name__)
    app.testing = True
    database.init_database_connections(app)
    app.register_blueprint(data_bp)
    client = app.test_client()
    result = {kind: measure(client, kind, 128 if kind == 'classrooms' else 256)
              for kind in ('schedule', 'exams', 'classrooms')}
    result['same_account'] = grade_burst(app, False)
    result['distinct_accounts'] = grade_burst(app, True)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    if not __debug__ or not (ROOT / 'routes/data_routes.py').is_file():
        sys.exit('请指定项目源码目录并启用 assert')
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.chdir(folder)
            from cryptography.fernet import Fernet
            os.environ['URP_CREDENTIAL_KEY'] = Fernet.generate_key().decode()
            import requests
            from flask import Flask
            import database
            from routes.data_routes import data_bp
            from services.user_service import bind_user
            from services import classroom_service as rooms
            from urp.query import URP_query
            config = {'semester_start': '2026-09-07', 'database': {'type': 'sqlite', 'sqlite_path': 'data/fake.db'}}
            Path('data/config.json').write_text(json.dumps(config), encoding='utf-8')
            run()
        finally:
            os.chdir(cwd)
