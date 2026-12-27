"""公共公告与聊天轮询按设备隔离，兼容原独立接口。"""
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from database import get_db, init_db
from routes.chat_routes import chat_bp
from routes.misc_routes import misc_bp


class IndicatorPollTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch('database.get_config', return_value={
            'database': {'type': 'sqlite', 'sqlite_path': str(Path(root) / 'test.db')},
        }))
        init_db()
        with get_db() as conn:
            conn.execute("INSERT INTO user_account VALUES ('student', '', 'now', 'now', 'now')")
            conn.execute("INSERT INTO users (device_id, username, password, bind_time) VALUES ('a', 'student', '', 'now')")
            conn.execute('UPDATE chat_settings SET enabled = 1 WHERE id = 1')
            conn.executemany('INSERT INTO announcements VALUES (?, ?, ?, ?, ?)', [
                (1, '最早', 'body', '2026-12-01', 1), (2, '最新', 'body' * 4096, '2026-12-02', 1),
                (3, '已下架', 'body', '2026-12-03', 0),
            ])
            conn.execute("INSERT INTO user_read_announcements VALUES ('a', 2, 'now', 1)")
        app = Flask(__name__)
        app.secret_key = 'test-only'
        app.register_blueprint(chat_bp)
        app.register_blueprint(misc_bp)
        self.client = app.test_client()

    def poll(self, path='/api/announcements', device='a'):
        return self.client.get(path, headers={'X-Device-ID': device, 'X-Announcement-Summary': '1'})

    def test_only_preview_and_count_even_for_guests_and_all_read(self):
        legacy = self.client.get('/api/announcements', headers={'X-Device-ID': 'a'}).json
        self.assertNotIn('announcement_summary', legacy)
        self.assertEqual(legacy['announcements'][0]['content'], 'body' * 4096)
        self.assertTrue(legacy['announcements'][0]['never_show'])
        with patch('auth.get_user_by_device', side_effect=AssertionError('公告意外查询身份')):
            summary = self.poll()
            self.assertEqual(summary.headers['Cache-Control'], 'private, no-store')
            self.assertEqual(summary.json, {'success': True, 'announcement_summary': {
                'success': True, 'unread_count': 1, 'preview': {'id': 1, 'title': '最早'},
            }})
            self.assertEqual(self.poll(device='guest').json['announcement_summary']['unread_count'], 2)
        self.client.post('/api/announcements/1/read', headers={'X-Device-ID': 'a'}, json={})
        self.assertEqual(self.poll().json['announcement_summary'], {
            'success': True, 'unread_count': 0, 'preview': {'id': 2, 'title': '最新'},
        })
        with get_db() as conn:
            conn.execute('UPDATE announcements SET is_active = 0')
        self.assertEqual(self.poll().json['announcement_summary'], {
            'success': True, 'unread_count': 0, 'preview': None,
        })

    def test_chat_contract_including_expired_disabled_and_database_errors(self):
        def compare(device, status):
            legacy = self.client.get('/api/chat/unread', headers={'X-Device-ID': device})
            combined = self.poll('/api/chat/unread', device)
            self.assertEqual(legacy.status_code, status)
            self.assertEqual(combined.status_code, status)
            self.assertEqual(combined.headers['Cache-Control'], 'private, no-store')
            payload = combined.json
            self.assertEqual(payload.pop('announcement_summary'), self.poll(device=device).json['announcement_summary'])
            self.assertEqual(payload, legacy.json)
            self.assertNotIn('body', combined.text)

        compare('a', 200)
        compare('unknown', 401)
        with patch('services.chat_service.unread', side_effect=sqlite3.OperationalError()):
            compare('a', 503)
        with get_db() as conn:
            conn.execute('UPDATE chat_settings SET enabled = 0')
        compare('a', 403)

    def test_mixed_offsets_supply_only_sortable_metadata(self):
        with get_db() as conn:
            conn.execute("UPDATE announcements SET create_time='2026-01-02T00:30:00+08:00' WHERE id=2")
            conn.execute("UPDATE announcements SET create_time='2026-01-01T17:00:00Z' WHERE id=1")
        items = self.poll(device='other').json['announcement_summary']['items']
        self.assertEqual([r['id'] for r in items], [2, 1])
        self.assertTrue(all(set(item) == {'id', 'title', 'create_time', 'is_read'} for item in items))

    def test_announcement_error_keeps_authenticated_chat_response(self):
        old = self.client.get('/api/chat/unread', headers={'X-Device-ID': 'a'}).json
        with patch('routes.misc_routes.get_db', side_effect=sqlite3.OperationalError('private')):
            self.assertEqual(self.poll().status_code, 503)
            response = self.poll('/api/chat/unread')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('private', response.text)
        payload = response.json
        self.assertFalse(payload.pop('announcement_summary')['success'])
        self.assertEqual(payload, old)
