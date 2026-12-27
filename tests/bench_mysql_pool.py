"""本机专用临时 MySQL 实例。仅操作自己创建的随机基准表，禁止使用生产凭据。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from math import ceil
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from threading import Barrier, Lock
import time
from unittest.mock import patch
import uuid


def timing(values):
    return {'p50_ms': round(median(values), 4),
            'p95_ms': round(sorted(values)[ceil(len(values) * .95) - 1], 4)}


def run(port, iterations):
    import database
    import pymysql
    config = {'database': {'type': 'mysql', 'mysql': {
        'host': '127.0.0.1', 'port': port, 'user': 'bench', 'database': 'bench',
        'password': os.environ['URP_BENCH_MYSQL_PASSWORD'],
    }}}
    Path('data/config.json').write_text(json.dumps(config))
    table = 'urp_bench_' + uuid.uuid4().hex
    original = pymysql.connect
    connections = []
    guard = Lock()

    def connect(**options):
        assert options['host'] == '127.0.0.1' and options['port'] == port
        start = time.perf_counter_ns()
        raw = original(**options)
        with guard:
            connections.append((time.perf_counter_ns()-start)/1e6)
        return raw

    def measure(count, writes):
        barrier = Barrier(count + 1)

        def work(i):
            times = []
            barrier.wait(timeout=10)
            for _ in range(iterations):
                start = time.perf_counter_ns()
                with database.get_db() as db:
                    row = db.execute(f'SELECT n FROM {table} WHERE id=?', (i,)).fetchone()
                    assert row['n'] >= 0
                    if writes:
                        assert db.execute(f'UPDATE {table} SET n=n+1 WHERE id=?', (i,)).rowcount == 1
                times.append((time.perf_counter_ns() - start) / 1e6)
            return times

        connections.clear()
        with ThreadPoolExecutor(count) as pool:
            jobs = [pool.submit(work, i) for i in range(count)]
            start = time.perf_counter()
            barrier.wait(timeout=10)
            values = [t for job in jobs for t in job.result()]
            duration = time.perf_counter() - start
        return dict(transactions=len(values), connections=len(connections),
                    transactions_per_s=round(len(values)/duration, 2), **timing(values))

    params = dict(config['database']['mysql'], charset='utf8mb4', autocommit=True)
    results = {}
    with closing(original(**params)) as setup, setup.cursor() as admin:
        admin.execute('SELECT VERSION()')
        results['server'] = admin.fetchone()[0]
        admin.execute(f'CREATE TABLE {table}(id INT PRIMARY KEY, n INT NOT NULL) ENGINE=InnoDB')
        try:
            admin.executemany(f'INSERT INTO {table} VALUES (%s,0)', [(i,) for i in range(8)])
            with patch.object(pymysql, 'connect', connect):
                for _ in range(24):
                    with closing(connect(**params)):
                        pass
                results['new_connection'] = timing(connections)
                for name, clients, writes in [('single_read', 1, False), ('concurrent_read', 8, False),
                                              ('concurrent_update', 8, True)]:
                    results[name] = measure(clients, writes)
                try:
                    with database.get_db() as db:
                        db.execute(f'UPDATE {table} SET n=-1')
                        raise ValueError('expected rollback')
                except ValueError as error:
                    assert str(error) == 'expected rollback'
                with database.get_db() as db:
                    db.execute("SET @urp_probe = 'isolated'")
                    db.execute("USE information_schema")
                with database.get_db() as db:
                    state = db.execute('SELECT DATABASE() AS db_name, @urp_probe AS previous, '
                                       '@@autocommit AS ac, @@character_set_client AS cs').fetchone()
                assert state == {'db_name':'bench', 'previous':None, 'ac':0, 'cs':'utf8mb4'}, state
            admin.execute(f'SELECT id,n FROM {table} ORDER BY id')
            rows = list(admin.fetchall())
            assert rows == [(i, iterations) for i in range(8)]
            results.update(rows=rows, rollback_and_session_reset=True)
        finally:
            admin.execute(f'DROP TABLE {table}')
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, nargs='?', default=Path(__file__).resolve().parents[1])
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--iterations', type=int, default=80)
    parser.add_argument('--compare', type=Path)
    args = parser.parse_args()
    if not __debug__ or not (args.source/'database.py').is_file() or not 1024 <= args.port <= 65535:
        parser.error('请提供本地临时容器的映射端口与有效源码目录，并启用 assert')
    sys.path.insert(0, str(args.source.resolve()))
    sys.dont_write_bytecode = True
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.chdir(folder)
            report = run(args.port, args.iterations)
        finally:
            os.chdir(cwd)
    if args.compare:
        baseline = json.loads(args.compare.read_text())
        assert baseline['rows'] == [list(row) for row in report['rows']] and baseline['server'] == report['server']
    print(json.dumps(report, indent=2))
