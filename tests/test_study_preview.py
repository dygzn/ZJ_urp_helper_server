"""单周预览、取消及调整均使用隔离的教务样本和 SQLite。"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from flask import Flask

import database
from routes.data_routes import data_bp
from services import classroom_service, urp_service
from services.personal_schedule_service import CHINA
from services.study_service import saved_study_entries


class StudyPreviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = '2026-09-07'
        self.config = dict(semester_start=self.first, database={
            'type': 'sqlite', 'sqlite_path': str(root / 'plans.db')})
        database.init_db(self.config)
        for account in ['alice', 'bob', 'other']:
            (root / 'users' / account).mkdir(parents=True)
        own = root/'users'/'alice'
        self.course = dict(校区='东', 教学楼='A', 教室='201', 星期=1, 节次=3, 节数=2)
        (own/'schedule.json').write_text(json.dumps({'1': [self.course]}))
        (own/'exams.json').write_text(json.dumps({'1': [dict(考试星期='1', 课程='考试', 考试时间='13:00-14:00')]}))
        (root/'users'/'other'/'schedule.json').write_text(json.dumps({
            '1': [dict(self.course, 星期=2)], '2': [self.course]}))
        self.enterContext(patch.multiple(classroom_service, _ROOT=root/'users', _CACHE=root/'index.json'))
        self.enterContext(patch('routes.data_routes.get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, 'get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, 'user_data_file',
                                side_effect=lambda user, name: str(root/'users'/user/name)))
        self.enterContext(patch('auth.get_user_by_device', side_effect=lambda device:
                                {'username': 'bob' if device == 'guest' else 'alice'}))
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        self.client = app.test_client()

    def submit(self, save=False, **values):
        payload = dict(account='alice', first=self.first, week=1, revision=0, start=500, end=1065)
        payload.update(values)
        return self.client.open('/api/study-plan' if save else '/api/study-plan/preview',
                                method='PUT' if save else 'POST', json=payload, headers={'X-Device-ID': 'phone'})

    def read(self, week=1, device='laptop'):
        return self.client.get('/api/study-plan', query_string=dict(week=week, first=self.first),
                               headers={'X-Device-ID': device}).json['data']

    def test_preview_only_and_free_gaps(self):
        preview = self.submit().json['data']
        self.assertFalse(preview['confirmed'])
        slots = preview['slots']
        self.assertEqual({s['day'] for s in slots}, set(range(1, 8)))
        for day, expected in [(1, [(500, 615), (715, 780), (840, 1065)]),
                              (2, [(500, 615), (715, 1065)]), (3, [(500, 1065)])]:
            self.assertEqual([(s['start'], s['end']) for s in slots if s['day'] == day], expected)
        self.assertEqual({e['name'] for e in preview['entries']}, {'东 A 201'})
        self.assertEqual(self.submit(start=600, end=615).json['data']['slots'], [])
        self.assertEqual(self.submit(building='不存在').json['data']['slots'], [])
        self.assertEqual(self.read()['revision'], 0)
        self.assertEqual(saved_study_entries('alice', self.config, 1, 25), [])

    def test_cancel_adjust_save_and_reopen(self):
        slots = self.submit().json['data']['slots'][1:]
        slots[0]['start'] = 740
        self.assertEqual(self.submit(slots=slots).json['data']['slots'], slots)
        self.assertEqual(self.read()['slots'], [])
        result = self.submit(True, slots=slots).json['data']
        self.assertTrue(result['confirmed'])
        self.assertEqual(self.read(), result)
        self.assertFalse(self.read(2)['confirmed'])
        self.assertFalse(self.read(device='guest')['confirmed'])
        self.assertEqual(self.submit(True, slots=[]).status_code, 409)
        self.assertEqual(self.submit(revision=1).json['data'], result)
        self.assertFalse(self.submit(revision=1, replace=True).json['data']['confirmed'])
        self.assertEqual(self.read(), result)
        with patch.object(urp_service, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 9, 7, 12, 25, tzinfo=CHINA)
            agenda = urp_service.get_urgent_event('alice')
        self.assertEqual(agenda['current']['type'], 'study')
        self.assertEqual(agenda['current']['time'], '12:20-13:00')
        self.assertEqual(self.submit(True, revision=1, week=2, slots=[]).status_code, 200)
        self.assertEqual(self.read()['slots'], slots)
        self.assertTrue(self.submit(week=2, revision=2).json['data']['confirmed'])
        self.assertEqual(self.submit(week=2, revision=2).json['data']['slots'], [])

    def test_revalidate_at_confirmation(self):
        for save in (False, True):
            for day, start in ((1, 620), (1, 795), (2, 620)):
                payload = [dict(day=day, start=start, end=start+30)]
                self.assertEqual(self.submit(save, slots=payload).status_code, 400)
        self.assertEqual(self.submit(account='bob').status_code, 409)
        self.assertFalse(self.read()['confirmed'])

    def test_independent_week_overrides_for_legacy_repeating_plan(self):
        old = dict(day=4, start=750, end=870, campus='', building='')
        response = self.client.put('/api/study-plan', headers={'X-Device-ID':'phone'},
                                   json=dict(account='alice', first=self.first, revision=0, slots=[old]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.submit(revision=1).json['data']['slots'], [old])
        self.assertEqual(self.submit(True, revision=1, slots=[]).status_code, 200)
        self.assertEqual(self.read(1)['slots'], [])
        self.assertEqual(self.read(2)['slots'], [old])
        self.assertEqual([s['week'] for s in saved_study_entries('alice', self.config, 1, 25)], [2])

    def test_time_and_revision_errors_never_write(self):
        for changes in [dict(week=26), dict(week=True), dict(start=359), dict(end=500),
                        dict(slots=[dict(day=8, start=500, end=600)])]:
            self.assertEqual(self.submit(**changes).status_code, 400)
        self.assertEqual(self.submit(first='2026-03-02').status_code, 409)
        self.assertEqual(self.submit(revision=7).status_code, 409)
        self.assertEqual(self.read()['revision'], 0)
