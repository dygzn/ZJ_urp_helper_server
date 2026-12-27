"""用两个设备和独立临时数据库核对自习数据在各入口的一致性。"""
import json
import os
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


class StudySyncTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = '2026-09-07'
        self.config = dict(semester_start=self.first, database={
            'type':'sqlite', 'sqlite_path':str(folder / 'study.db'),
        })
        database.init_db(self.config)
        root = folder / 'users'
        for account in ['alice', 'bob', 'other']:
            (root / account).mkdir(parents=True)
            (root / account / 'exams.json').write_text('{}')
        self.exams = root/'alice'/'exams.json'
        (root/'alice'/'schedule.json').write_text(json.dumps({'1':[dict(课程名='英语', 星期=5, 节次=2)]}))
        courses = [{'校区':'东校区', '教学楼':'A', '教室':room, '星期':1, '节次':period, '节数':2}
                   for room, period in [('201', 7), ('202', 1)]]
        (root/'other'/'schedule.json').write_text(json.dumps({'1':courses,'2':courses}))
        self.enterContext(patch.multiple(classroom_service, _ROOT=root, _CACHE=folder/'index.json'))
        self.enterContext(patch('routes.data_routes.get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, 'get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, 'user_data_file',
                                side_effect=lambda user, name: str(root / user / name)))
        device_map = {'phone': 'alice', 'laptop': 'alice', 'guest': 'bob'}
        self.enterContext(patch('auth.get_user_by_device', side_effect=lambda d:
                                {'username':device_map[d]} if d in device_map else None))
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        self.client = app.test_client()
        self.slot = dict(day=1, start=500, end=1065, campus='东校区', building='A')

    def get(self, device, path='/api/study-plan', **headers):
        return self.client.get(path, headers={'X-Device-ID':device, **headers})

    def put(self, device, revision, slots, **changes):
        payload = dict(account='alice', first=self.first, revision=revision, slots=slots)
        return self.client.put('/api/study-plan', headers={'X-Device-ID':device}, json={**payload, **changes})

    def test_cross_device_conflict_and_isolation(self):
        self.assertEqual(self.get('unknown').status_code, 401)
        self.assertEqual(self.put('unknown', 0, [self.slot]).status_code, 401)
        self.assertEqual(self.put('guest', 0, [self.slot]).status_code, 409)
        self.assertEqual(self.put('phone', 0, [self.slot]).status_code, 200)
        self.assertEqual(self.get('guest').json['data']['slots'], [])
        self.assertEqual(self.get('laptop').json['data']['slots'], [self.slot])
        change = dict(self.slot, start=600)
        self.assertEqual(self.put('laptop', 1, [change]).status_code, 200)
        self.assertEqual(self.put('phone', 1, []).status_code, 409)
        self.assertEqual(self.get('phone').json['data']['slots'], [change])
        self.assertEqual(self.put('phone', 2, [], first='2026-03-02').status_code, 409)
        self.assertEqual(self.put('phone', 2, []).status_code, 200)
        self.assertEqual(self.get('laptop').json['data']['slots'], [])

    def test_timetable_home_and_export_use_same_rooms_and_times(self):
        self.put('phone', 0, [self.slot])
        endpoint = '/api/study-plan?week=1&first=' + self.first
        plan = self.get('laptop', endpoint).json['data']
        self.assertEqual([e['name'] for e in plan['entries']], ['东校区 A 201', '东校区 A 202'])
        self.assertEqual(plan['entries'][0]['end'], plan['entries'][1]['start'])
        with patch.object(urp_service, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026,9,7,10,0,tzinfo=CHINA)
            stamp = clock.now.return_value.timestamp()
            os.utime(self.exams, (stamp, stamp))
            reminder = self.get('phone','/api/urgent_event').json['event']
        self.assertEqual(reminder['current']['location'], plan['entries'][0]['name'])
        self.assertEqual(reminder['next']['location'], plan['entries'][1]['name'])
        self.exams.touch()
        export = self.get('laptop','/api/schedule', **{'X-Include-Study':'1'}).json['data']
        self.assertEqual(export['schedule']['1'][0]['课程名'], '英语')
        self.assertEqual(export['study_entries'][:2], plan['entries'])
        self.assertEqual(len(export['study_entries']), 4)
        self.assertNotIn('study_entries', self.get('phone','/api/schedule').json['data'])
        self.put('laptop', 1, [])
        self.assertEqual(self.get('phone', endpoint).json['data']['entries'], [])

    def test_home_looks_beyond_unavailable_week(self):
        self.put('phone', 0, [self.slot])
        # 本周周一已经过去，第二周相同时段有课，第三周才有可用教室。
        from services.study_service import study_context
        ctx = study_context(self.config, 'alice')
        ctx.available_weeks = [1, 2, 3]
        ctx._coverage['东校区'].add(3)
        ctx._agenda[2, 1] = [(500, 1065, None)]
        with patch('services.study_service.study_context', return_value=ctx), \
             patch.object(urp_service, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026,9,8,8,0,tzinfo=CHINA)
            stamp = clock.now.return_value.timestamp()
            os.utime(self.exams, (stamp, stamp))
            reminder = self.get('laptop', '/api/urgent_event').json['event']
        self.assertEqual(reminder['next']['week'], 3)
        self.assertFalse(reminder['study_unchecked'])

    def test_bad_week_and_overlap_rejected(self):
        self.assertEqual(self.put('phone', 0, [self.slot, self.slot]).status_code, 400)
        self.assertEqual(self.get('phone','/api/study-plan?week=26').status_code, 400)
        self.assertEqual(self.get('phone','/api/study-plan?week=1&first=old').status_code, 409)

    def test_export_cannot_mix_versions_when_a_class_changes(self):
        def during_read(*args):
            self.exams.with_name('schedule.json').write_text(json.dumps({
                '1': [dict(课程名='临时通知的课', 星期=1, 节次=1, 节数=2)]}))
            return [dict(day=1, week=1, start=500, end=600, name='东校区 A 201')]

        with patch('services.study_service.saved_study_entries', side_effect=during_read):
            result = self.get('laptop', '/api/schedule', **{'X-Include-Study':'1'})
        self.assertEqual(result.status_code, 409)
        self.assertNotIn('study_entries', result.json)
        self.assertEqual(self.get('laptop','/api/schedule').json['data']['schedule']['1'][0]['课程名'], '临时通知的课')
