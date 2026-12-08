import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g

from routes.data_routes import data_bp
from services.personal_schedule_service import CHINA, identify_schedule, parse_time
from services.urp_service import _build_upcoming_classes, get_schedule, get_schedule_period_times
from urp.query import URP_query


HEADERS = ('课程号', '课程名', '学分', '教师', '周次', '星期', '节次', '节数', '校区', '教学楼', '教室')
DETAIL_HEADER = '<thead><tr>' + ''.join(f'<th class="sortable">{name}</th>' for name in HEADERS) + '</tr></thead>'
EMPTY_TABLE = f'<table>{DETAIL_HEADER}<tbody><tr><td colspan="11">暂无数据</td></tr></tbody></table>'
DETAIL_ROW = ('M1', '机械制造基础C', '3', '张老师', '第2,14-15周', '1', '第一节', '2', '仙林校区', '实C', '501')
DETAIL_TABLE = f'<table>{DETAIL_HEADER}<tbody><tr>' + ''.join(f'<td>{value}</td>' for value in DETAIL_ROW) + '</tr></tbody></table>'
LATEST = '2026-2027-1-1'
FUTURE = '2026-2027-2-1'
OLDER = '2025-2026-2-1'
OPTIONS = f'<select name="zxjxjhh"><option value="{LATEST}">2026-2027学年秋</option><option value="2025-2026-2-1" selected>2025-2026学年春</option></select>'
UNSORTED_OPTIONS = OPTIONS.replace('</select>', f'<option value="{FUTURE}">2026-2027学年春</option></select>')
GRID_HEADER = '<thead><tr>' + '<td class="sortable"></td>' * 9 + '</tr></thead>'
GRID = f'<span id="dayin"><table class="displayTag">{GRID_HEADER}<tbody><tr><td>第一节</td><td>机械制造基础C_01(仙林校区实C501)</td>' + '<td></td>' * 6 + '</tr></tbody></table></span>'


class ScheduleUpdateFallbackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.cache = self.directory / 'schedule.json'
        self.query = object.__new__(URP_query)
        self.query.account = 'student'
        self.query.url = 'https://urp.example/'
        config = patch('services.urp_service.get_config', return_value={'semester_start': '2026-09-07'})
        config.start()
        self.addCleanup(config.stop)
        for module in ('urp.query', 'services.urp_service'):
            patcher = patch(f'{module}.user_data_file', side_effect=lambda _, name: str(self.directory / name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def mock_school(self, *pages):
        responses = iter(pages)
        calls = []

        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return SimpleNamespace(text=next(responses))

        self.query._request = request
        return calls

    def update(self, primary, latest):
        calls = self.mock_school(primary, OPTIONS, latest, OPTIONS)
        return self.query.schedule_cx(), calls

    def test_update_skips_empty_future_semester_and_uses_current_weekly_details(self):
        placeholder = GRID.replace('机械制造基础C_01(仙林校区实C501)', '暂无课程')
        calls = self.mock_school(EMPTY_TABLE, UNSORTED_OPTIONS, UNSORTED_OPTIONS + placeholder,
                                 UNSORTED_OPTIONS + DETAIL_TABLE)
        data = self.query.schedule_cx()
        self.assertEqual([call[2]['data']['zxjxjhh'] for call in calls[1:]], ['', FUTURE, LATEST])
        self.assertEqual(list(data), ['2', '14', '15'])

    def test_default_history_walks_past_multiple_empty_semesters_to_first_with_courses(self):
        calls = self.mock_school(UNSORTED_OPTIONS + GRID, UNSORTED_OPTIONS, UNSORTED_OPTIONS)
        data = self.query.historical_schedule_cx()
        self.assertEqual([call[2]['data']['zxjxjhh'] for call in calls], ['', FUTURE, LATEST])
        self.assertEqual(data['semester'], OLDER)
        self.assertEqual(data['courses'][0]['课程名'], '机械制造基础C')

    def test_explicit_empty_semester_stays_selected(self):
        blank_grid = GRID.replace('机械制造基础C_01(仙林校区实C501)', '')
        calls = self.mock_school(UNSORTED_OPTIONS + blank_grid)
        data = self.query.historical_schedule_cx(FUTURE)
        self.assertEqual([call[2]['data']['zxjxjhh'] for call in calls], [FUTURE])
        self.assertEqual(data['semester'], FUTURE)
        self.assertEqual(data['courses'], [])

    def test_all_empty_semesters_are_checked_once_and_current_cache_survives(self):
        original, _ = self.update(DETAIL_TABLE, '')
        calls = self.mock_school(EMPTY_TABLE, UNSORTED_OPTIONS, UNSORTED_OPTIONS,
                                 UNSORTED_OPTIONS, UNSORTED_OPTIONS)
        with self.assertRaisesRegex(ValueError, '未查到可用的课程表'):
            self.query.schedule_cx()
        self.assertEqual([call[2]['data']['zxjxjhh'] for call in calls[1:]], ['', FUTURE, LATEST, OLDER])
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), original)

    def view(self, adjustments=()):
        with patch('services.personal_schedule_service.read_personal_schedule', return_value=(adjustments, 1)):
            return get_schedule('student', config={'semester_start': '2026-09-07'})

    def test_nonempty_primary_uses_only_the_original_endpoint(self):
        data, calls = self.update(DETAIL_TABLE, '')
        self.assertEqual(list(data), ['2', '14', '15'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), data)

    def test_unchanged_school_schedule_is_prepared_once_without_sharing_mutable_results(self):
        self.update(DETAIL_TABLE.replace('501', '缓存测试教室'), '')
        with patch('services.personal_schedule_service.identify_schedule', wraps=identify_schedule) as prepare:
            first = self.view()
            first['schedule']['2'][0]['extra_fields'].append({'name': 'local', 'value': 'only'})
            second = self.view()

        self.assertEqual(second['schedule']['2'][0]['extra_fields'], [])
        self.assertEqual(prepare.call_count, 1)

    def test_replaced_schedule_is_visible_even_when_its_size_and_mtime_stay_the_same(self):
        self.update(DETAIL_TABLE, '')
        self.assertEqual(self.view()['schedule']['2'][0]['教室'], '501')
        stat = self.cache.stat()
        self.cache.write_text(self.cache.read_text(encoding='utf-8').replace('501', '502'), encoding='utf-8')
        os.utime(self.cache, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        self.assertEqual(self.view()['schedule']['2'][0]['教室'], '502')

    def test_school_schedule_uses_current_semester_dates_even_with_unchanged_file(self):
        self.update(DETAIL_TABLE, '')
        self.assertEqual(self.view()['schedule']['2'][0]['start_at'], '2026-09-14T08:20:00+08:00')
        with patch('services.personal_schedule_service.read_personal_schedule', return_value=([], 1)):
            new_term = get_schedule('student', config={'semester_start': '2027-03-01'})

        self.assertEqual(new_term['schedule']['2'][0]['start_at'], '2027-03-08T08:20:00+08:00')

    def test_temporary_sessions_do_not_retain_prepared_schedules(self):
        self.update(DETAIL_TABLE, '')
        with Flask(__name__).test_request_context():
            g.temporary_session = {'username': 'student', 'session_id': 'test-session'}
            with patch('services.personal_schedule_service.identify_schedule', wraps=identify_schedule) as prepare:
                self.view()
                self.view()
        self.assertEqual(prepare.call_count, 2)

    def test_upcoming_only_reads_through_the_first_future_class_and_keeps_ongoing_classes(self):
        schedule = {
            '1': [{'课程名': '跨周讲座', '星期': 7, '节次': 9, 'start_at': '2026-09-13T19:00+08:00',
                   'end_at': '2026-09-14T08:00+08:00'}],
            '2': [{'课程名': '周一第一节', '星期': 1, '节次': 1, 'start_at': '2026-09-14T08:20+08:00',
                   'end_at': '2026-09-14T09:05+08:00'}],
            '3': [{'课程名': '下周课程', '星期': 1, '节次': 1, 'start_at': '2026-09-21T08:20+08:00',
                   'end_at': '2026-09-21T09:05+08:00'}],
        }
        with patch('services.urp_service.parse_time', wraps=parse_time) as parse:
            result = _build_upcoming_classes(schedule, datetime(2026, 9, 7, tzinfo=CHINA),
                                             datetime(2026, 9, 14, 7, 59, tzinfo=CHINA),
                                             get_schedule_period_times('student'), current_week=2)

        self.assertEqual(result['current']['title'], '跨周讲座')
        self.assertEqual(result['next']['title'], '周一第一节')
        self.assertEqual([course['title'] for course in result['courses']], ['跨周讲座', '周一第一节'])
        self.assertEqual(parse.call_count, 4)

    def test_empty_primary_restores_latest_details_by_actual_week(self):
        self.cache.write_text('{}')
        data, calls = self.update(EMPTY_TABLE, OPTIONS + GRID + DETAIL_TABLE)
        self.assertEqual([call[0] for call in calls], ['GET', 'POST', 'POST'])
        self.assertEqual(calls[-1][2]['data'], {'zxjxjhh': LATEST})
        self.assertEqual(list(data), ['2', '14', '15'])
        self.assertEqual(data['14'][0]['课程号'], 'M1')
        self.assertEqual(data['14'][0]['教师'], '张老师')
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), data)

    def test_grid_only_retains_existing_weekly_cache(self):
        original, _ = self.update(DETAIL_TABLE, '')
        old_mtime = self.cache.stat().st_mtime_ns
        data, _ = self.update(EMPTY_TABLE, OPTIONS + GRID)
        self.assertEqual(data, original)
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), original)
        self.assertEqual(self.cache.stat().st_mtime_ns, old_mtime)

    def test_incomplete_history_metadata_cannot_replace_a_valid_cache(self):
        original, _ = self.update(DETAIL_TABLE, '')
        data, _ = self.update(EMPTY_TABLE, OPTIONS + GRID + DETAIL_TABLE.replace('张老师', ''))
        self.assertEqual(data, original)
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), original)

    def test_different_semester_is_displayed_as_reference(self):
        with patch('services.urp_service.get_config', return_value={'semester_start': '2027-03-01'}):
            self.update(EMPTY_TABLE, OPTIONS + GRID + DETAIL_TABLE)
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.view()['schedule_reference']['reason'], 'different_semester')

    def test_grid_only_recovers_a_visible_reference_after_cache_was_erased(self):
        self.cache.write_text('{}')
        self.update('<html>课表暂未开放</html>', OPTIONS + GRID)
        result = self.view()
        self.assertEqual(result['schedule'], {})
        self.assertEqual(result['schedule_reference']['semester'], LATEST)
        self.assertEqual(result['schedule_reference']['courses'][0]['课程名'], '机械制造基础C')

    def test_adjustment_survives_the_outage_and_reattaches_when_detailed_data_returns(self):
        original, _ = self.update(DETAIL_TABLE, '')
        periods = get_schedule_period_times('student')
        event = identify_schedule(original, '2026-09-07', periods)['14'][0]
        source_id = event['event_id']
        event.update(start_at='2026-12-08T08:20:00+08:00', end_at='2026-12-08T10:00:00+08:00')
        row = {'id': source_id, 'source_id': source_id, 'kind': 'override',
               'series_id': event['series_id'], 'original_week': 14,
               'version': 1, 'event_json': json.dumps(event)}

        self.assertEqual(self.view()['schedule']['14'][0]['星期'], 1)
        self.assertEqual(self.view([row])['schedule']['14'][0]['星期'], 2)

        self.cache.write_text('{}')
        self.update(EMPTY_TABLE, OPTIONS + GRID)
        self.assertEqual(self.view([row])['personal_schedule_notices'], [])

        self.update(EMPTY_TABLE, OPTIONS + GRID + DETAIL_TABLE)
        restored = self.view([row])
        self.assertIsNone(restored['schedule_reference'])
        self.assertEqual(restored['personal_schedule_notices'], [])
        self.assertEqual(restored['schedule']['14'][0]['event_id'], source_id)
        self.assertEqual(restored['schedule']['14'][0]['星期'], 2)

    def test_both_sources_empty_preserves_cache_and_reports_failure(self):
        original, _ = self.update(DETAIL_TABLE, '')
        with self.assertRaisesRegex(ValueError, '未查到可用的课程表'):
            self.update(EMPTY_TABLE, OPTIONS)
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), original)

    def test_web_update_reports_failure_and_keeps_the_last_schedule(self):
        original, _ = self.update(DETAIL_TABLE, '')
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        self.query._request = lambda *args, **kwargs: SimpleNamespace(text=EMPTY_TABLE)
        with (patch('auth.get_user_by_device', return_value={'username': 'student'}),
              patch('auth._run_with_urp_session', side_effect=lambda user, url, action: action()),
              patch('urp.URP_query', return_value=self.query)):
            response = app.test_client().post('/api/update_schedule', headers={'X-Device-ID': 'test'})
        self.assertFalse(response.json['success'])
        self.assertIn('未查到可用的课程表', response.json['message'])
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), original)
