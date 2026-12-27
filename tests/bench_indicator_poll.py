"""离线复测公告与聊天轮询：.venv/bin/python tests/bench_indicator_poll.py 旧版源码目录。"""

import argparse
import gzip
import hashlib
import json
from math import ceil
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns


ANNOUNCEMENTS = '/api/announcements'
CHAT_UNREAD = '/api/chat/unread'
HEADERS = {'X-Device-ID': 'benchmark-device'}
SUMMARY_HEADERS = {**HEADERS, 'X-Announcement-Summary': '1'}
TIMESTAMP = '2026-01-01 12:00:00'
BODY_BYTES = 1024
WARMUP = 30


def synthetic_body(number):
    paragraph = (
        f'模拟通知 {number:02d}。请在周五之前核对课程安排和自习室开放时间。'
        '如有冲突，请先查看教务系统中的最新记录。此通知为离线性能测试生成。\n'
    )
    content = (paragraph * 16).encode()[:BODY_BYTES].decode(errors='ignore')
    return content + ' ' * (BODY_BYTES - len(content.encode()))


def seed_announcements(db, count):
    active = [dict(id=i, title=f'测试公告 {i:02d}', content=synthetic_body(i),
                   create_time=f'2026-01-{i:02d} 12:00:00',
                   is_read=i % 2 == 0, never_show=i % 4 == 0)
              for i in range(count, 0, -1)]
    with db.get_db() as conn:
        conn.execute('DELETE FROM user_read_announcements')
        conn.execute('DELETE FROM announcements')
        conn.executemany('INSERT INTO announcements (id, title, content, create_time, is_active) VALUES (?, ?, ?, ?, 1)',
                         [(a['id'], a['title'], a['content'], a['create_time']) for a in active])
        conn.execute('INSERT INTO announcements VALUES (?, ?, ?, ?, 0)', (100, '已下架', '隐藏', '2026-02-01'))
        conn.executemany('INSERT INTO user_read_announcements VALUES (?, ?, ?, ?)',
                         [(HEADERS['X-Device-ID'], a['id'], TIMESTAMP, int(a['never_show']))
                          for a in active if a['is_read']])
    return active


def expected_summary(active):
    unread = [a for a in active if not a['is_read']]
    preview = (unread or active)[0] if active else None
    return {'success': True, 'unread_count': len(unread),
            'preview': {'id': preview['id'], 'title': preview['title']} if preview else None}


def request_round(client, combined):
    if combined:
        return [client.get(CHAT_UNREAD, headers=SUMMARY_HEADERS)]
    return [client.get(ANNOUNCEMENTS, headers=HEADERS), client.get(CHAT_UNREAD, headers=HEADERS)]


def measure(client, active, combined, rounds):
    detail = client.get(ANNOUNCEMENTS, headers=HEADERS)
    assert detail.status_code == 200 and detail.json == {'success': True, 'announcements': active}
    expected_chat = client.get(CHAT_UNREAD, headers=HEADERS).json
    assert expected_chat['success'] and expected_chat['data']['enabled']
    assert expected_chat['data']['latest_id'] == 2 and expected_chat['data']['viewer_key']
    summary = expected_summary(active)
    elapsed, sizes = [], []
    for step in range(WARMUP + rounds):
        start = perf_counter_ns()
        responses = request_round(client, combined)
        raw = [response.data for response in responses]
        duration_ms = (perf_counter_ns() - start) / 1_000_000
        assert all(response.status_code == 200 for response in responses)

        chat = responses[-1].json
        if combined:
            assert chat.pop('announcement_summary') == summary
        else:
            assert expected_summary(responses[0].json['announcements']) == summary
        assert chat == expected_chat
        if step == WARMUP:
            gzip_bytes = sum(len(gzip.compress(body, compresslevel=6, mtime=0)) for body in raw)
        if step >= WARMUP:
            elapsed.append(duration_ms)
            sizes.append(sum(map(len, raw)))

    return {
        'summary': summary,
        'chat': expected_chat,
        'chat_unread_if_seen_id_1': expected_chat['data']['latest_id'] > 1,
        'chat_unread_if_seen_id_2': expected_chat['data']['latest_id'] > 2,
        'detail_body_bytes': len(detail.data),
        'detail_sha256': hashlib.sha256(detail.data).hexdigest(),
        'requests_per_round': len(responses),
        'body_bytes_per_round': median(sizes),
        'gzip6_bytes_per_round': gzip_bytes,
        'p50_ms': round(median(elapsed), 4),
        'p95_ms': round(sorted(elapsed)[ceil(rounds * 0.95) - 1], 4),
    }


def worker(source, combined, rounds):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    from flask import Flask
    import database
    from routes.chat_routes import chat_bp
    from routes.misc_routes import misc_bp

    Path('data/config.json').write_text(json.dumps({
        'database': {'type': 'sqlite', 'sqlite_path': 'data/benchmark.db'},
    }), encoding='utf-8')
    database.init_db()
    with database.get_db() as conn:
        conn.execute('INSERT INTO user_account VALUES (?, ?, ?, ?, ?)',
                     ('benchmark-user', '', TIMESTAMP, TIMESTAMP, TIMESTAMP))
        conn.execute('INSERT INTO users (device_id, username, password, bind_time) VALUES (?, ?, ?, ?)',
                     (HEADERS['X-Device-ID'], 'benchmark-user', '', TIMESTAMP))
        conn.execute('UPDATE chat_settings SET enabled = 1 WHERE id = 1')
        conn.executemany('''INSERT INTO chat_messages
            (id, sender_role, content, client_msg_id, status, create_time, updated_at)
            VALUES (?, 'admin', '模拟消息', ?, ?, 1, 1)''',
                         [(1, 'bench-1', 'normal'), (2, 'bench-2', 'normal'), (3, 'bench-3', 'recalled')])

    app = Flask(__name__)
    app.testing = True
    app.secret_key = 'benchmark-only'
    database.init_database_connections(app)
    app.register_blueprint(misc_bp)
    app.register_blueprint(chat_bp)
    client = app.test_client()
    results = {}
    for count in (0, 1, 20):
        active = seed_announcements(database, count)
        results[count] = measure(client, active, combined, rounds)
    print(json.dumps(results, ensure_ascii=False))


def compare(before, after, rounds):
    report = {'warmup_rounds': WARMUP, 'measured_rounds_per_scenario': rounds,
              'synthetic_utf8_bytes_per_announcement': BODY_BYTES}
    for label, source in [('before', before), ('after', after)]:
        with TemporaryDirectory(prefix='urp-indicator-poll-') as folder:
            benchmark = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), str(source), '--worker', label,
                 '--rounds', str(rounds)], text=True, stdout=subprocess.PIPE, cwd=folder, check=True,
            )
            report[label] = json.loads(benchmark.stdout)

    comparable = ('summary', 'chat', 'chat_unread_if_seen_id_1', 'chat_unread_if_seen_id_2',
                  'detail_body_bytes', 'detail_sha256')
    for count, baseline in report['before'].items():
        result = report['after'][count]
        assert all(result[key] == baseline[key] for key in comparable), count
        assert baseline['requests_per_round'] == 2 and result['requests_per_round'] == 1
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path, help='旧版源码目录')
    parser.add_argument('--after', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--rounds', type=int, default=400)
    parser.add_argument('--worker', choices=('before', 'after'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rounds < 1 or not __debug__:
        parser.error('轮数必须为正并启用 assert')
    before, after = args.before.resolve(), args.after.resolve()
    if not (before / 'routes/chat_routes.py').is_file() or not (after / 'routes/chat_routes.py').is_file():
        parser.error('请输入包含 routes/chat_routes.py 的源码目录')
    if args.worker:
        worker(before, args.worker == 'after', args.rounds)
    else:
        compare(before, after, args.rounds)
