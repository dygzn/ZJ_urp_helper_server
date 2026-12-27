import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import classroom_service as rooms
from services import study_service as study


def course(room, first=1, length=2, day=1, building='A', campus='东校区'):
    return {'校区': campus, '教学楼': building, '教室': room,
            '星期': day, '节次': first, '节数': length}


class StudyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cache = root / 'data' / 'cache.json'
        self.folder = root / 'user_data'
        self.config = {'semester_start': '2026-09-07'}
        self.personal = {}
        self.exams = []
        for mock in [patch.multiple(rooms, _ROOT=self.folder, _CACHE=self.cache),
                     patch('services.urp_service._get_freshman_year', return_value=2026),
                     patch.object(study, 'read_raw_schedule', return_value=self.personal),
                     patch.object(study, 'get_exams', return_value=self.exams),
                     patch.object(study, 'is_calendar_cache_stale', return_value=False)]:
            mock.start()
            self.addCleanup(mock.stop)

    def write(self, courses, student='2500', week=1):
        path = self.folder / student / 'schedule.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({str(week): courses}), encoding='utf-8')

    def context(self):
        return study.study_context(self.config, '2501')

    def test_entire_period_before_switching_and_no_invented_locations(self):
        self.write([course('201', 7), course('202'), course('301', day=3)])
        ctx = self.context()
        self.assertEqual(ctx.campuses, ['东校区'])
        self.assertEqual(ctx.buildings, {'东校区': ['A']})
        self.assertEqual(ctx.plan(1, 1, 500, 1065)['segments'],
                         [{'name': '东校区 A 301', 'start': 500, 'end': 1065}])
        self.assertFalse(ctx.plan(1, 1, 500, 1065, building='不存在')['segments'])
        self.assertFalse(ctx.plan(2, 1, 500, 1065)['segments'])

    def test_short_break_between_distinct_classes_is_not_free(self):
        self.write([course('201'), course('201', 3), course('201', 5)])
        ctx = self.context()
        self.assertFalse(ctx.plan(1, 1, 600, 615)['segments'])
        self.assertEqual(ctx.plan(1, 1, 715, 850)['rooms'][0]['next'], 850)
        self.assertFalse(ctx.plan(1, 1, 714, 850)['rooms'])
        self.assertFalse(ctx.plan(1, 1, 715, 851)['rooms'])

    def test_blank_duration_and_break_only_request(self):
        self.write([course('201', length=''), course('202', day=3)])
        self.personal['1'] = [course('201', length='')]
        ctx = self.context()
        result = ctx.plan(1, 1, 500, 540)
        self.assertTrue(result['conflict'])
        self.assertEqual([room['name'] for room in result['rooms']], ['东校区 A 202'])
        self.assertFalse(ctx.plan(1, 1, 600, 615)['segments'])
        self.assertFalse(ctx.plan(1, 1, 546, 554)['segments'])

    def test_transfer_avoids_longer_walk_and_has_no_gaps(self):
        self.write([course('201', 7), course('202'), course('301'), course('203', building='B')])
        plan = self.context().plan(1, 1, 500, 1065)
        self.assertFalse(plan['rooms'])
        self.assertEqual(plan['segments'], [
            {'name': '东校区 A 201', 'start': 500, 'end': 965},
            {'name': '东校区 A 202', 'start': 965, 'end': 1065},
        ])

    def test_three_rooms_and_unbridgeable_gap(self):
        self.write([course('201', 3, 8), course('202', 1), course('202', 5, 6),
                    course('203', 1, 4), course('401', 3, 2, building='B')])
        ctx = self.context()
        path = ctx.plan(1, 1, 500, 1065, building='A')['segments']
        self.assertEqual([step['name'] for step in path], ['东校区 A 201', '东校区 A 202', '东校区 A 203'])
        self.assertEqual([step['end'] for step in path], [615, 850, 1065])
        self.assertFalse(ctx.plan(1, 1, 500, 1065, building='B')['segments'])

    def test_no_transfers_across_campuses_or_unknown_buildings(self):
        self.write([course('201', 7), course('202', campus='西校区'),
                    course('203', 7, campus=''), course('204', campus='', building='B')])
        self.write([course('301', campus='北校区')], student='2502', week=2)
        ctx = self.context()
        self.assertFalse(ctx.plan(1, 1, 500, 1065)['segments'])
        self.assertFalse(ctx.plan(1, 1, 500, 1065, campus='北校区')['segments'])

    def test_mixed_clocks_and_legacy_query(self):
        self.write([course('101')], student='2600')
        self.write([course('101', 3)])
        ctx = self.context()
        self.assertFalse(ctx.plan(1, 1, 480, 500)['rooms'])
        self.assertTrue(ctx.plan(1, 1, 580, 615)['rooms'])
        self.assertFalse(ctx.plan(1, 1, 710, 715)['rooms'])
        self.assertFalse(rooms.query_classrooms(self.config, 1, 1, 1, 1)['rooms'])
        self.assertFalse(rooms.query_classrooms(self.config, 1, 1, 4, 4)['rooms'])
        self.assertNotIn('2600', self.cache.read_text())

    def test_personal_anchors_and_overlapping_exam(self):
        self.write([course('401', day=2), course('403', day=2), course('101', day=2)])
        self.personal['1'] = [course('403'), course('402', first=7)]
        self.exams.append({'week': '1', 'day': 1, 'time': '12:30-13:10'})
        ctx = self.context()
        after_class = ctx.plan(1, 1, 600, 715)
        self.assertEqual(after_class['rooms'][0]['name'], '东校区 A 403')
        self.assertFalse(after_class['conflict'])
        self.assertTrue(ctx.plan(1, 1, 599, 715)['conflict'])
        self.assertTrue(ctx.plan(1, 1, 749, 751)['conflict'])
        before_class = ctx.plan(1, 1, 860, 955)
        self.assertIn(before_class['rooms'][0]['name'], ['东校区 A 401', '东校区 A 403'])
        self.assertNotIn('东校区 A 402', [choice['name'] for choice in before_class['rooms']])

    def test_previous_index_without_clock_metadata_is_rebuilt(self):
        self.write([course('301')])
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({'key': ['old', '2026-09-07'], 'occupancy': {'假教室': {}}}))
        self.assertEqual(self.context().plan(1, 2, 500, 960)['rooms'][0]['name'], '东校区 A 301')
