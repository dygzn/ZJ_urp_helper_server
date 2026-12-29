"""离线对照。python tests/bench_paper_download.py [源码目录] [--mysql-socket 专用临时实例套接字]
管理员 HTTP 下载逐块验 SHA-256，不把响应拼在客户端。计时和 tracemalloc 峰值分开采样。
"""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter
import tracemalloc
from unittest.mock import MagicMock, patch
import warnings


HEADERS = {'X-Admin-Key': 'synthetic-paper-benchmark'}
PUBLISH = dict(action='publish', version=1, title='合成试卷', course='测试课程', year='2025')
CHUNK = 512 * 1024


def seed(size):
    # 与上传分块大小一致，使用合成字节，跳过上传和 PDF 重写阶段。
    digest = hashlib.sha256()
    with database.get_db() as conn:
        ident = conn.execute("""INSERT INTO exam_papers
            (username, title, course, original_name, file_size, status, created_at, updated_at)
            VALUES ('test', '合成试卷', '测试课程', 'test.pdf', ?, 'pending', 0, 0)""", (size,)).lastrowid
        for i, offset in enumerate(range(0, size, CHUNK)):
            payload = bytes([65+i]) * min(CHUNK, size-offset)
            digest.update(payload)
            conn.execute('INSERT INTO exam_paper_chunks VALUES (?, ?, ?)', (ident, i, payload))
        conn.execute('UPDATE exam_papers SET content_sha256 = ? WHERE id = ?', (digest.hexdigest(), ident))
    return ident, digest.hexdigest()


def measure(client, size, iterations):
    ident, expected = seed(size)
    endpoint = f'/api/admin/papers/{ident}'
    result = dict(bytes=size, chunks=(size + CHUNK - 1) // CHUNK, sha256=expected)
    for operation in ('publish', 'download'):
        times = []
        # 每条路径先预热，单独跟踪最后一次请求的 Python 堆峰值。
        for i in range(iterations + 2):
            if operation == 'publish':
                with database.get_db() as conn:
                    conn.execute("UPDATE exam_papers SET status='pending', version=1, published_at=NULL WHERE id=?",
                                 (ident,))
            trace = i == iterations + 1
            if trace:
                tracemalloc.start()
            start = perf_counter()
            if operation == 'publish':
                with client.post(endpoint + '/review', headers=HEADERS, json=PUBLISH) as response:
                    assert response.status_code == 200 and response.json['data']['status'] == 'published'
            else:
                with client.get(endpoint + '/download', headers=HEADERS, buffered=False) as response:
                    assert response.status_code == 200 and response.content_length == size
                    digest = hashlib.sha256()
                    for block in response.response:
                        digest.update(block)
                    assert digest.hexdigest() == expected
            elapsed = (perf_counter() - start) * 1000
            if trace:
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
            elif i:
                times.append(elapsed)
        result[operation] = dict(median_ms=round(median(times), 3), python_peak_bytes=peak,
                                 samples_ms=[round(t, 3) for t in times])
    return result


def check_mysql_cleanup(client):
    def connection_id():
        with database.get_db() as conn:
            return conn.execute('SELECT CONNECTION_ID() AS id').fetchone()['id']

    # 满池只有一个槽位。正常事务复用，写临时文件失败须丢弃连接且不能留下未读取的数据。
    previous = connection_id()
    assert connection_id() == previous
    file = MagicMock()
    file.write.side_effect = OSError('simulated disk full')
    with warnings.catch_warnings(), patch('tempfile.TemporaryFile', return_value=file):
        warnings.simplefilter('error')
        with client.get('/api/admin/papers/2/download', headers=HEADERS) as response:
            assert response.status_code == 503 and response.json['code'] == 'FILE_UNAVAILABLE'
        file.close.assert_called_once()
    assert connection_id() != previous


def run(kind, iterations):
    from flask import Flask
    from routes.paper_routes import paper_bp

    with database.get_db() as conn:
        database._create_paper_schema(conn, kind)
    app = Flask(__name__)
    app.testing = True
    database.init_database_connections(app)
    app.register_blueprint(paper_bp)
    client = app.test_client()
    with patch('auth.get_admin_key', lambda: HEADERS['X-Admin-Key']):
        report = {str(size): measure(client, size, iterations) for size in (128 * 1024, 40 * CHUNK)}
        if kind == 'mysql' and hasattr(database.MySQLConnectionAdapter, 'stream'):
            check_mysql_cleanup(client)
            report['pool_cleanup_checked'] = True
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, nargs='?', default=Path(__file__).resolve().parents[1])
    parser.add_argument('--iterations', type=int, default=9)
    parser.add_argument('--mysql-socket', type=Path)
    parser.add_argument('--mysql-user', default=getpass.getuser())
    args = parser.parse_args()
    if not __debug__ or not (args.source / 'services/paper_service.py').is_file() or args.iterations < 1:
        parser.error('请提供有效源码目录和正数轮次，并启用 assert')
    socket = args.mysql_socket.resolve() if args.mysql_socket else None
    sys.path.insert(0, str(args.source.resolve()))
    sys.dont_write_bytecode = True
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.chdir(folder)
            import database
            config = {'database': {'type': 'sqlite', 'sqlite_path': str(Path(folder) / 'test.db')}}
            with patch.object(database, 'get_config', lambda: config):
                result = dict(iterations=args.iterations, sqlite=run('sqlite', args.iterations))
            if socket:
                from helpers.bench_mysql import mysql_database
                with mysql_database(socket, args.mysql_user) as version:
                    result.update(server=version, mysql=run('mysql', args.iterations))
        finally:
            os.chdir(cwd)
    print(json.dumps(result, indent=2))
