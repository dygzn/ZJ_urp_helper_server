import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from services import classroom_service as service


def course(room='201', **fields):
    return {'校区': '仙林校区', '教学楼': '教2', '教室': room, '课程名': '测试课程',
            '教师': '测试老师', '星期': '1', '节次': '1', '节数': '2', **fields}


class ClassroomTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / 'data' / 'classrooms.json'
        paths = patch.multiple(service, _ROOT=self.root / 'user_data', _CACHE=self.cache)
        paths.start()
        self.addCleanup(paths.stop)
        self.config = {'semester_start': '2026-03-02'}

    def write(self, account, schedule, filename='schedule.json'):
        path = service._ROOT / account / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(schedule), encoding='utf-8')
        return path

    def query(self, week=1, day=1, start=1, end=2):
        return service.query_classrooms(self.config, week, day, start, end)

    def test_merged_masks_and_expanded_weeks(self):
        self.write('student-one', {'1': [course(), course('202', 节次=10, 节数=1)]})
        self.write('student-two', {'1': [course(' ２０１ '), course(节次=2)],
                                   '3': [course('201', 校区='另一校区')]})
        result = self.query(start=3, end=9)
        self.assertEqual(result['available_weeks'], [1, 3])
        self.assertEqual(result['total'], 3)
        self.assertEqual(result['rooms'], [
            {'name': '仙林校区 教2 202', 'occupied': [10]},
            {'name': '另一校区 教2 201', 'occupied': []},
        ])
        self.assertEqual(self.query(start=4, end=10)['rooms'][0]['occupied'], [1, 2, 3])
        self.assertEqual(len(self.query(day=2)['rooms']), 3)
        self.assertEqual(self.query(week=2)['rooms'], [])
        for private in ('student-one', 'student-two', '课程名', '测试老师', '教师'):
            self.assertNotIn(private, self.cache.read_text(encoding='utf-8'))

    def test_excludes_invalid_locations_references_temporary_and_stale(self):
        old = self.write('old', {'1': [course('111')]})
        self.config['semester_cache_reset_at_ns'] = old.stat().st_mtime_ns + 1
        self.write('bad', {'1': [course(''), course('待定'), course('A1', 教学楼='体育馆'),
                                 course('线上101'), course('102', 星期=9), None], '26': [course()]})
        self.write('.temporary/session', {'1': [course('123')]})
        self.write('backup', {'1': [course('456')]}, 'schedule_reference.json')
        self.write('broken', {}).write_text('{', encoding='utf-8')
        (service._ROOT / 'linked').symlink_to(service._ROOT / '.temporary/session')
        self.assertEqual(self.query()['total'], 0)
        self.config['semester_cache_reset_at_ns'] -= 1
        self.assertEqual(self.query()['total'], 1)

    def test_daily_cutover_and_rebuild_once(self):
        self.write('student', {'1': [course()]})
        with patch.object(service, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 3, 5, 23, tzinfo=service.CHINA)
            first = self.query()
            self.write('another', {'1': [course('202')]})
            clock.now.return_value = datetime(2026, 3, 6, 3, 59, tzinfo=service.CHINA)
            self.assertEqual(self.query(), first)
            clock.now.return_value = datetime(2026, 3, 6, 4, tzinfo=service.CHINA)
            with patch.object(service, '_build_index', wraps=service._build_index) as build:
                with ThreadPoolExecutor(4) as pool:
                    results = list(pool.map(lambda _: self.query(), range(4)))
                self.assertTrue(all(result['total'] == 2 for result in results))
                build.assert_called_once()
            self.assertEqual(results[0]['updated_at'], '2026-03-06 04:00:00')

    def test_exam_index_filters_private_stale_and_excluded_rooms(self):
        exam = dict(campus='仙林校区', building='教2', room='201', week=1, day=1,
                    time='08:45-09:15', course='不公开的课程', seat='特殊座位')
        old = self.write('old', [dict(exam, room='111')], 'exams.json')
        self.config['semester_cache_reset_at_ns'] = old.stat().st_mtime_ns + 1
        self.write('student', {'1': [course(星期=2), course('301', 教学楼='国 交 楼'),
                                      course('国交楼401', 教学楼='')]})
        self.write('.temporary/temp', [dict(exam, room='222')], 'exams.json')
        self.write('another', [exam, exam, dict(exam, room='333', time='25:00-26:00'),
                               dict(exam, building='国交楼'), None], 'exams.json')
        self.assertEqual(self.query()['rooms'], [])
        snapshot = json.loads(self.cache.read_text())
        self.assertEqual(list(snapshot['locations']), ['仙林校区 教2 201'])
        self.assertEqual(snapshot['exams'], {'仙林校区 教2 201': {'1-1': [[525, 555]]}})
        for private in ('another', '不公开的课程', '特殊座位', '国交楼'):
            self.assertNotIn(private, str(snapshot))

    def test_empty_cache_retries_after_five_minutes(self):
        with patch.object(service, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 3, 6, 8, tzinfo=service.CHINA)
            self.assertEqual(self.query()['total'], 0)
            self.write('student', {'1': [course()]})
            self.assertEqual(self.query()['total'], 0)
            clock.now.return_value = datetime(2026, 3, 6, 8, 5, tzinfo=service.CHINA)
            self.assertEqual(self.query()['total'], 1)

    def test_invalid_query(self):
        for args in [(0, 1, 1, 2), (1, 8, 1, 2), (1, 1, 2, 1), (1, 1, 1, 11)]:
            with self.assertRaises(ValueError):
                self.query(*args)
