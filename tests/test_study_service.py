import json
import random
import tempfile
import unittest
from collections import defaultdict
from itertools import product
from pathlib import Path
from unittest.mock import patch

from services import classroom_service as rooms
from services import study_service as study


def course(room, first=1, length=2, day=1, building='A', campus='东校区'):
    return {'校区': campus, '教学楼': building, '教室': room,
            '星期': day, '节次': first, '节数': length}


def exhaustive_transfer(windows, locations, start, end, before, after):
    """旧版逐对枚举，保留中途按插入顺序、终点按路径排序的两种同分规则。"""
    paths = defaultdict(dict)
    paths[start][None] = (0, 0, 0, ())
    for at in sorted({start, *(b for _, b, _ in windows if b < end)}):
        for a, b, name in windows:
            if not a <= at < b:
                continue
            target = locations[name]
            for prev, (cost, count, first, path) in paths[at].items():
                origin = locations[prev] if prev else before
                if prev and (origin[0] != target[0] or
                             (not target[0] and (not target[1] or target[1] != origin[1]))):
                    continue
                score = cost + study._distance(origin, target)
                if b == end:
                    score += study._distance(target, after)
                rank = (score, count + 1, first if count else -b)
                if name not in paths[b] or rank < paths[b][name][:3]:
                    paths[b][name] = (*rank, path + ((at, b, name),))
    if not paths[end]:
        return []
    return [dict(name=n, start=a, end=b) for a, b, n in min(paths[end].values())[-1]]


class TransferTests(unittest.TestCase):
    def test_ties_keep_first_origin_but_sort_final_paths(self):
        # 保证索引生效，且按房号、按名称排序都与前驱原顺序相反。
        locations = {'z': ('东', 'A', '203'), 'a': ('东', 'A', '201')}
        locations.update({str(i): ('东', 'A', str(i)) for i in range(301, 325)})
        windows = [(0, 2, name) for name in locations]
        for i in reversed(range(12)):
            name = f't{i}'
            locations[name] = ('东', 'A', f'202-{i}')
            windows.append((1, 3, name))
        self.assertEqual(study._transfer(windows, locations, 0, 3, None, None),
                         [dict(name='z', start=0, end=2), dict(name='t0', start=2, end=3)])

    def test_all_small_window_combinations(self):
        locations = {'乙': ('东', 'A', '203'), '甲': ('东', 'A', '201'), '丙': ('东', 'A', '202')}
        for spans in product([(a, b) for b in range(1, 5) for a in range(b)], repeat=3):
            windows = [(a, b, name) for name, (a, b) in zip(locations, spans)]
            args = windows, locations, 0, 4, None, locations['丙']
            self.assertEqual(study._transfer(*args), exhaustive_transfer(*args), windows)

    def test_dense_transfers_match_exhaustive(self):
        rng = random.Random(8751)
        # 房号末两位相同、相差八层以上、缺少楼栋/校区、无可解析房号、同址不同名字。
        numbers = ('001', '101', 'A101', '102', '199', '801', '901', '9999', '教室2', '报告厅')
        zones = [('东', 'A'), ('东', 'B'), ('东', ''), ('西', 'A'), ('', 'A'), ('', 'B'), ('', '')]
        for case in range(160):
            locations = {}
            windows = []
            for i in range(64):
                zone = rng.choice(zones) if case % 2 else zones[(case // 2) % len(zones)]
                locations[str(i)] = (*zone, rng.choice(numbers))
                if i < 24:
                    windows.append((0, 2, str(i)))
                    if i % 4 == 0:
                        windows.append((5, 7, str(i)))
                else:
                    a = rng.randrange(6)
                    windows.append((a, rng.randint(a + 1, 7 if a else 4), str(i)))
            rng.shuffle(windows)
            anchors = [None, *locations.values()]
            before = None if case % 3 == 0 else rng.choice(anchors)
            after = None if case % 5 == 0 else rng.choice(anchors)
            args = windows, locations, 0, 7, before, after
            self.assertEqual(study._transfer(*args), exhaustive_transfer(*args), case)

    def test_same_building_does_not_score_every_pair(self):
        locations = {str(i): ('东', 'A', str(i)) for i in range(100, 900)}
        windows = [(0, 2, n) if int(n) < 500 else (1, 3, n) for n in locations]
        calls = 0
        distance = study._distance

        def counted(a, b):
            nonlocal calls
            calls += 1
            return distance(a, b)

        with patch.object(study, '_distance', counted):
            segments = study._transfer(windows, locations, 0, 3, None, None)
        self.assertEqual(segments, [dict(name='400', start=0, end=2), dict(name='500', start=2, end=3)])
        self.assertLess(calls, 20 * len(locations))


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
        self.assertEqual(result['rooms'], [])
        self.assertEqual(result['segments'], [])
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

    def test_once_and_weekly_share_exam_exclusions_and_respect_exact_boundaries(self):
        self.write([course('201', day=2), course('202', day=2), course('203', building='国交楼')])
        self.write([course('301', first=2, length=1)], student='2600')
        exam = dict(校区='东校区', 教学楼='A', 教室='201', 考试星期=1, 考试时间='09:05–10:00')
        (self.folder / '2500' / 'exams.json').write_text(json.dumps({'1': [exam]}))
        ctx = self.context()
        self.assertEqual(ctx.buildings, {'东校区': ['A']})
        def status(start, end):
            return {room['name']:room for room in ctx.room_statuses(1, 1, start, end)}
        self.assertFalse(status(500, 545)['东校区 A 201']['exam'])
        self.assertTrue(status(500, 545)['东校区 A 301']['course'])
        self.assertTrue(status(555, 600)['东校区 A 201']['exam'])
        self.assertFalse(status(600, 615)['东校区 A 201']['exam'])
        self.assertEqual([r['name'] for r in ctx.plan(1, 1, 555, 600)['rooms']], ['东校区 A 202'])
        self.exams.append(dict(week=1, day=1, campus='东校区', building='A', room='202', time='09:15-10:15'))
        updated = self.context()
        self.assertTrue(next(r for r in updated.room_statuses(1, 1, 555, 600) if r['name'].endswith('202'))['exam'])
        self.assertFalse(status(555, 600)['东校区 A 202']['exam'])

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

    def find(self, days=(1,), **changes):
        from services.study_finder import find_rooms
        options = dict(campus='仙林校区', buildings=[], start=500, end=715, floor=0, maxFloor=0,
                       origin='auto', dorm='', preferences=[])
        options.update(changes)
        return find_rooms(self.context(), 1, days, options)

    def test_finder_campus_specific_distances_and_floor_filters(self):
        self.write([course(room, building=b, campus=campus, day=3)
                    for room, b in [('201', '教学楼A'), ('201', '教B'), ('201', 'C楼'), ('401', 'C楼')]
                    for campus in ['仙林校区', '高淳校区']])
        xianlin = self.find(dorm='C3', origin='dorm', maxFloor=2)[0]['choices']
        self.assertEqual(len(xianlin), 3)
        self.assertEqual(xianlin[0]['segments'][0]['building'], 'C楼')
        self.assertTrue(all(c['floor'] == 2 and c['distance'] % 50 == 0 and c['walk'] > 0 for c in xianlin))
        self.assertGreater(self.find(dorm='D5')[0]['choices'][0]['distance'],
                           self.find(dorm='D1')[0]['choices'][0]['distance'])
        self.assertEqual(self.find(dorm='D')[0], self.find(dorm='D9')[0])
        self.assertEqual(len(self.find(buildings=['B', 'A'], floor=2)[0]['choices']), 2)
        self.assertFalse(self.find(floor=3)[0]['choices'])
        ga = self.find(campus='高淳校区', dorm='A1', origin='dorm')[0]
        self.assertEqual(ga, self.find(campus='高淳校区', dorm='D5', preferences=['return', 'dorm', 'walk'])[0])
        self.assertTrue(all(c['walk'] is None and c['distance'] is None for c in ga['choices']))

    def test_finder_requires_one_room_for_whole_period_even_with_legacy_preferences(self):
        self.write([course('201', first=3, building='B', campus='仙林校区'),
                    course('202', building='B', campus='仙林校区')])
        self.assertFalse(self.find()[0]['choices'])
        self.assertFalse(self.find(minimum=30, transfer=True, notBefore={1:610})[0]['choices'])

    def test_full_afternoon_excludes_partial_classes_and_exams_with_exact_boundaries(self):
        self.write([course('201', first=5, length=1, campus='仙林校区'),
                    course('202', first=8, length=1, campus='仙林校区')] +
                   [course(str(i), day=2, campus='仙林校区') for i in range(203,208)])
        exam = dict(校区='仙林校区', 教学楼='A', 考试星期=1)
        times = ['14:09-14:11','17:44-17:50','15:50-16:05','13:00-14:10','17:45-18:45']
        (self.folder/'2500'/'exams.json').write_text(json.dumps({'1':[
            dict(exam,教室=str(203+i),考试时间=t) for i,t in enumerate(times)]}))
        for options in [{}, dict(notBefore={1:970},minimum=1,transfer=True,preferences=['meals','long'])]:
            result = self.find(start=850,end=1065,origin='dorm',dorm='D1',**options)[0]
            self.assertEqual({c['segments'][0]['name'] for c in result['choices']},
                             {'仙林校区 A 206','仙林校区 A 207'})
            for choice in result['choices']:
                self.assertEqual(len(choice['segments']),1)
                self.assertEqual((choice['segments'][0]['start'],choice['segments'][0]['end']), (850,1065))
        self.assertFalse(self.find(start=500,end=1240)[0]['choices'])
        early = self.find(start=850,end=895)[0]['choices']
        self.assertIn('仙林校区 A 202', {c['segments'][0]['name'] for c in early})

    def test_finder_splits_at_personal_exams_and_courses_only(self):
        self.write([course('201', building=b, campus='仙林校区', day=3) for b in ['A', 'B', 'C', '国交楼']])
        self.personal['1'] = [course('201', campus='仙林校区'), course('201', first=5, campus='仙林校区', building='C')]
        other = dict(校区='仙林校区', 教学楼='B', 教室='201', 考试星期=1, 考试时间='10:00-14:10')
        (self.folder / '2500' / 'exams.json').write_text(json.dumps({'1': [other]}))
        self.exams.append(dict(week=1, day=1, time='12:00-13:00'))
        gaps = self.find(start=500, end=950, preferences=['previous'])
        self.assertEqual([(s['start'], s['end']) for s in gaps], [(600, 720), (780, 850)])
        for item in gaps:
            self.assertEqual({c['segments'][0]['building'] for c in item['choices']}, {'A', 'C'})
            for choice in item['choices']:
                segment, = choice['segments']
                self.assertEqual((segment['start'], segment['end']), (item['start'], item['end']))
        self.assertFalse(self.find(start=725, end=775)[0]['choices'])
        self.exams.clear()
        result = self.find(start=600, end=850, preferences=['previous'])[0]
        self.assertEqual(len(result['choices']), 2)
        self.assertEqual(result['choices'][0]['segments'][0]['building'], 'A')
        for choice in result['choices']:
            segment = choice['segments'][0]
            self.assertEqual((segment['start'],segment['end']), (600,850))
        self.assertEqual(self.find(start=500, end=950)[0], result)

    def test_finder_keeps_each_free_gap_even_if_another_lacks_a_room(self):
        self.write([course('201', first=3, campus='仙林校区')])
        self.exams.append(dict(week=1, day=1, time='10:00-10:15'))
        first, second = self.find()
        self.assertEqual([(r['start'],r['end']) for r in (first,second)], [(500,600),(615,715)])
        self.assertEqual(len(first['choices']),1)
        self.assertFalse(second['choices'])
        self.assertTrue(second['reason'])

    def test_finder_respects_weekly_fixed_preference(self):
        self.write([course(str(100+i), day=2, campus='仙林校区', first=1, length=4) for i in range(20)] +
                   [course('501', day=3, campus='仙林校区')])
        results = self.find(days=[1, 2], preferences=['fixed'])
        self.assertEqual(len(results[0]['choices']), 21)
        self.assertTrue(all(r['choices'][0]['segments'][0]['name'].endswith('501') for r in results))

    def test_finder_merges_exam_aliases_without_guessing_numbered_buildings(self):
        self.write([course('A-201', building='教A', campus='仙林校区', day=3),
                    course('201', building='教1', campus='仙林校区', day=3)])
        exam = dict(校区='仙林校区', 教学楼='教学楼A', 教室='-201', 考试星期=1, 考试时间='08:30-11:40')
        (self.folder / '2500' / 'exams.json').write_text(json.dumps({'1': [exam]}))
        ctx = self.context()
        listed = list(ctx._rooms(1, 1, '仙林校区', '教A'))
        self.assertTrue(next(r for r in ctx.room_statuses(1, 1, 500, 545) if r['building'] == '教A')['exam'])
        self.assertEqual(listed[0][2], [(510, 700)])
        saved = dict(day=1, campus='仙林校区', building='教A', room=listed[0][0], start=500, end=600)
        remaining = study.resolve_study_week(ctx, 1, [saved])['entries']
        self.assertEqual([(s['start'],s['end']) for s in remaining], [(500,510)])
        choices = self.find(dorm='C2')[0]['choices']
        self.assertEqual([c['segments'][0]['building'] for c in choices], ['教1'])
        self.assertIsNone(choices[0]['walk'])
        self.assertIsNone(choices[0]['distance'])

    def test_finder_excludes_all_partially_available_rooms(self):
        self.write([course(str(100 + i), campus='仙林校区', building='教A') for i in range(20)] +
                   [course('602', campus='仙林校区', building='教C', day=2)])
        choices = self.find(origin='A', preferences=['walk', 'low'])[0]['choices']
        self.assertEqual([c['segments'][0]['name'] for c in choices], ['仙林校区 教C 602'])
