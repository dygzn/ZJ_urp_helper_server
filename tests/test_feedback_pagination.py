"""内存 SQLite + Flask，验证反馈分页与旧接口的一致性。"""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

from routes import misc_routes
from services import feedback_service, stats_rollup


STUDENT = {'X-Device-ID': 'student'}
ADMIN = {'X-Admin-Key': 'offline'}


class FeedbackPageTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE users(device_id TEXT PRIMARY KEY, username TEXT, bind_time TEXT);
            CREATE TABLE temporary_sessions(device_id TEXT PRIMARY KEY, session_id TEXT, username TEXT, expires_at INTEGER);
            INSERT INTO users VALUES ('a','a','now'),('student','student','now');
            CREATE TABLE feedbacks(id INTEGER PRIMARY KEY, device_id, username TEXT COLLATE NOCASE,
                                   content, visibility TEXT COLLATE NOCASE, create_time TEXT);
            CREATE TABLE feedback_replies(id INTEGER PRIMARY KEY, feedback_id, device_id, username, content, create_time);
            INSERT INTO feedbacks VALUES
            (1,'d','a','我的私密','self','2026-01-01'),
            (2,'d','a','我的公开','public','2026-01-02'),
            (3,'d','b','公开甲','public','2026-01-01'),
            (4,'d','b','公开乙','public','2026-01-03'),
            (5,'d','b','其他私密','self','2026-01-04'),
            (6,'d','b','公开丙','public','2026-01-03');
            INSERT INTO feedback_replies VALUES
            (1,5,'admin','管理员','私密回复','2026-01-05'),
            (2,4,'admin','管理员','回复','2026-01-06'),
            (3,4,'d','a','旁观','2026-02-01'),
            (4,1,'admin','管理员','回复','2026-01-07T17:30:00Z'),
            (5,1,'d','a','追问','2026-01-08T01:00:00+08:00'),
            (6,6,'d','b','追问','invalid'),
            (7,3,'admin','管理员','回复','2026-01-02'),
            (8,3,'d','b','追问','2026-01-02');
        """)
        self.enterContext(patch.object(misc_routes, 'get_db', return_value=self.db))
        self.enterContext(patch('auth.get_user_by_device', side_effect=lambda d: {
            'username': d, 'device_id': d, 'bind_time': 'now'} if d else None))
        self.enterContext(patch('auth.get_admin_key', return_value='offline'))
        self.enterContext(patch('auth.has_admin_login', return_value=False))
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(misc_routes.misc_bp)
        self.client = app.test_client()

    def get(self, admin=False, path='', **query):
        response = self.client.get(('/api/admin/feedback' if admin else '/api/feedback') + path,
                                   headers=ADMIN if admin else {'X-Device-ID': 'a'}, query_string=query)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['success'])
        self.assertNotIn('device_id', response.get_data(as_text=True))
        return response.json

    def test_independent_sections_ties_insert_and_visibility(self):
        initial = self.get(page_size=1)
        self.assertEqual([r['id'] for r in initial['my_feedbacks']], [2])
        self.assertEqual([r['id'] for r in initial['public_feedbacks']], [6])
        self.assertEqual(initial['pages']['public']['total'], 3)
        self.assertEqual(initial['pages']['mine']['total'], 2)
        self.db.execute("INSERT INTO feedbacks VALUES(7,'d','b','新帖','public','2026-01-04')")
        more = self.get(page_size=2, scope='public', cursor=initial['pages']['public']['next'])
        self.assertNotIn('my_feedbacks', more)
        self.assertEqual([r['id'] for r in more['public_feedbacks']], [4, 3])
        self.assertIsNone(more['pages']['public']['next'])
        own = self.get(page_size=1, scope='mine', cursor=initial['pages']['mine']['next'])
        self.assertEqual([r['id'] for r in own['my_feedbacks']], [1])
        for result in (initial, more, own):
            self.assertNotIn('其他私密', str(result))
            self.assertNotIn('私密回复', str(result))

    def test_admin_global_activity_pending_invalid_and_legacy_equivalence(self):
        legacy = self.get(True)['feedbacks']
        states = {r['id']: r['needs_reply'] for r in legacy}
        self.assertEqual(states, {1: False, 2: True, 3: True, 4: False, 5: False, 6: None})
        for mode, expected in [('all', [6, 4, 1, 5, 2, 3]), ('pending', [2, 3])]:
            seen, cursor = [], None
            while True:
                page = self.get(True, page_size=1, filter=mode, cursor=cursor)
                self.assertEqual(len(page['feedbacks']), 1)
                row = page['feedbacks'][0]
                self.assertIs(row['needs_reply'], states[row['id']])
                seen.append(row['id'])
                cursor = page['next']
                if not cursor:
                    break
                self.assertLess(len(seen), len(legacy))
            self.assertEqual(seen, expected)
        self.db.execute("DELETE FROM feedbacks WHERE id IN (2,3)")
        page = self.get(True, page_size=1, filter='pending')
        self.assertTrue(page['unknown'])
        self.assertEqual(page['feedbacks'], [])

    def test_admin_pagination_freezes_activity_and_pending_even_when_later_threads_change(self):
        first = self.get(True, page_size=2, filter='all')
        self.assertEqual([r['id'] for r in first['feedbacks']], [6, 4])
        pending = self.get(True, page_size=1, filter='pending')
        self.assertEqual(pending['feedbacks'][0]['id'], 2)
        self.db.executescript("""
            INSERT INTO feedback_replies VALUES
              (9,3,'dev','b','追问','2026-05-01'),
              (10,1,'dev','a','新追问','2026-06-01');
            INSERT INTO feedbacks VALUES (7,'d','a','回填帖','self','2025-12-01');
        """)
        older = self.get(True, page_size=10, filter='all', cursor=first['next'])
        self.assertEqual([r['id'] for r in older['feedbacks']], [1, 5, 2, 3])
        self.assertFalse(older['feedbacks'][0]['needs_reply'])
        self.assertNotIn('新追问', str(older))
        self.db.execute("INSERT INTO feedback_replies VALUES (11,3,'admin','管理员','新答复','2026-05-02')")
        pending_older = self.get(True, page_size=10, filter='pending', cursor=pending['next'])
        self.assertEqual([r['id'] for r in pending_older['feedbacks']], [3])
        self.assertTrue(pending_older['feedbacks'][0]['needs_reply'])
        self.assertEqual(pending_older['feedbacks'][0]['reply_count'], 2)
        self.assertEqual([r['id'] for r in pending_older['feedbacks'][0]['replies']], [7, 8])
        refreshed = self.get(True, page_size=10, filter='pending')
        self.assertEqual([r['id'] for r in refreshed['feedbacks']], [1, 2, 7])
        self.assertIn('新追问', str(refreshed))

    def test_own_public_and_preview_require_exact_case_even_on_case_insensitive_columns(self):
        self.db.executescript("""
            INSERT INTO feedbacks VALUES
              (7,'d','A','大小写私密','self','2026-05-01'),
              (8,'d','A','大小写公开','public','2026-05-02'),
              (9,'d','b','异常可见范围','PUBLIC','2026-05-03');
            INSERT INTO feedback_replies VALUES (9,7,'admin','管理员','私密讨论','2026-05-02');
        """)
        data = self.get(page_size=20)
        self.assertEqual([r['id'] for r in data['my_feedbacks']], [2, 1])
        self.assertEqual([r['id'] for r in data['public_feedbacks']], [8, 6, 4, 3])
        self.assertEqual(data['pages']['public']['total'], 4)
        self.assertNotIn('私密讨论', str(data))
        legacy = self.get()
        self.assertEqual({r['id'] for r in legacy['my_feedbacks']}, {1, 2})
        self.assertEqual({r['id'] for r in legacy['public_feedbacks']}, {3, 4, 6, 8})
        self.assertNotIn('私密讨论', str(legacy))
        for i in [7, 9]:
            headers = {'X-Device-ID': 'a'}
            result = self.client.get(f'/api/feedback/{i}/replies', headers=headers)
            self.assertFalse(result.json['success'])
            denied = self.client.post(f'/api/feedback/{i}/reply?preview=1', headers=headers,
                                      json={'content': '无权回复'}).json
            self.assertFalse(denied['success'])
            self.assertNotIn('replies', denied)

    def test_dates_too_long_for_cursor_still_allow_next_page(self):
        self.db.execute('UPDATE feedbacks SET create_time=? WHERE id=2', ('错' * 4000,))
        self.db.execute('UPDATE feedback_replies SET create_time=? WHERE id=3', ('错' * 4000,))
        for admin, mode in [(False, None), (True, 'all'), (True, 'pending')]:
            query = {'filter': mode} if mode else {'scope': 'mine'}
            cursor, seen = None, []
            while True:
                page = self.get(admin, page_size=1, cursor=cursor, **query)
                rows = page['feedbacks' if admin else 'my_feedbacks']
                seen.append(rows[0]['id'])
                cursor = page['next'] if admin else page['pages']['mine']['next']
                if not cursor:
                    break
                self.assertLessEqual(len(cursor), 512)
                self.assertLess(len(seen), 7)
            expected = {1, 2} if not admin else ({2, 3} if mode == 'pending' else set(range(1, 7)))
            self.assertEqual(set(seen), expected)
            self.assertEqual(len(seen), len(expected))

    def test_mysql_status_stream_is_closed_before_loading_content(self):
        db = self.db

        class Streaming:
            active = False
            streamed = False

            @contextmanager
            def stream(self, sql, params):
                self.active = self.streamed = True
                try:
                    with closing(db.execute(sql, params)) as rows:
                        yield rows
                finally:
                    self.active = False

            def execute(self, sql, params=()):
                assert 'LEFT JOIN feedback_replies' not in sql
                assert not self.active
                return db.execute(sql, params)

        conn = Streaming()
        page = feedback_service.admin_page(conn, {'filter': 'pending'})
        self.assertTrue(conn.streamed)
        self.assertEqual([r['id'] for r in page['feedbacks']], [2, 3])

    def test_pending_snapshot_reused_until_another_connection_writes(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'feedback.db'
        reader = self.enterContext(closing(sqlite3.connect(path)))
        reader.row_factory = sqlite3.Row
        self.db.backup(reader)
        self.addCleanup(stats_rollup._reader.close)
        self.enterContext(patch.object(misc_routes, 'get_db', return_value=reader))
        first = self.get(True, page_size=1, filter='pending')
        self.assertEqual(first['feedbacks'][0]['id'], 2)
        statements = []
        reader.set_trace_callback(statements.append)
        second = self.get(True, page_size=1, filter='pending', cursor=first['next'])
        self.assertEqual(second['feedbacks'][0]['id'], 3)
        self.assertFalse(any('LEFT JOIN feedback_replies' in s for s in statements))
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("INSERT INTO feedback_replies VALUES (9,2,'admin','管理员','跟进','2026-03-01')")
        refreshed = self.get(True, page_size=1, filter='pending')
        self.assertEqual(refreshed['feedbacks'][0]['id'], 3)
        self.assertIsNone(refreshed['next'])

    def test_long_threads_preview_floors_and_private_detail(self):
        self.db.executemany("INSERT INTO feedback_replies VALUES (?,2,'d','c','<b>正文</b>','2026-03-01')",
                            [(i,) for i in range(9, 39)])
        expected = self.get()['my_feedbacks'][0]['replies']
        self.assertEqual(len(expected), 30)
        for admin in (False, True):
            page = self.get(admin, page_size=10)
            post = next(r for r in page['feedbacks' if admin else 'my_feedbacks'] if r['id'] == 2)
            self.assertEqual(post['reply_count'], 30)
            self.assertEqual(post['replies'], expected[-3:])
            replies = post['replies']
            while len(replies) < 30:
                part = self.get(admin, '/2/replies', before=replies[0]['id'], page_size=7)
                self.assertTrue(0 < len(part['replies']) <= 7)
                replies = part['replies'] + replies
            self.assertEqual(replies, expected)
            latest = self.get(admin, '/2/replies', page_size=3)
            self.assertEqual(latest['replies'], expected[-3:])
        self.assertIn('私密回复', str(self.get(True, '/5/replies')))
        self.assertIn('追问', str(self.get(False, '/1/replies')))
        for url, headers in [('/api/feedback/5/replies', STUDENT), ('/api/admin/feedback/5/replies', STUDENT),
                             ('/api/feedback/1/replies', {}), ('/api/feedback/5/replies?username=b', STUDENT)]:
            response = self.client.get(url, headers=headers)
            self.assertFalse(response.json['success'])
            self.assertNotIn('私密回复', str(response.json))

    def test_opt_in_post_and_reply_previews_are_scoped_and_bounded(self):
        headers = {'X-Device-ID': 'a'}
        post = self.client.post('/api/feedback?preview=1', headers=headers,
                                json={'content': '私密', 'visibility': 'self', 'username': 'b'}).json['feedback']
        self.assertEqual(post['username'], 'a')
        self.assertTrue(post['is_own'])
        self.assertEqual(post['replies'], [])
        self.assertNotIn('device_id', post)
        for n in range(5):
            result = self.client.post(f"/api/feedback/{post['id']}/reply?preview=1", headers=headers,
                                      json={'content': f'追加{n}'}).json
            self.assertEqual(result['reply_count'], n + 1)
            self.assertEqual(len(result['replies']), min(3, n + 1))
            self.assertEqual(result['replies'][-1]['content'], f'追加{n}')
            self.assertNotIn('device_id', str(result))
        url = f"/api/feedback/{post['id']}/reply"
        denied = self.client.post(url + '?preview=1', headers=STUDENT, json={'content': '追加'}).json
        self.assertFalse(denied['success'])
        self.assertNotIn('replies', denied)
        self.assertEqual(self.client.post(url, headers=headers, json={'content': '追加'}).json,
                         {'success': True, 'message': '回复成功'})

    def test_bounded_parameters_and_batched_reads(self):
        for path in ('/api/feedback?page_size=0', '/api/feedback?cursor=bad', '/api/feedback?scope=private',
                     '/api/feedback?page_size=9999', '/api/admin/feedback?filter=unsupported',
                     '/api/feedback/1/replies?before=-1'):
            response = self.client.get(path, headers={**STUDENT, **ADMIN})
            self.assertFalse(response.json['success'], path)
        self.db.executemany("INSERT INTO feedbacks VALUES(?,'d','b','内容','public','2026-05-01')",
                            [(i,) for i in range(9, 59)])
        statements = []
        self.db.set_trace_callback(statements.append)
        for admin in (False, True):
            statements.clear()
            self.get(admin, page_size=20)
            self.assertLessEqual(len([s for s in statements if s.strip().upper().startswith('SELECT')]), 8)

    def test_short_threads_use_one_batch_and_mixed_pages_keep_last_three(self):
        statements = []
        self.db.set_trace_callback(statements.append)
        for admin in (False, True):
            statements.clear()
            self.get(admin, page_size=20)
            previews = [s for s in statements if 'FROM feedback_replies WHERE feedback_id' in s]
            self.assertEqual(len(previews), 1)
            self.assertNotIn('UNION ALL', previews[0])
            self.assertIn(' IN (', previews[0])
        self.db.executemany("INSERT INTO feedback_replies VALUES (?,2,'d','a','回复','2026-03-01')",
                            [(i,) for i in range(9, 20)])
        for admin in (False, True):
            page = self.get(admin, page_size=20)
            items = page['feedbacks'] if admin else page['my_feedbacks'] + page['public_feedbacks']
            ids = {p['id']: [r['id'] for r in p['replies']] for p in items}
            self.assertEqual(ids[2], [17, 18, 19])
            self.assertEqual(ids[4], [2, 3])

    def test_preview_never_returns_more_than_three_if_replies_arrive_between_reads(self):
        self.db.executemany("INSERT INTO feedback_replies VALUES (?,4,'d','b','新回复','2026-03-01')",
                            [(i,) for i in range(9, 14)])
        posts = [dict(id=4, reply_count=2, replies=[])]
        feedback_service._previews(self.db, posts)
        self.assertEqual([r['id'] for r in posts[0]['replies']], [11, 12, 13])
        posts[0]['replies'].clear()
        feedback_service._previews(self.db, posts, reply_max=3)
        self.assertEqual([r['id'] for r in posts[0]['replies']], [2, 3])


if __name__ == '__main__':
    unittest.main()
