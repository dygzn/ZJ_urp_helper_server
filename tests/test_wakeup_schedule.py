"""仅用虚构的按周教务数据验证 WakeUp 网页及 CSV 共用的转换。"""
import csv
import io
import unittest
from copy import deepcopy

from services.urp_service import campus_period_times
from services.wakeup_schedule import build_wakeup_exam_rows, build_wakeup_rows, wakeup_csv


COURSE = {
    '课程名': '数据结构', '教师': '李老师', '星期': '2', '节次': '3', '节数': '2',
    '校区': '东校区', '教学楼': '实验楼', '教室': '301', '考试类型': '考试',
}


class WakeupScheduleTests(unittest.TestCase):
    def test_folds_weeks_without_mutating_schedule_or_exporting_metadata(self):
        schedule = {
            '5': [COURSE, COURSE],
            1: [{**COURSE, '星期': '星期二', '节次': '第三节', '节数': '二节'}],
            '3': [{**COURSE, '星期': 2, '节次': 3, '节数': 2, 'event_id': 'private',
                   'time_mode': 'period', 'source': 'urp', '课程号': '12345'}],
        }
        before = deepcopy(schedule)
        self.assertEqual(build_wakeup_rows(schedule), [{
            'name': '数据结构', 'day': 2, 'start': 3, 'end': 4, 'teacher': '李老师',
            'location': '东校区实验楼301', 'urp_weeks': '1,3,5周', 'week_text': '1-5单',
        }])
        self.assertEqual(schedule, before)

    def test_distinct_meetings_not_collapsed(self):
        schedule = {'25': [COURSE, {**COURSE, '星期': '周日', '节次': '第十节', '节数': 1},
                           {**COURSE, '位置': '西校区201'}, {**COURSE, '教师': '张老师'},
                           {**COURSE, '节次': 5}]}
        rows = build_wakeup_rows(schedule)
        self.assertEqual(len(rows), 5)
        self.assertEqual(len({r['location'] for r in rows}), 2)
        self.assertEqual(len({r['teacher'] for r in rows}), 2)
        self.assertEqual((rows[-1]['day'], rows[-1]['start'], rows[-1]['end']), (7, 10, 10))
        self.assertTrue(all(row['week_text'] == '25' for row in rows))
        self.assertEqual(rows, build_wakeup_rows({'25': list(reversed(schedule['25']))}))

    def test_weeks_preserve_gaps_and_parity(self):
        for weeks, text in [
            ([1, 2, 3, 7, 8, 12], '1-3、7-8、12'),
            ([2, 4, 6, 8], '2-8双'),
            ([1, 3, 5, 9, 10, 11], '1-5单、9-11'),
            (list(range(1, 17)) + [18], '1-16、18'),
        ]:
            with self.subTest(weeks=weeks):
                row, = build_wakeup_rows({str(w): [COURSE] for w in reversed(weeks)})
                expanded = []
                for part in row['urp_weeks'].removesuffix('周').split(','):
                    limits = [int(x) for x in part.split('-')]
                    expanded.extend(range(limits[0], limits[-1]+1))
                self.assertEqual(expanded, weeks)
                self.assertEqual(row['week_text'], text)

    def test_skips_unusable_slots_and_non_courses(self):
        bad = [
            {'课程名': ' '}, {'星期': 0}, {'星期': '星期八'}, {'节次': True},
            {'节数': -1}, {'节数': ''}, {'节次': 0}, {'节次': 9, '节数': 3},
            {'节次': 1.5}, {'节次': '1-2'}, {'source': 'study'}, {'kind': 'exam'},
        ]
        schedule = {'1': [{**COURSE, **item} for item in bad] + [None, 1, {'课程': '补考'}],
                    '0': [COURSE], '26': [COURSE], '2': None, 'exams': [COURSE]}
        self.assertEqual(build_wakeup_rows(schedule), [])
        self.assertEqual(build_wakeup_rows(None), [])

    def test_csv_is_seven_columns_utf8_without_bom_and_quotes_names(self):
        rows = build_wakeup_rows({'2': [{'课程名': '设计,"实践"', '星期': '周一', '节次': '第一节'}]})
        output = wakeup_csv(rows)
        self.assertTrue(output.startswith('课程名称,星期,开始节数,结束节数,老师,地点,周数\r\n'.encode()))
        self.assertEqual(list(csv.reader(io.StringIO(output.decode())))[1],
                         ['设计,"实践"', '1', '1', '1', '无', '无', '2'])

    def test_spreadsheet_formula_safety_only_affects_csv(self):
        rows = build_wakeup_rows({1: [{**COURSE, '课程名': ' =1+2', '教师': '\t+1', '位置': '@A\r\nB'}]})
        self.assertEqual(rows[0]['name'], '=1+2')
        self.assertEqual(list(csv.reader(io.StringIO(wakeup_csv(rows).decode())))[1],
                         ["'=1+2", '2', '3', '4', "'+1", "'@A B", '1'])


EXAM = {'course': '高等数学', 'exam_name': '期末考试', 'week': 17, 'day': 2,
        'time': '08:30-10:00', 'location': '东区101', 'seat': '12'}


class WakeupExamTests(unittest.TestCase):
    def test_single_week_keeps_actual_clock_location_and_seat(self):
        exams = [{**EXAM, 'username': 'private', 'remark': 'private'}]
        before = deepcopy(exams)
        rows, skipped = build_wakeup_exam_rows(exams, campus_period_times(False))
        self.assertEqual(exams, before)
        self.assertEqual(skipped, 0)
        self.assertEqual(rows, [{
            'name': '【考试】08:30-10:00 高等数学', 'day': 2, 'start': 1, 'end': 2,
            'teacher': '期末考试', 'location': '东区101 · 座位 12',
            'week_text': '17', 'urp_weeks': '17周', 'is_exam': True,
        }])
        self.assertEqual(list(csv.reader(io.StringIO(wakeup_csv(rows).decode())))[1], [
            '【考试】08:30-10:00 高等数学', '2', '1', '2', '期末考试', '东区101 · 座位 12', '17',
        ])

    def test_campus_schedule_and_strict_intersection(self):
        exams = [EXAM, {**EXAM, 'time': '10:00-10:15'}, {**EXAM, 'time': '09:05-09:15'}]
        regular, skipped = build_wakeup_exam_rows(exams, campus_period_times(False))
        self.assertEqual((len(regular), skipped, regular[0]['end']), (1, 2, 2))
        freshman, skipped = build_wakeup_exam_rows(exams, campus_period_times(True))
        self.assertEqual(skipped, 0)
        self.assertEqual([(r['start'], r['end']) for r in freshman], [(1, 3), (2, 2), (3, 3)])

    def test_chinese_fields_normalization_and_distinct_sessions(self):
        chinese = {'课程': '英语', '考试名': '英语', '考试周次': '第25周', '考试星期': '星期日',
                   '考试时间': '１９：５５ 至 ２０：４０', '校区': '东区', '教学楼': 'A楼', '教室': '301'}
        equivalent = {'course': '英语', 'week': '25', 'day': '7', 'time': '19:55～20:40',
                      'campus': '东区', 'building': 'A楼', 'room': '301'}
        exams = [chinese, equivalent, EXAM, {**EXAM, 'week': 19}, {**EXAM, 'time': '8：35—10：00'}]
        rows, skipped = build_wakeup_exam_rows(exams, campus_period_times(False))
        self.assertEqual((len(rows), skipped), (4, 0))
        self.assertEqual([r['week_text'] for r in rows], ['17', '17', '19', '25'])
        self.assertEqual(rows[1]['name'], '【考试】08:35-10:00 高等数学')
        self.assertEqual((rows[-1]['day'], rows[-1]['start'], rows[-1]['end']), (7, 10, 10))
        self.assertEqual((rows[-1]['teacher'], rows[-1]['location']), ('无', '东区A楼301'))
        self.assertEqual(build_wakeup_exam_rows(list(reversed(exams)), campus_period_times(False)), (rows, 0))

    def test_no_invented_time_or_day_and_no_unrelated_fields(self):
        invalid = [
            {'week': 26}, {'week': 0}, {'day': ''}, {'day': 8}, {'time': '待定'},
            {'time': '9:10'}, {'time': '10:00-09:00'}, {'time': '09:00-09:00'},
            {'time': '8:60-10:00'}, {'time': '09:00-24:20'}, {'time': '12:00-13:30'},
            {'time': '8:00-10:00 (待定)'}, {'time': '18:00-18:25'},
        ]
        exams = [{**EXAM, **item} for item in invalid] + [None, True, 'abc']
        self.assertEqual(build_wakeup_exam_rows(exams, campus_period_times(False)), ([], len(exams)))
        rows, skipped = build_wakeup_exam_rows([{'exam_name': '重修考试', 'day': 1, 'week': 3,
                                                  'time': '8:00-9:00'}], campus_period_times(False))
        self.assertEqual((rows[0]['location'], rows[0]['teacher'], skipped), ('无', '无', 0))
        self.assertEqual(rows[0]['name'], '【考试】08:00-09:00 重修考试')
