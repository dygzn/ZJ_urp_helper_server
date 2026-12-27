"""读取池只负责本地日程，启动、过期清理、写入和静态发布不抢主池工作。"""
import os
from pathlib import Path
import re
import runpy
import tempfile
import unittest
from unittest.mock import patch

import database
from services import temporary_session_service
from services.static_release import publish_assets

ROOT = Path(__file__).resolve().parents[1]


class ReadPoolTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp)
        self.enterContext(patch.dict(os.environ, {
            'URP_WORKER_ROLE': 'local', 'FLASK_DEBUG': '1', 'SECRET_KEY': 'synthetic',
            'ADMIN_KEY': 'synthetic', 'URP_STATIC_RELEASES': '1',
        }))
        self.enterContext(patch('constants.MERCHANT_NUM', 'test'))
        self.enterContext(patch('constants.PAY_SECRET_KEY', 'test'))
        with patch('database.init_db') as init, patch('services.static_release.publish_assets') as publish, \
                patch('services.urp_routing_store.initialize_routing_store') as routing:
            self.loaded = runpy.run_path(str(ROOT / 'app.py'), run_name='offline_pool')
            init.assert_not_called()
            routing.assert_not_called()
            publish.assert_not_called()
        self.client = self.loaded['app'].test_client()

    def test_only_known_reads_allowed_and_no_background_jobs(self):
        with patch('threading.Thread.start', side_effect=AssertionError('background start')):
            self.loaded['start_background_workers']()
            for path in ('/api/check_bind', '/api/grades/gpa', '/api/admin/overview', '/', '/api/lab/status'):
                self.assertEqual(self.client.get(path).status_code, 404)
            for path in ('/api/login', '/api/update_schedule', '/api/grades/current', '/api/schedule'):
                self.assertEqual(self.client.post(path).status_code, 404)
            response = self.client.get('/api/schedule')
            self.assertFalse(response.json['success'])
            self.assertIn('绑定', response.json['message'])
            self.assertEqual(self.client.get('/api/wechat/schedule').status_code, 401)

    def test_proxy_matches_only_local_reads(self):
        text = (ROOT / 'deploy/local-reads.conf').read_text()
        pattern = re.search(r'location ~ (\S+) ', text)[1]
        for rule in self.loaded['app'].url_map.iter_rules():
            self.assertEqual(bool(re.match(pattern, rule.rule)), rule.rule in self.loaded['LOCAL_READ_PATHS'])

    def test_expired_temporary_session_stays_for_main_pool_cleanup(self):
        database.init_db()
        with database.get_db() as conn:
            conn.execute('INSERT INTO temporary_sessions (device_id,session_id,username,expires_at) '
                         'VALUES (?, ?, ?, ?)', ('dev', 'a' * 32, 'user', 10))
        with patch.object(temporary_session_service, '_forget_runtime_state') as forget:
            self.assertFalse(self.client.get('/api/exams', headers={'X-Device-ID':'dev'}).json['success'])
            forget.assert_not_called()
            with database.get_db() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM temporary_sessions').fetchone()[0], 1)
            temporary_session_service.cleanup_expired_sessions()
            forget.assert_called_once_with('dev', 'user')


class AssetReleaseTests(unittest.TestCase):
    def test_full_graph_hash_and_retained_previous_version(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        module = root / 'js/modules/sample.js'
        module.parent.mkdir(parents=True)
        (root/'js/main.js').write_text("import './modules/sample.js'")
        (root/'js/private.env').write_text('not a public asset')
        module.write_text('first')
        initial, names = publish_assets(root)
        self.assertEqual(names, {'js/main.js', 'js/modules/sample.js'})
        self.assertEqual(publish_assets(root)[0], initial)
        module.write_text('second')
        current, _ = publish_assets(root)
        self.assertNotEqual(initial, current)
        for version, value in ((initial, 'first'), (current, 'second')):
            self.assertEqual((root/'releases'/version/'js/modules/sample.js').read_text(), value)
