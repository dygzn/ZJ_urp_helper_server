"""只在临时 SQLite 库测试反馈提醒，不连接教务或生产数据。"""
from contextlib import ExitStack
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from flask import Flask

from database import get_db, init_db, MIGRATION_TABLES
from routes.chat_routes import chat_bp
from routes.misc_routes import misc_bp


class FeedbackNotifications(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        root = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch('database.get_config', return_value={
            'database': {'type': 'sqlite', 'sqlite_path': str(Path(root) / 'test.db')},
        }))
        stack.enter_context(patch('auth.get_admin_key', return_value='offline'))
        stack.enter_context(patch('auth.has_admin_login', return_value=False))
        init_db()
        with get_db() as db:
            db.executemany("INSERT INTO user_account VALUES (?, '', 'now', 'now', 'now')", [('Alice',), ('alice',), ('bob',)])
            db.executemany("INSERT INTO users (device_id,username,password,bind_time) VALUES (?,?,'','now')",
                           [('one', 'Alice'), ('two', 'Alice'), ('other', 'bob'), ('lower', 'alice')])
            db.executescript("""
                INSERT INTO feedbacks VALUES (1,'one','Alice','私密原文','self','2025-01-01'),
                    (2,'one','Alice','公开原文','public','2025-01-02'),(3,'other','bob','其他反馈','self','2025-01-03');
                INSERT INTO feedback_replies VALUES (1,1,'admin','管理员','旧回复','2025-01-03');
                UPDATE chat_settings SET enabled=1 WHERE id=1;
            """)
        app = Flask(__name__)
        app.secret_key = 'offline-test'
        app.register_blueprint(misc_bp)
        app.register_blueprint(chat_bp)
        self.client = app.test_client()

    def post(self, thread=1, who='admin', content='私密答复'):
        admin = who == 'admin'
        return self.client.post(f"/api/{'admin/' if admin else ''}feedback/{thread}/reply",
                                headers={'X-Admin-Key': 'offline'} if admin else {'X-Device-ID': who},
                                json={'content': content, 'username': 'Alice'})

    def summary(self, device='one', path='/api/announcements'):
        response = self.client.get(path, headers={'X-Device-ID': device, 'X-Announcement-Summary': '1',
                                                  'X-Feedback-Summary': '1'})
        self.assertTrue(response.cache_control.no_store)
        self.assertNotIn('私密', response.text)
        self.assertNotIn('旧回复', response.text)
        return response.json['feedback_summary']

    def current(self, device='one'):
        response = self.client.get('/api/feedback/unread', headers={'X-Device-ID': device})
        self.assertTrue(response.cache_control.no_store)
        return response.json

    def read(self, thread, reply, device='one'):
        return self.client.post(f'/api/feedback/{thread}/read', headers={'X-Device-ID': device},
                                json={'reply_id': reply, 'username': 'Alice'})

    def test_new_external_replies_only_and_same_account_across_devices(self):
        init_db()
        self.assertIn('feedback_unread_replies', MIGRATION_TABLES)
        self.assertEqual(self.summary()['unread_count'], 0)
        self.assertTrue(self.post(who='two').json['success'])
        self.assertFalse(self.post(who='other').json['success'])
        self.assertFalse(self.post(content=' ').json['success'])
        self.assertEqual(self.summary()['unread_count'], 0)
        self.assertTrue(self.post().json['success'])
        self.assertTrue(self.post(2, 'other', '同学答复').json['success'])
        init_db()
        for device in ['one', 'two']:
            self.assertEqual(self.summary(device)['unread_count'], 2)
            self.assertEqual(self.summary(device, '/api/chat/unread'), self.summary(device))
            self.assertEqual(self.current(device)['reply']['content'], '同学答复')
        for device in ['lower', 'other']:
            self.assertEqual(self.summary(device)['unread_count'], 0)
            self.assertIsNone(self.current(device)['reply'])
        self.assertEqual(self.summary()['unread_count'], 2, '预览与轮询不标已读')

    def test_only_the_viewed_reply_is_acknowledged_even_with_late_writes(self):
        self.post()
        first = self.current()
        self.assertEqual(first['feedback']['content'], '私密原文')
        self.assertNotIn('device_id', str(first))
        rid = first['reply']['id']
        self.post(content='刚收到的新消息')
        for thread, device in [(1, 'other'), (1, 'lower')]:
            self.assertFalse(self.read(thread, rid, device).json['success'])
        self.read(2, rid)
        self.assertEqual(self.summary()['unread_count'], 2)
        for device in ['two', 'one']:
            result = self.read(1, rid, device)
            self.assertTrue(result.json['success'])
            self.assertTrue(result.cache_control.no_store)
            self.assertEqual(result.json['feedback_summary']['unread_count'], 1)
        recent = self.current()
        self.assertEqual(recent['reply']['content'], '刚收到的新消息')
        self.assertEqual(self.summary()['latest_reply_id'], recent['reply']['id'])
        self.assertTrue(self.read(1, recent['reply']['id']).json['success'])
        self.assertEqual(self.summary('two')['unread_count'], 0)

    def test_old_thread_and_reply_outside_preview_remain_accessible(self):
        self.post()
        for n in range(5):
            self.post(1, 'two', f'补充{n}')
        with get_db() as db:
            db.executemany("INSERT INTO feedbacks VALUES(?,'one','Alice','新帖','self','2026-12-01')",
                           [(n,) for n in range(10, 38)])
        feed = self.client.get('/api/feedback?page_size=20', headers={'X-Device-ID':'one', 'X-Feedback-Summary':'1'}).json
        self.assertNotIn(1, [p['id'] for p in feed['my_feedbacks']])
        self.assertEqual(feed['feedback_summary']['unread_count'], 1)
        current = self.current()
        self.assertEqual(current['reply']['content'], '私密答复')
        self.assertEqual(current['feedback']['id'], 1)
        self.assertEqual(len(current['feedback']['replies']), 3)
        self.assertEqual(current['feedback']['reply_count'], 7)
        self.assertTrue(current['feedback']['is_own'])

    def test_rebinding_guests_invalid_receipts_and_deletion(self):
        self.post()
        rid = self.current()['reply']['id']
        for value in (False, None, 0, -1, str(rid), [], {}, 2**64):
            self.assertEqual(self.read(1, value).status_code, 400)
        self.assertFalse(self.read(1, rid, 'unknown').json['success'])
        self.assertFalse(self.client.get('/api/feedback/unread').json['success'])
        self.assertFalse(self.summary('unknown')['success'])
        with get_db() as db:
            db.execute("UPDATE users SET username='bob' WHERE device_id='one'")
        self.assertIsNone(self.current()['reply'])
        self.assertFalse(self.read(1, rid).json['success'])
        self.assertEqual(self.summary('two')['unread_count'], 1)
        self.client.delete('/api/admin/feedback/1', headers={'X-Admin-Key': 'offline'})
        self.assertEqual(self.summary('two')['unread_count'], 0)
        with get_db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM feedback_unread_replies').fetchone()[0], 0)

    def test_summary_failure_does_not_break_other_channels(self):
        self.post()
        with get_db() as db:
            db.execute('UPDATE chat_settings SET enabled=0')
        self.assertEqual(self.summary(path='/api/chat/unread')['unread_count'], 1)
        with patch('services.feedback_service.unread_summary', side_effect=sqlite3.OperationalError('secret')):
            response = self.client.get('/api/announcements', headers={
                'X-Device-ID':'one', 'X-Announcement-Summary':'1', 'X-Feedback-Summary':'1'})
            self.assertTrue(response.json['announcement_summary']['success'])
            self.assertFalse(response.json['feedback_summary']['success'])
            self.assertNotIn('secret', response.text)

    def test_recheck_binding_when_account_changes_after_request_auth(self):
        self.post()
        rid = self.current()['reply']['id']
        previous = {'username': 'Alice', 'device_id': 'one', 'bind_time': 'now'}
        with get_db() as db:
            db.execute("UPDATE users SET username='bob' WHERE device_id='one'")
        # 模拟装饰器先取得身份，进入读快照或拿到写锁时绑定已变化。
        with patch('auth.get_user_by_device', return_value=previous):
            response = self.client.get('/api/feedback/unread', headers={'X-Device-ID': 'one'})
            self.assertEqual(response.status_code, 401)
            self.assertNotIn('私密', response.text)
            self.assertEqual(self.read(1, rid).status_code, 401)
        self.assertEqual(self.summary('two')['unread_count'], 1)

    def test_rebinding_rejects_all_feedback_reads_and_writes_after_authentication(self):
        self.post()
        previous = {'username': 'Alice', 'device_id': 'one', 'bind_time': 'now'}
        def counts():
            with get_db() as db:
                return tuple(db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                             for table in ('feedbacks', 'feedback_replies', 'feedback_unread_replies'))
        before = counts()
        with get_db() as db:
            db.execute("UPDATE users SET username='bob' WHERE device_id='one'")
        with patch('auth.get_user_by_device', return_value=previous):
            for url in ('/api/feedback', '/api/feedback?page_size=1',
                        '/api/feedback?scope=mine&page_size=1', '/api/feedback/1/replies?before=2'):
                with self.subTest(url=url):
                    response = self.client.get(url, headers={'X-Device-ID': 'one'})
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.json['code'], 'AUTH_EXPIRED')
                    self.assertTrue(response.cache_control.no_store)
                    self.assertNotIn('私密', response.text)
            for url in ('/api/feedback', '/api/feedback?preview=1',
                        '/api/feedback/1/reply', '/api/feedback/1/reply?preview=1'):
                with self.subTest(url=url):
                    response = self.client.post(url, headers={'X-Device-ID': 'one'}, json={'content': '旧请求'})
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.json['code'], 'AUTH_EXPIRED')
                    self.assertNotIn('私密', response.text)
        self.assertEqual(counts(), before)

    def test_old_tab_cannot_read_or_post_after_rebind_before_request_arrives(self):
        self.post(3, content='新账号的私密答复')
        rid = self.current('other')['reply']['id']
        with get_db() as db:
            db.execute("UPDATE users SET username='bob' WHERE device_id='one'")
        stale = {'X-Device-ID': 'one', 'X-Feedback-Account': 'Alice'}
        for path in ('/api/feedback', '/api/feedback?page_size=1', '/api/feedback/3/replies', '/api/feedback/unread'):
            response = self.client.get(path, headers=stale)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(response.json['code'], 'AUTH_EXPIRED')
            self.assertNotIn('新账号的私密答复', response.text)
        for path, body in [('/api/feedback', {'content': '旧标签的草稿'}),
                           ('/api/feedback/2/reply', {'content': '旧标签的回复'}),
                           ('/api/feedback/3/read', {'reply_id': rid})]:
            self.assertEqual(self.client.post(path, headers=stale, json=body).status_code, 401, path)
        for path in ('/api/announcements', '/api/chat/unread'):
            response = self.client.get(path, headers={**stale, 'X-Feedback-Summary': '1', 'X-Announcement-Summary': '1'})
            self.assertEqual(response.json['feedback_summary'], {'success': False, 'code': 'AUTH_EXPIRED'})
            self.assertTrue(response.json['announcement_summary']['success'])
        self.assertEqual(self.summary('other')['unread_count'], 1)
        self.assertEqual(self.summary('two')['unread_count'], 0)
        self.assertEqual(len(self.client.get('/api/feedback', headers={'X-Device-ID': 'one'}).json['my_feedbacks']), 1)
        self.assertTrue(self.client.get('/api/feedback/unread', headers={
            'X-Device-ID': 'one', 'X-Feedback-Account': '%62ob'}).json['success'])

    def test_temporary_session_tracks_the_account_not_the_device(self):
        self.post()
        with get_db() as db:
            db.execute("""INSERT INTO temporary_sessions (device_id, session_id, username, expires_at)
                          VALUES ('short', 'temporary-a', 'Alice', ?)""", (int(time.time()) + 600,))
        self.assertEqual(self.summary('short')['unread_count'], 1)
        rid = self.current('short')['reply']['id']
        self.assertTrue(self.read(1, rid, 'short').json['success'])
        self.assertEqual(self.summary('one')['unread_count'], 0)
        self.post()
        with get_db() as db:
            db.execute("UPDATE temporary_sessions SET username='bob', session_id='temporary-b' WHERE device_id='short'")
        self.assertEqual(self.summary('short')['unread_count'], 0)
        self.assertIsNone(self.current('short')['reply'])
        self.assertEqual(self.summary('one')['unread_count'], 1)

    def test_reply_and_notice_commit_or_roll_back_together(self):
        with get_db() as db:
            db.execute("""CREATE TRIGGER block_notice BEFORE INSERT ON feedback_unread_replies
                BEGIN SELECT RAISE(ABORT, 'simulated write error'); END""")
        self.client.application.testing = True
        with self.assertRaises(sqlite3.IntegrityError):
            self.post()
        with get_db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM feedback_replies').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
