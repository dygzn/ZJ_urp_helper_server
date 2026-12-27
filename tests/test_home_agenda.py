"""首页的今日时间线只在本地教务缓存和已保存自习上计算。"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from services import urp_service as urp


class HomeAgendaTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {'semester_start': '2026-09-07'}
        self.enterContext(patch.object(urp, 'get_config', return_value=self.config))
        self.enterContext(patch.object(urp, 'user_data_file',
                                       side_effect=lambda _, name: str(self.folder / name)))
        self.clock = self.enterContext(patch.object(urp, 'datetime', wraps=datetime))
        self.study = self.enterContext(patch('services.study_service.saved_study_entries', return_value=[]))
        self.exam = {'考试星期': '1', '课程': '高等数学', '考试时间': '08:30-10:30',
                     '位置': '教A 201', '座位号': '12'}

    def cache(self, name, data):
        (self.folder / name).write_text(json.dumps(data), encoding='utf-8')

    def agenda(self, clock, day=7):
        self.clock.now.return_value = datetime.fromisoformat(f'2026-09-{day:02d}T{clock}+08:00')
        return urp.get_urgent_event('student')


    def test_home_drops_study_if_exam_published_during_read(self):
        self.cache('exams.json', {})
        def publish(*args, **kwargs):
            self.cache('exams.json', {'1': [self.exam]})
            return [dict(week=1, day=1, start=500, end=600, name='A201')]

        self.study.side_effect = publish
        live = self.agenda('09:00')
        self.assertEqual(live['current_exams'][0]['title'], '高等数学')
        self.assertIsNone(live['current'])
        self.assertTrue(live['study_unavailable'])

    def test_exam_moves_between_disjoint_lists_at_actual_start_and_end(self):
        self.cache('exams.json', {'1': [self.exam]})
        before = self.agenda('08:29:59')
        self.assertEqual(before['next']['countdown'], 1)
        self.assertEqual(before['upcoming_exams'], [before['next']])
        self.assertEqual(before['next']['start_at'], '2026-09-07T08:30:00+08:00')
        self.assertEqual(before['next']['end_at'], '2026-09-07T10:30:00+08:00')
        self.assertEqual(before['current_exams'], [])
        self.assertEqual(before['completed'], [])

        active = self.agenda('08:30')
        self.assertIsNone(active['next'])
        self.assertIsNone(active['current'])
        self.assertEqual(active['upcoming_exams'], [])
        self.assertEqual(active['completed'], [])
        exam, = active['current_exams']
        self.assertEqual((exam['type'], exam['status'], exam['remaining']), ('exam', 'current', 120))
        self.assertEqual((exam['time'], exam['seat']), ('2026-09-07 08:30-10:30', '12'))
        self.assertEqual(self.agenda('10:29:59')['current_exams'][0]['remaining'], 1)

        ended = self.agenda('10:30')
        self.assertEqual(ended['current_exams'], [])
        self.assertIsNone(ended['next'])
        self.assertEqual([(e['title'], e['status'], e['remaining']) for e in ended['completed']],
                         [('高等数学', 'completed', 0)])
        self.assertEqual(self.agenda('00:00', day=8)['completed'], [])

    def test_overlaps_keep_each_course_and_exam_and_retain_legacy_next(self):
        self.cache('schedule.json', {'1': [
            {'星期': 1, '节次': 1, '节数': 2, '课程名': '制图', '位置': 'A'},
            {'星期': 1, '节次': 1, '节数': 2, '课程名': '制图', '位置': 'B'},
            {'星期': 1, '节次': 3, '课程名': '实验'},
        ]})
        self.cache('exams.json', {'1': [
            {**self.exam, '考试时间': '10:15-11:45', '课程': '口试'},
            {**self.exam, '考试时间': '08:45-09:30', '课程': '物理'},
            self.exam,
        ]})
        live = self.agenda('09:00')
        self.assertEqual([e['title'] for e in live.get('current_exams', [])], ['高等数学', '物理'])
        self.assertEqual(live['current']['title'], '制图')
        self.assertEqual([e['location'] for e in live['upcoming'] if e['status'] == 'current'], ['A', 'B'])
        self.assertEqual(live['next']['title'], '口试')
        self.assertEqual(live['upcoming_exams'], [live['next']])

    def test_completed_orders_study_course_and_exam_without_hiding_future_day(self):
        self.study.return_value = [
            dict(week=1, day=1, start=420, end=480, name='图书馆'),
            dict(week=1, day=1, start=480, end=500, name='教B'),
        ]
        self.cache('schedule.json', {'1': [
            {'星期': 1, '节次': 1, '课程名': '英语'},
            {'星期': 2, '节次': 5, '课程名': '物理'},
        ]})
        self.cache('exams.json', {'1': [self.exam]})
        transfer = self.agenda('08:00')
        self.assertEqual([e['location'] for e in transfer.get('completed', [])], ['图书馆'])
        self.assertEqual(transfer['current']['location'], '教B')

        late = self.agenda('20:00')
        self.assertEqual([e['type'] for e in late['completed']], ['study', 'study', 'class', 'exam'])
        self.assertEqual({e['status'] for e in late['completed']}, {'completed'})
        self.assertEqual(late['upcoming_date'], '2026-09-08')
        self.assertEqual([e['title'] for e in late['upcoming']], ['物理'])
        self.assertEqual(late['next']['time'], '2026-09-08 14:10')

    def test_tomorrow_waits_for_the_last_class_to_end_even_across_weeks(self):
        self.cache('schedule.json', {
            '1': [{'星期': 7, '节次': 1, '课程名': '早课'},
                  {'星期': 7, '节次': 9, '节数': 2, '课程名': '晚课'}],
            '2': [{'星期': 1, '节次': 1, '课程名': '物理'},
                  {'星期': 1, '节次': 5, '课程名': '英语'},
                  {'星期': 2, '节次': 1, '课程名': '化学'}],
        })
        gap = self.agenda('12:00', day=13)
        self.assertEqual(gap['next']['title'], '晚课')
        self.assertEqual([row['title'] for row in gap['upcoming']], ['晚课'])

        live = self.agenda('20:39:59', day=13)
        self.assertEqual(live['current']['title'], '晚课')
        self.assertIsNone(live['next'])
        self.assertEqual([row['title'] for row in live['upcoming']], ['晚课'])

        ended = self.agenda('20:40', day=13)
        self.assertEqual(ended['upcoming_date'], '2026-09-14')
        self.assertEqual(ended['next']['title'], '物理')
        self.assertEqual([row['title'] for row in ended['upcoming']], ['物理', '英语'])

    def test_empty_days_skip_distant_classes_but_keep_exam_reminders(self):
        self.cache('schedule.json', {'1': [{'星期': 3, '节次': 1, '课程名': '物理'}]})
        empty = self.agenda('08:00')
        self.assertIsNone(empty['next'])
        self.assertEqual(empty['upcoming'], [])
        self.assertIsNone(empty['upcoming_date'])

        self.cache('exams.json', {'2': [self.exam]})
        with_exam = self.agenda('08:00')
        self.assertEqual(with_exam['next']['type'], 'exam')
        self.assertEqual(with_exam['upcoming_exams'], [with_exam['next']])
        self.assertEqual(with_exam['upcoming'], [])

        tomorrow = self.agenda('00:00', day=8)
        self.assertEqual(tomorrow['next']['title'], '物理')
        self.assertEqual([row['title'] for row in tomorrow['upcoming']], ['物理'])

    def test_evening_study_does_not_delay_tomorrows_courses(self):
        self.study.return_value = [dict(week=1, day=1, start=1140, end=1200, name='图书馆')]
        self.cache('schedule.json', {'1': [
            {'星期': 1, '节次': 1, '课程名': '高数'},
            {'星期': 2, '节次': 1, '课程名': '物理'},
            {'星期': 2, '节次': 3, '课程名': '英语'},
        ]})
        agenda = self.agenda('17:00')
        self.assertEqual(agenda['next']['type'], 'study')
        self.assertEqual([event['title'] for event in agenda['upcoming']], ['自习', '物理', '英语'])

    def test_cross_week_course_stays_live_until_its_beijing_end_date(self):
        self.cache('schedule.json', {'1': [
            {'课程名': '跨周实践', 'start_at': '2026-09-13T23:30:00+08:00',
             'end_at': '2026-09-14T00:30:00+08:00'},
        ]})
        active = self.agenda('00:29:59', day=14)
        self.assertEqual([e['title'] for e in active['upcoming']], ['跨周实践'])
        self.assertEqual(active['current']['remaining'], 1)
        self.assertEqual(active['current']['date'], '2026-09-13')
        self.assertEqual(active['upcoming_date'], '2026-09-14')
        self.assertEqual(self.agenda('00:30', day=14)['completed'][0]['title'], '跨周实践')
        self.assertEqual(self.agenda('00:01', day=15)['completed'], [])

    def test_flat_exam_cache_and_unknown_end_do_not_fabricate_live_exams(self):
        self.cache('exams.json', [
            {'week': '1', 'day': '1', 'course': '听力', 'time': '08:30 至 09:00',
             'building': '教B', 'room': '203', 'seat': 0},
            {'week': '1', 'day': '1', 'course': '口试', 'time': '09:30'},
            {'week': '1', 'day': '1', 'course': '无效', 'time': '08:45-08:00'},
        ])
        morning = self.agenda('08:40')
        self.assertEqual([e['title'] for e in morning.get('current_exams', [])], ['听力'])
        listening = morning['current_exams'][0]
        self.assertEqual((listening['seat'], listening['location'], listening['time_range']),
                         ('0', '教B203', '08:30-09:00'))
        self.assertEqual([e['title'] for e in morning['upcoming_exams']], ['口试'])
        self.assertIsNone(morning['next']['end_at'])
        self.assertEqual([e['title'] for e in self.agenda('10:00')['completed']], ['听力'])

    def test_old_term_caches_never_populate_live_or_completed_rows(self):
        self.cache('exams.json', {'1': [self.exam, {**self.exam, '考试时间': '07:00-08:00'}]})
        self.cache('schedule.json', {'1': [{'星期': 1, '节次': 1, '课程名': '上学期课'}]})
        self.config['semester_cache_reset_at_ns'] = max(p.stat().st_mtime_ns for p in self.folder.iterdir()) + 1
        event = self.agenda('09:30')
        self.assertTrue(event['exams_cache_stale'])
        self.assertTrue(event['schedule_cache_stale'])
        self.assertEqual(event.get('current_exams'), [])
        self.assertEqual(event.get('completed'), [])
