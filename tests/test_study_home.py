"""首页按北京时间合并只读课表、考试与自习。"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from services import urp_service as urp
from services.personal_schedule_service import CHINA


class StudyHomeTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(temp)
        self.config = {'semester_start': '2026-09-07'}
        self.enterContext(patch.object(urp, 'user_data_file', side_effect=lambda _, name: str(self.folder / name)))
        self.enterContext(patch.object(urp, 'get_config', return_value=self.config))
        self.clock = self.enterContext(patch.object(urp, 'datetime', wraps=datetime))
        self.segments = [
            dict(week=1, day=1, start=500, end=950, name='东校区 A 201'),
            dict(week=1, day=1, start=950, end=1065, name='东校区 A 202'),
        ]
        self.study = self.enterContext(patch('services.study_service.saved_study_entries', return_value=self.segments))

    def agenda(self, hour, minute, second=0, day=7):
        self.clock.now.return_value = datetime(2026, 9, day, hour, minute, second, tzinfo=CHINA)
        return urp.get_urgent_event('student')

    def test_no_school_courses_and_transfer_boundary(self):
        agenda = self.agenda(8, 19, 59)
        self.study.assert_called_once_with('student', self.config, 1, 25, next_after=(1, 1, 499))
        self.assertEqual(agenda['next']['type'], 'study')
        self.assertEqual(agenda['next']['countdown'], 1)
        during = self.agenda(15, 49, 30)
        self.assertEqual(during['current']['remaining'], 1)
        self.assertEqual(during['current']['location'], '东校区 A 201')
        self.assertEqual(during['next']['time_range'], '15:50-17:45')
        self.assertEqual(during['next']['location'], '东校区 A 202')
        switched = self.agenda(15, 50)
        self.assertEqual(switched['current']['location'], '东校区 A 202')
        self.assertEqual(len(switched['upcoming']), 1)
        self.assertIsNone(self.agenda(17, 45)['current'])

    def test_next_exam_and_later_study_and_class_keep_chronological_order(self):
        (self.folder / 'exams.json').write_text(json.dumps({'1': [
            {'考试星期': '1', '课程': '英语', '考试时间': '07:00-08:00'}]}))
        (self.folder / 'schedule.json').write_text(json.dumps({'1': [
            {'星期': '1', '课程名': '数学', '节次': '9', '节数': '2'}]}))
        agenda = self.agenda(6, 45)
        self.assertEqual(agenda['next']['type'], 'exam')
        self.assertEqual([s['type'] for s in agenda['upcoming']], ['study', 'study', 'class'])
        self.assertEqual(self.agenda(17, 45)['next']['title'], '数学')
        self.study.side_effect = RuntimeError('offline')
        with self.assertLogs(urp.__name__, 'WARNING'):
            partial = self.agenda(8, 10)
        self.assertTrue(partial['study_unavailable'])
        self.assertEqual(partial['next']['title'], '数学')

    def test_next_week_and_invalid_term(self):
        self.study.return_value = [dict(self.segments[0], week=2)]
        tomorrow = self.agenda(20, 15, day=13)
        self.assertEqual(tomorrow['upcoming_label'], '明日安排')
        self.assertEqual(tomorrow['next']['time'], '2026-09-14 08:20')
        self.config['semester_start'] = 'invalid'
        self.assertIsNone(self.agenda(20, 15, day=13)['next'])
        self.study.assert_called_once()
