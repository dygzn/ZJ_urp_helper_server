import os
import unittest
import sqlite3
import tempfile
from unittest.mock import patch

from pathlib import Path
import services.config_service as config_service
import database




def offline_app(case):
    import os
    import runpy
    from contextlib import ExitStack
    root = Path(__file__).resolve().parents[1]
    fixture_config = {'urp_urls': ['http://url1.test/urp/'], 'current_url_index': 0}
    for target in ('services.config_service.get_config', 'database.get_config',
                   'routes.data_routes.get_config', 'services.ad_config_service.get_config'):
        case.enterContext(patch(target, return_value=fixture_config))
    environment = {
        'FLASK_DEBUG': '0', 'SECRET_KEY': 'synthetic-session-key',
        'ADMIN_KEY': 'synthetic-admin-key', 'MERCHANT_NUM': 'synthetic-merchant',
        'PAY_SECRET_KEY': 'synthetic-payment-key',
    }
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, environment))
        stack.enter_context(patch('database.init_db'))
        stack.enter_context(patch('constants.MERCHANT_NUM', environment['MERCHANT_NUM']))
        stack.enter_context(patch('constants.PAY_SECRET_KEY', environment['PAY_SECRET_KEY']))
        loaded = runpy.run_path(str(root / 'app.py'), run_name='offline_url_app')
    return loaded


class AppErrorHandlingTests(unittest.TestCase):
    def setUp(self):
        loaded = offline_app(self)
        self.app = loaded['app']
        self.handler = loaded['handle_api_exception']
        cleanup = patch('services.temporary_session_service.start_temporary_session_cleanup')
        cleanup.start()
        self.addCleanup(cleanup.stop)
        self.client = self.app.test_client()

    def get_without_exception(self, path):
        try:
            return self.client.get(path)
        except Exception as exc:
            self.fail(f'GET {path} raised {type(exc).__name__}: {exc}')

    def test_favicon_returns_no_content(self):
        response = self.get_without_exception('/favicon.ico')

        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.data, b'')

    def test_sequential_database_blocks_reuse_connection_and_close_it_after_request(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {'database': {'sqlite_path': str(Path(directory) / 'isolated.db')}}
            with patch.object(database, 'get_config', return_value=config):
                with self.app.test_request_context('/'):
                    with database.get_db() as first:
                        first.execute('CREATE TABLE work (value INTEGER)')
                        first.execute('INSERT INTO work VALUES (1)')
                    with database.get_db() as second:
                        self.assertIs(first, second)
                        self.assertEqual(second.execute('SELECT value FROM work').fetchone()[0], 1)
                        with database.get_db() as nested:
                            self.assertIsNot(nested, second)
                        with self.assertRaises(RuntimeError):
                            with database.get_db() as failing:
                                failing.execute('INSERT INTO work VALUES (2)')
                                raise RuntimeError('rollback')
                        self.assertEqual(second.execute('SELECT COUNT(*) FROM work').fetchone()[0], 1)
                with self.assertRaises(sqlite3.ProgrammingError):
                    first.execute('SELECT 1')

    def test_only_current_versioned_static_assets_are_immutable(self):
        filename = 'js/appearance.js'
        version = (Path(self.app.static_folder) / filename).stat().st_mtime_ns
        for suffix, cacheable in ((f'?v={version}', True), ('?v=1', False), ('', False)):
            with self.subTest(suffix=suffix):
                response = self.client.get('/static/' + filename + suffix)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.cache_control.immutable, cacheable)
                response.close()

    def test_static_replacement_during_send_does_not_cache_old_content_under_new_version(self):
        from flask import Flask

        with tempfile.TemporaryDirectory() as directory:
            self.app.static_folder = directory
            asset = Path(directory) / 'example.js'
            asset.write_text('old', encoding='utf-8')
            old_version = asset.stat().st_mtime_ns
            new_version = old_version + 2_000_000_000

            def send_then_replace(_app, _filename):
                asset.write_text('new', encoding='utf-8')
                os.utime(asset, ns=(new_version, new_version))
                return self.app.response_class('old')

            with patch.object(Flask, 'send_static_file', autospec=True, side_effect=send_then_replace):
                response = self.client.get(f'/static/example.js?v={new_version}')
            self.assertEqual(response.get_data(as_text=True), 'old')
            self.assertFalse(response.cache_control.immutable)

    def test_missing_web_page_remains_not_found(self):
        response = self.get_without_exception('/definitely-missing-page')

        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.is_json)

    def test_missing_api_returns_json_not_found(self):
        response = self.get_without_exception('/api/definitely-missing')

        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.is_json)
        self.assertEqual(response.get_json()['success'], False)

    def test_api_runtime_error_keeps_existing_json_500_contract(self):
        with self.app.test_request_context('/api/test-error'):
            response, status = self.handler(
                RuntimeError('boom')
            )

        self.assertEqual(status, 500)
        self.assertEqual(
            response.get_json(),
            {
                'success': False,
                'message': '服务器内部错误，请稍后重试',
            },
        )

    def test_home_page_still_loads(self):
        with patch('services.config_service.get_config', return_value={}), patch('services.ad_config_service.get_config', return_value={}):
            response = self.get_without_exception('/')

        self.assertEqual(response.status_code, 200)

    def test_removed_automation_endpoints_return_not_found(self):
        for method, url in [('GET', '/api/member/api-key'), ('POST', '/api/member/api-key'),
                            ('POST', '/api/shortcut/query')]:
            with self.subTest(method=method, url=url):
                response = self.client.open(url, method=method, json={})
                self.assertEqual(response.status_code, 404)
                self.assertFalse(response.get_json()['success'])

    def test_remaining_feature_routes_still_enforce_authentication(self):
        with patch('auth.get_user_by_device', return_value=None):
            for url in ['/api/schedule', '/api/exams', '/api/grades/current',
                        '/api/member/status', '/api/lab/status', '/api/feedback']:
                with self.subTest(url=url):
                    response = self.client.get(url)
                    self.assertNotEqual(response.status_code, 404)
                    self.assertFalse(response.get_json()['success'])

    def test_home_removes_automation_navigation_and_keeps_common_feature_actions(self):
        from bs4 import BeautifulSoup
        with patch('services.config_service.get_config', return_value={}), patch('services.ad_config_service.get_config', return_value={}):
            response = self.client.get('/')
        soup = BeautifulSoup(response.data, 'html.parser')
        self.assertFalse(soup.select('[data-page="shortcut-api"], #page-shortcut-api'))
        actions = [button['onclick'] for button in soup.select('.home-feature-grid button')]
        self.assertEqual(actions, [
            "openHomeShortcut('grades')", "openHomeShortcut('course-selection')",
            "openHomeShortcut('lab')", "openHomeShortcut('evaluation')",
            "openHomeShortcut('classrooms')", "openHomeShortcut('papers')",
        ])
        for destination in ('classrooms', 'papers'):
            self.assertEqual(len(soup.select(f'#page-more [data-page="{destination}"]')), 1)
            self.assertEqual(len(soup.select(f'#sidebar [data-page="{destination}"]')), 1)
        self.assertIsNotNone(soup.select_one('#page-classrooms [data-mode="weekly"]'))
        self.assertEqual(soup.select_one('#home-page-heading').get_text(strip=True), '今日日程')
        self.assertIsNotNone(soup.select_one('#home-exams button[onclick="openHomeShortcut(\'exams\')"]'))
        self.assertIsNotNone(soup.select_one('.sidebar-nav a[data-page="schedule"]'))

    def test_member_previews_match_benefits_with_either_grades_setting(self):
        from bs4 import BeautifulSoup
        from flask import render_template

        for required in (False, True):
            with self.subTest(required=required), self.app.test_request_context('/'):
                html = render_template('index.html', ad={}, grades_require_member=required)
                soup = BeautifulSoup(html, 'html.parser')
                names = [item.get_text(strip=True) for item in soup.select('.member-benefits strong')]
                self.assertIn('教务查询', names)
                self.assertEqual('成绩与绩点' in names, required)
                for selector in ('#home-member-desc', '#more-member-strip-desc'):
                    self.assertEqual(soup.select_one(selector).get_text(strip=True), '、'.join(names))
                self.assertEqual(soup.select_one('.member-support-note').get_text(strip=True),
                                 '你什么也不会额外得到，但是会让管理员很开心')

    def test_grades_holiday_notice_rendering_and_member_status_flags(self):
        from bs4 import BeautifulSoup
        from flask import render_template

        with self.app.test_request_context('/'):
            # 页面打开期间配置可能变更。首屏不声明当前免费，交由实际查询结果和会员状态共同确认。
            for options in ({'grades_require_member': False}, {'grades_require_member': True}, {}):
                with self.subTest(options=options):
                    html = render_template('index.html', ad={}, **options)
                    notice = BeautifulSoup(html, 'html.parser').select_one('#page-grades #grades-holiday-notice')
                    self.assertTrue(notice.has_attr('hidden'))
                    self.assertEqual(notice.select_one('#grades-free-status').get_text(strip=True), '')
                    self.assertIn('假期查分高峰期', notice.get_text(strip=True))
                    self.assertIn('本学期不再提醒', notice.select_one('#grades-notice-dismiss')['aria-label'])

        with tempfile.TemporaryDirectory() as directory:
            sqlite_path = os.path.join(directory, 'member_notice.db')
            base_cfg = {
                'urp_urls': ['http://url1.test/urp/'],
                'current_url_index': 0,
                'database': {'type': 'sqlite', 'sqlite_path': sqlite_path},
            }
            database.init_db(base_cfg, admin_username='admin')
            with database.get_db(base_cfg) as conn:
                conn.execute(
                    "INSERT INTO memberships (username, member_type, expire_time, create_time) VALUES (?, ?, ?, ?)",
                    ('vip_user', 'basic', '2099-01-01T00:00:00', '2026-01-01T00:00:00'),
                )

            cases = [
                ('free_user', False, False, False),
                ('vip_user', False, True, False),
                ('free_user', True, False, True),
            ]
            for username, require_member, expected_is_member, expected_require_flag in cases:
                cfg = {**base_cfg, 'grades_require_member': require_member}
                with self.subTest(username=username, require_member=require_member), \
                     patch.object(config_service, 'get_config', return_value=cfg), \
                     patch('database.get_config', return_value=cfg), \
                     patch('auth.get_user_by_device', return_value={'username': username, 'device_id': 'dev-1'}):
                    resp = self.client.get('/api/member/status', headers={'X-Device-ID': 'dev-1'})
                    payload = resp.get_json()
                    self.assertTrue(payload['success'])
                    self.assertEqual(payload['data']['is_member'], expected_is_member)
                    self.assertEqual(payload['data']['grades_require_member'], expected_require_flag)

    def test_request_url_is_snapshotted_before_view_dispatch(self):
        current = {'url': 'http://url1.test/'}

        def current_config():
            return {
                'urp_urls': [current['url']],
                'current_url_index': 0,
            }

        with patch.object(
            config_service,
            'get_config',
            side_effect=current_config,
        ) as get_config:
            with self.app.test_request_context('/favicon.ico'):
                self.assertIsNone(self.app.preprocess_request())
                current['url'] = 'http://url2.test/'
                first = config_service.get_current_urp_url()

            with self.app.test_request_context('/favicon.ico'):
                self.assertIsNone(self.app.preprocess_request())
                second = config_service.get_current_urp_url()

        self.assertEqual(first, 'http://url1.test/')
        self.assertEqual(second, 'http://url2.test/')
        self.assertEqual(get_config.call_count, 2)


if __name__ == '__main__':
    unittest.main()
