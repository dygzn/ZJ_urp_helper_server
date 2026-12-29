"""使用合成账号、临时目录与 Flask 测试客户端验证日程版本。"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from routes import data_routes
from services import calendar_snapshot, exam_cache_service, urp_service


class CalendarSnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory)
        self.folder = Path('user_data/26demo')
        self.folder.mkdir(parents=True)
        self.write('schedule', {'1': [{'课程名': '数学', '星期': 1, '节次': 1}]})
        self.write('exams', {'1': [{'课程': '数学', '座位号': '11'}]})
        self.config = {'semester_start': '2026-09-07'}
        self.user = dict(username='26demo', device_id='test', bind_time='first')
        self.binding = self.enterContext(patch('auth.get_user_by_device', return_value=self.user))
        self.enterContext(patch.object(data_routes, 'get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, '_get_freshman_year', return_value=2026))
        app = Flask(__name__)
        app.register_blueprint(data_routes.data_bp)
        self.client = app.test_client()

    def write(self, name, obj):
        path = self.folder / (name + '.tmp')
        path.write_text(json.dumps(obj), encoding='utf-8')
        path.replace(self.folder / (name + '.json'))

    def read(self, path='schedule', token='1', **headers):
        if token:
            headers['X-Calendar-Version'] = token
        response = self.client.get('/api/' + path, headers={'X-Device-ID': 'test', **headers})
        if response.json.get('version'):
            self.assertTrue(response.cache_control.no_store)
        return response.json

    def test_hits_check_binding_and_skip_both_file_readers(self):
        for kind in ('schedule', 'exams'):
            full = self.read(kind)
            token = full.pop('version')
            self.assertEqual(full, self.read(kind, None))
            self.binding.reset_mock()
            with patch.object(data_routes, 'get_schedule') as schedule, patch.object(data_routes, 'get_exams') as exams:
                self.assertEqual(self.read(kind, token), dict(success=True, account='26demo',
                                                            version=token, unchanged=True))
                self.binding.assert_called_once_with('test')
                schedule.assert_not_called()
                exams.assert_not_called()
            with patch('auth.get_user_by_device', return_value=None):
                self.assertFalse(self.read(kind, token)['success'])

    def test_sessions_exports_and_week_filters(self):
        token = self.read()['version']
        self.assertNotIn('version', self.read('schedule?week=2', token))
        with patch('services.study_service.saved_study_entries', return_value=[{'week': 1}]) as study:
            exported = self.read(token=token, **{'X-Include-Study': '1'})
            self.assertNotIn('version', exported)
            self.assertEqual(exported['data']['study_entries'], [{'week': 1}])
            study.assert_called_once()
        for field, value in [('device_id', 'other'), ('bind_time', 'again'), ('username', 'other')]:
            with patch.dict(self.user, {field: value}):
                full = self.read(token=token)
                self.assertNotEqual(full['version'], token)
                self.assertIn('data', full)
        for field, value in [('bind_time', None), ('temporary', True)]:
            with patch.dict(self.user, {field: value}):
                for kind in ('schedule', 'exams'):
                    self.assertEqual(self.read(kind, token), self.read(kind, None))

    def test_periods_semester_reset_and_reference_invalidate_schedule(self):
        token = self.read()['version']
        with patch.object(urp_service, '_get_freshman_year', return_value=2027):
            result = self.read(token=token)
            self.assertNotEqual(result['version'], token)
            self.assertFalse(result['data']['is_freshman'])
        self.write('schedule_reference', {'courses': [{'课程名': '参考'}]})
        changed = self.read(token=token)['version']
        self.assertNotEqual(changed, token)
        (self.folder / 'schedule.json').unlink()
        result = self.read(token=changed)
        self.assertEqual(result['data']['schedule_reference']['courses'][0]['课程名'], '参考')
        exam_token = self.read('exams')['version']
        self.config['semester_cache_reset_at_ns'] = max(p.stat().st_mtime_ns for p in self.folder.iterdir()) + 1
        self.assertTrue(self.read('exams', exam_token)['cache_stale'])
        self.assertIsNone(self.read(token=result['version'])['data']['schedule_reference'])

    def test_same_size_replacement_empty_and_malformed_exam(self):
        tokens = {kind: self.read(kind)['version'] for kind in ('schedule', 'exams')}
        path = self.folder / 'exams.json'
        modified = path.stat().st_mtime_ns
        self.write('exams', {'1': [{'课程': '数学', '座位号': '12'}]})
        os.utime(path, ns=(modified, modified))
        for kind, token in tokens.items():
            result = self.read(kind, token)
            self.assertEqual(result.get('data', result)['exams'][0]['seat'], '12')
        self.write('exams', {})
        self.assertTrue(self.read('exams', self.read('exams')['version'])['unchanged'])
        path.write_text('{', encoding='utf-8')
        with patch('builtins.print'):
            for kind in tokens:
                self.assertNotIn('version', self.read(kind))

    def test_confirmed_empty_exam_cache_and_missing_or_broken_files_are_distinct(self):
        path = self.folder / 'exams.json'
        for valid in ({}, [], {'1': [], '2': []}):
            self.write('exams', valid)
            with self.subTest(valid=valid):
                result = self.read('exams')
                self.assertTrue(result['empty_verified'])
                self.assertEqual(result['exams'], [])
                self.assertTrue(self.read('exams', result['version'])['unchanged'])
                with patch.dict(self.user, temporary=True):
                    self.assertTrue(self.read('exams')['empty_verified'])
        for content in (None, b'{', b'null', b'{"1": {}}', b'{"1": [null]}', b'{"invalid": []}',
                        b'[null]', b'{"1": [{}]}'):
            if content is None:
                path.unlink()
            else:
                path.write_bytes(content)
            with self.subTest(content=content), patch('builtins.print'):
                result = self.read('exams')
                self.assertFalse(result.get('empty_verified'))
                self.assertEqual(result['exams'], [])
                self.assertNotIn('version', result)

    def test_newer_daily_marker_must_identify_a_success_or_a_different_generation(self):
        self.write('exams', {})
        stat = (self.folder / 'exams.json').stat()
        semester = exam_cache_service.exam_semester(self.config)
        today = exam_cache_service.exam_today().isoformat()
        for value in ({}, {'date': 'broken'}, {'date': '2000-01-01'},
                      {'retry_at': 'bad', 'before': 'bad'}, {'retry_at': 1, 'before': stat.st_ino},
                      {'date': today, 'retry_at': 1, 'before': None}, {'retry_at': 1}, {'retry_at': 1, 'before': 'bad'}):
            with self.subTest(marker=value):
                self.write('daily_exams', dict(value, semester=semester))
                result = self.read('exams')
                self.assertFalse(result['empty_verified'])
                self.assertNotIn('version', result)
        for value in ({'date': today}, {'retry_at': 1, 'before': stat.st_ino + 1}, {'retry_at': 1, 'before': None}):
            self.write('daily_exams', dict(value, semester=semester))
            self.assertTrue(self.read('exams')['empty_verified'])
        marker = self.folder / 'daily_exams.json'
        marker.write_text('broken')
        os.utime(marker, ns=(stat.st_mtime_ns - 10**9,) * 2)
        self.assertTrue(self.read('exams')['empty_verified'])

    def test_empty_hit_during_publication_cannot_hide_new_exams(self):
        self.write('exams', {})
        token = self.read('exams')['version']
        failure = self.folder / '.exams.failed'
        failure.touch()
        revision = calendar_snapshot._file_revision

        def publish_during_check(path):
            result = revision(path)
            if Path(path).name == 'exams.json' and failure.exists():
                self.write('exams', [{'course':'新考试'}])
                failure.unlink()
            return result

        with patch.object(calendar_snapshot, '_file_revision', side_effect=publish_during_check):
            data = self.read('exams', token)
        self.assertNotIn('unchanged', data)
        self.assertEqual(data['exams'], [{'course':'新考试'}])

    def test_unversioned_empty_check_rejects_replaced_file(self):
        self.write('exams', {})

        def replace(*args, **kwargs):
            self.write('exams', [{'course': '新考试'}])
            return True

        with patch.object(exam_cache_service, '_valid_markers', side_effect=replace):
            self.assertFalse(self.read('exams', None).get('empty_verified'))

    def test_empty_exam_verification_follows_day_failure_and_semester_boundaries(self):
        self.write('exams', {})
        version = self.read('exams')['version']
        for marker in ('.exams.failed', 'daily_exams.json'):
            flag = self.folder / marker
            flag.write_text('{}')
            result = self.read('exams', version)
            self.assertNotIn('unchanged', result)
            self.assertFalse(result.get('empty_verified'))
            flag.unlink()
        with patch('services.exam_cache_service.exam_today', return_value=(
                datetime.now(urp_service.CHINA) + timedelta(days=1)).date()):
            result = self.read('exams', version)
            self.assertNotIn('unchanged', result)
            self.assertFalse(result.get('empty_verified'))
        self.config['semester_cache_reset_at_ns'] = 10**19
        result = self.read('exams', version)
        self.assertTrue(result['cache_stale'])
        self.assertFalse(result.get('empty_verified'))

    def test_concurrent_update_during_full_read_and_hit(self):
        original = data_routes.get_exams

        def racing_read(username):
            exams = original(username)
            self.write('exams', {})
            return exams

        with patch.object(data_routes, 'get_exams', side_effect=racing_read):
            self.assertEqual(self.read()['data']['exams'], [])
        token = self.read()['version']
        original_version = data_routes.calendar_version

        def racing_version(*args):
            result = original_version(*args)
            self.write('exams', [{'seat': '31'}])
            return result

        with patch.object(data_routes, 'calendar_version', side_effect=racing_version):
            updated = self.read(token=token)
        self.assertNotIn('version', updated)
        self.assertEqual(updated['data']['exams'], [{'seat': '31'}])

    def test_semester_change_during_revalidation_is_a_full_read(self):
        token = self.read()['version']
        changed = {'semester_start': '2027-03-01', 'semester_cache_reset_at_ns': 10**19}
        with patch.object(data_routes, 'get_config', side_effect=[self.config, changed]):
            updated = self.read(token=token)
        self.assertNotIn('version', updated)
        self.assertTrue(updated['data']['cache_stale'])
        self.assertEqual(updated['data']['semester_start'], changed['semester_start'])
