"""读取池只负责本地日程，启动、过期清理、写入和静态发布不抢主池工作。"""
import os
from pathlib import Path
import re
import runpy
import tempfile
import time
import unittest
from unittest.mock import patch

import database
from services import temporary_session_service
from services.static_release import prepare_handover, prune_assets, publish_assets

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
    def _asset_root(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'js/modules').mkdir(parents=True)
        (root / 'js/main.js').write_text("import './modules/lazy.js'")
        (root / 'js/modules/lazy.js').write_text('original')
        return root

    def test_publication_preserves_existing_release_parent_mode(self):
        root = self._asset_root()
        releases = root / 'releases'
        releases.mkdir()
        releases.chmod(0o2775)
        before = releases.stat().st_mode
        publish_assets(root)
        self.assertEqual(releases.stat().st_mode, before)

    def test_refuse_to_advertise_a_damaged_existing_release(self):
        for damage in ('missing', 'changed', 'symlink'):
            with self.subTest(damage=damage):
                root = self._asset_root()
                version, _ = publish_assets(root)
                module = root / 'releases' / version / 'js/modules/lazy.js'
                if damage == 'changed':
                    module.write_text('modified')
                else:
                    module.unlink()
                    if damage == 'symlink':
                        module.symlink_to(root / 'js/modules/lazy.js')
                with self.assertRaises(OSError):
                    publish_assets(root)
                # 已经标记为不可变的版本不允许原地修补。
                self.assertEqual(module.exists(), damage != 'missing')
                if damage == 'changed':
                    self.assertEqual(module.read_text(), 'modified')
                self.assertEqual((root / 'js/modules/lazy.js').read_text(), 'original')

    def test_flask_falls_back_to_original_module_when_release_is_damaged(self):
        root = self._asset_root()
        version, _ = publish_assets(root)
        (root / 'releases' / version / 'js/modules/lazy.js').unlink()
        with patch.dict(os.environ, {'URP_WORKER_ROLE': '', 'URP_STATIC_RELEASES': '1',
                                     'FLASK_DEBUG': '1', 'SECRET_KEY': 'synthetic', 'ADMIN_KEY': 'synthetic'}), \
                patch('constants.MERCHANT_NUM', 'synthetic'), patch('constants.PAY_SECRET_KEY', 'synthetic'), \
                patch('database.init_db'), patch('services.urp_routing_store.initialize_routing_store'), \
                patch('services.static_release.publish_assets', side_effect=lambda _: publish_assets(root)), \
                self.assertLogs('offline_release', level='DEBUG') as logs:
            loaded = runpy.run_path(str(ROOT / 'app.py'), run_name='offline_release')
        self.assertIn('无法发布静态资源', '\n'.join(logs.output))
        app = loaded['app']
        app.static_folder = str(root)
        with app.test_request_context():
            url = loaded['static_versioned']('js/modules/lazy.js')
        self.assertTrue(url.startswith('/static/js/modules/lazy.js?v='))
        with app.test_client().get(url) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b'original')

    def test_concurrent_publisher_only_accepts_intact_winner(self):
        rename = Path.rename
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                root = self._asset_root()

                def other_worker_wins(stage, target):
                    # 模拟另一个 worker 已经发布，当前 worker 只能校验胜出的目录。
                    winner = root / 'releases/other-worker'
                    (winner / 'js/modules').mkdir(parents=True)
                    (winner / 'js/main.js').write_bytes((stage / 'js/main.js').read_bytes())
                    if not damaged:
                        (winner / 'js/modules/lazy.js').write_bytes((stage / 'js/modules/lazy.js').read_bytes())
                    rename(winner, target)
                    raise FileExistsError

                with patch.object(Path, 'rename', other_worker_wins):
                    if damaged:
                        with self.assertRaises(OSError):
                            publish_assets(root)
                    else:
                        version, _ = publish_assets(root)
                        self.assertTrue((root / 'releases' / version / 'js/modules/lazy.js').is_file())
                self.assertEqual(len(list((root / 'releases').iterdir())), 1)

    def test_untrusted_previous_backup_skips_cleanup(self):
        for issue in ('missing', 'empty', 'unpublished', 'symlink', 'damaged', 'linked_release'):
            with self.subTest(issue=issue):
                root = self._asset_root()
                previous = root / 'backup'
                versions = []
                for i in range(7):
                    (root / 'js/modules/lazy.js').write_text(str(i))
                    path = root / 'releases' / publish_assets(root)[0]
                    os.utime(path, (i, i))
                    versions.append(path)
                if issue == 'symlink':
                    previous.symlink_to(versions[0], target_is_directory=True)
                elif issue != 'missing':
                    previous.mkdir()
                    if issue != 'empty':
                        (previous / 'js/modules').mkdir(parents=True)
                        (previous / 'js/main.js').write_bytes((root / 'js/main.js').read_bytes())
                        (previous / 'js/modules/lazy.js').write_text('unknown' if issue == 'unpublished' else '0')
                if issue == 'damaged':
                    (versions[0] / 'js/modules/lazy.js').unlink()
                if issue == 'linked_release':
                    versions[0].rename(root / 'elsewhere')
                    versions[0].symlink_to(root / 'elsewhere', target_is_directory=True)
                stamps = [path.stat().st_mtime_ns for path in versions]
                self.assertEqual(prune_assets(root, previous, previous_version=versions[0].name), [])
                self.assertEqual(stamps, [path.stat().st_mtime_ns for path in versions])

    def test_partial_backup_matching_another_release_cannot_hide_old_version(self):
        root = self._asset_root()
        module = root / 'js/modules/lazy.js'
        module.unlink()
        # 缺失模块的备份刚好等于另一个完整的历史版本。
        partial = root / 'releases' / publish_assets(root)[0]
        versions = []
        for i in range(7):
            module.write_text(str(i))
            path = root / 'releases' / publish_assets(root)[0]
            os.utime(path, (i, i))
            versions.append(path)
        module.write_text('0')
        self.assertFalse(prepare_handover(root, partial, previous_version=versions[0].name))
        self.assertTrue((root / 'releases/.unconfirmed-handover').is_file())
        self.assertTrue(all(v.is_dir() for v in versions))
        module.write_text('6')
        later = time.time() + 8 * 86400
        for expected in (versions[0].name, '', None):
            with patch('services.static_release.time.time', return_value=later):
                self.assertEqual(prune_assets(root, partial, previous_version=expected), [])
                self.assertTrue(all(v.is_dir() for v in versions))
            later += 8 * 86400

    def test_preparation_only_protects_and_survives_interrupted_cleanup(self):
        root = self._asset_root()
        module = root / 'js/modules/lazy.js'
        versions = []
        for i in range(8):
            module.write_text(str(i))
            path = root / 'releases' / publish_assets(root)[0]
            os.utime(path, (i, i))
            versions.append(path)
        module.write_text('0')
        now = time.time()
        self.assertTrue(prepare_handover(root, versions[0], previous_version=versions[0].name))
        self.assertTrue(all(v.is_dir() for v in versions))
        self.assertGreaterEqual(versions[0].stat().st_mtime, now - 1)
        # 0 切换到 7，健康检查后脚本被中断。第二天 7 切换到 6 时旧版本 0 仍受保护。
        module.write_text('6')
        with patch('services.static_release.time.time', return_value=now + 86400):
            self.assertTrue(prune_assets(root, versions[7], previous_version=versions[7].name))
        self.assertTrue(versions[0].is_dir())

    def test_health_check_must_serve_the_current_version_before_cleanup(self):
        root = self._asset_root()
        versions = []
        for i in range(6):
            (root / 'js/modules/lazy.js').write_text(str(i))
            path = root / 'releases' / publish_assets(root)[0]
            os.utime(path, (i, i))
            versions.append(path)
        now = time.time()
        old = versions[-1].name
        self.assertEqual(prune_assets(root, root, active_version=versions[0].name, previous_version=old), [])
        self.assertTrue(all(v.is_dir() for v in versions))
        self.assertEqual(prune_assets(root, root, active_version=old, previous_version=old), [])
        with patch('services.static_release.time.time', return_value=now + 8 * 86400):
            self.assertEqual(set(prune_assets(root, root, active_version=old, previous_version=old)),
                             {versions[0].name, versions[1].name})

    def test_failed_handover_protects_later_rollback_and_new_release(self):
        root = self._asset_root()
        versions = []
        for i in range(8):
            (root / 'js/modules/lazy.js').write_text(str(i))
            path = root / 'releases' / publish_assets(root)[0]
            os.utime(path, (i, i))
            versions.append(path)
        day = 86400
        now = time.time()
        # 0 长期在用，刚切换到 7 时丢失备份。随后又回退到很早发布的 1。
        with patch('services.static_release.time.time', return_value=now):
            self.assertEqual(prune_assets(root, root / 'missing', previous_version=versions[0].name), [])
        (root / 'js/modules/lazy.js').write_text('1')
        with patch('services.static_release.time.time', return_value=now + day):
            self.assertEqual(prune_assets(root, versions[7], previous_version=versions[7].name), [])
        # 在暂停期间又从 1 切换到 6，需为 1 单独从此时重新计时。
        (root / 'js/modules/lazy.js').write_text('6')
        with patch('services.static_release.time.time', return_value=now + 6 * day):
            self.assertEqual(prune_assets(root, versions[1], previous_version=versions[1].name), [])
        self.assertTrue(all(v.is_dir() for v in versions))
        with patch('services.static_release.time.time', return_value=now + 8 * day):
            self.assertIn(versions[0].name, prune_assets(root, root, previous_version=versions[6].name))
        self.assertTrue(versions[1].is_dir())

    def test_prune_only_expired_intact_releases_after_successful_publish(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        previous = root / 'backup'
        previous.mkdir()
        (previous / 'js').mkdir()
        (previous / 'js/main.js').write_text('1')
        (root / 'js').mkdir()
        releases = root / 'releases'
        versions = []
        for i in range(10):
            (root / 'js/main.js').write_text(str(i))
            path = releases / publish_assets(root)[0]
            os.utime(path, (i, i))
            versions.append(path)
        # 旧站点连续服务了很久，当前版本则是一次回退。均不能按目录创建时间淘汰。
        (root / 'js/main.js').write_text('0')
        (versions[2] / 'private.txt').write_text('unmanaged')
        (versions[3] / 'js/main.js').write_text('changed')
        linked = releases / ('a' * 24)
        linked.symlink_to(previous, target_is_directory=True)
        staging = releases / 'tmp_unpublished'
        staging.mkdir()
        for i in range(6, 10):
            stamp = time.time() - 100 + i
            os.utime(versions[i], (stamp, stamp))
        self.assertEqual(set(prune_assets(root, previous, previous_version=versions[1].name)),
                         {versions[4].name, versions[5].name})
        self.assertEqual({i for i, v in enumerate(versions) if not v.exists()}, {4, 5})
        self.assertGreater(versions[1].stat().st_mtime, 10)
        self.assertTrue(linked.is_symlink())
        self.assertTrue(staging.is_dir())
        self.assertEqual((previous / 'js/main.js').read_text(), '1')

    def test_unmanaged_directories_do_not_count_as_recent_releases(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'js').mkdir()
        paths = []
        for i in range(5):
            (root / 'js/main.js').write_text(str(i))
            paths.append(root / 'releases' / publish_assets(root)[0])
            os.utime(paths[-1], (i, i))
        for char in 'abc':
            (root / 'releases' / (char * 24)).mkdir()
        self.assertEqual(prune_assets(root, root, previous_version=paths[-1].name), [paths[0].name])
        self.assertTrue(all(path.is_dir() for path in paths[1:]))

    def test_prune_skips_missing_current_release_and_symlinked_root(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'js').mkdir()
        for i in range(6):
            (root / 'js/main.js').write_text(str(i))
            os.utime(root / 'releases' / publish_assets(root)[0], (i, i))
        (root / 'js/main.js').write_text('unpublished')
        self.assertEqual(prune_assets(root, root), [])
        (root / 'js/main.js').write_text('5')
        (root / 'releases').rename(root / 'elsewhere')
        (root / 'releases').symlink_to(root / 'elsewhere', target_is_directory=True)
        self.assertEqual(prune_assets(root, root), [])
        self.assertEqual(sum(p.is_dir() for p in (root / 'elsewhere').iterdir()), 6)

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
