"""主页前后端数据可靠性、缓存语义、鉴权与并发同步回归测试。"""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

import auth
from routes.data_routes import data_bp
from services import urp_service as service
from services.personal_schedule_service import CHINA
from urp.query import URP_query


EXAM_HEADERS_9 = ('考试名', '校区', '教学楼', '教室', '课程', '考试周次', '考试星期', '考试时间', '座位号')
EXAM_HEADER_9_HTML = '<thead><tr>' + ''.join(f'<th>{h}</th>' for h in EXAM_HEADERS_9) + '</tr></thead>'
EXAM_ROW_9 = ('期末考试', '仙林校区', '教A', '101', '高等数学', '4', '3', '09:00-11:00', '18')
EXAM_TABLE_9_HTML = (
    f'<table>{EXAM_HEADER_9_HTML}<tbody><tr>'
    + ''.join(f'<td>{c}</td>' for c in EXAM_ROW_9)
    + '</tr></tbody></table>'
)
EXAM_TABLE_10_B202_HTML = (
    f'<table><thead><tr>' + ''.join(f'<th>{h}</th>' for h in EXAM_HEADERS_9 + ('准考证号',))
    + '</tr></thead><tbody><tr>'
    + ''.join(f'<td>{c}</td>' for c in ('期末考试', '仙林校区', '教B', '202', '高等数学', '4', '3', '09:00-11:00', '25', '2026001'))
    + '</tr></tbody></table>'
)
EXAM_EMPTY_HTML = f'<table>{EXAM_HEADER_9_HTML}<tbody><tr><td colspan="9">暂无数据</td></tr></tbody></table>'
EXAM_TRUNCATED_HTML = f'<table>{EXAM_HEADER_9_HTML}<tbody><tr><td>期末考试</td><td>仙林校区</td>'
EXAM_MALFORMED_ROW_HTML = (
    f'<table>{EXAM_HEADER_9_HTML}<tbody><tr>'
    '<td>期末考试</td><td>仙林校区</td><td>教A</td><td>101</td><td>高等数学</td>'
    '</tr></tbody></table>'
)


class ExamParsingAndCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.directory = Path(self.tmpdir.name)
        self.exams_path = self.directory / 'exams.json'
        self.query = object.__new__(URP_query)
        self.query.account = 'student'
        self.query.url = 'https://urp.example/'
        for module in ('urp.query', 'services.urp_service'):
            patcher = patch(f'{module}.user_data_file', side_effect=lambda _, name: str(self.directory / name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def _mock_exam_html(self, html):
        self.query._request = lambda *args, **kwargs: SimpleNamespace(
            text=html,
            content=html.encode('utf-8'),
            raise_for_status=lambda: None,
        )

    def test_nine_column_exam_rows_are_parsed_and_persisted(self):
        self._mock_exam_html(EXAM_TABLE_9_HTML)
        result = self.query.exam_cx()
        self.assertIn('4', result)
        self.assertEqual(len(result['4']), 1)
        self.assertEqual(result['4'][0]['课程'], '高等数学')
        self.assertEqual(result['4'][0]['位置'], '仙林校区教A101')
        self.assertEqual(result['4'][0]['座位号'], '18')
        saved = json.loads(self.exams_path.read_text(encoding='utf-8'))
        self.assertEqual(saved, result)

    def test_valid_empty_exam_table_clears_old_exam_rooms(self):
        self.exams_path.write_text(json.dumps({'4': [{'课程': '旧考试', '位置': 'A101'}]}, ensure_ascii=False), encoding='utf-8')
        self._mock_exam_html(EXAM_EMPTY_HTML)
        result = self.query.exam_cx()
        self.assertEqual(result, {})
        self.assertEqual(json.loads(self.exams_path.read_text(encoding='utf-8')), {})

    def test_permission_and_login_rows_do_not_confirm_empty_or_mark_success(self):
        original = {'4': [{'课程': '高等数学', '位置': 'B202'}]}
        self.exams_path.write_text(json.dumps(original))
        for message in ('没有权限查看考试安排', '暂无访问权限', '没有登录，请重新登录', '暂无数据，登录已失效'):
            with self.subTest(message=message):
                self._mock_exam_html(EXAM_EMPTY_HTML.replace('暂无数据', message))
                with self.assertRaises(ValueError):
                    self.query.exam_cx()
                self.assertEqual(json.loads(self.exams_path.read_text()), original)
                self.assertFalse((self.directory / 'exams_meta.json').exists())

    def test_confirmed_empty_variants_and_header_only_are_accepted(self):
        for message in ('暂无考试安排', '共 0 条记录', 'No items found.', '未安排', '暂无', '暂无相关考试安排信息', ''):
            with self.subTest(message=message):
                self._mock_exam_html(EXAM_EMPTY_HTML.replace('暂无数据', message))
                self.assertEqual(self.query.exam_cx(), {})
        self._mock_exam_html(f'<table>{EXAM_HEADER_9_HTML}<tbody></tbody></table>')
        self.assertEqual(self.query.exam_cx(), {})

    def test_th_or_external_permissions_preserve_cache_and_success_marker(self):
        old = {'4': [{'课程': '旧考', '位置': 'B202'}]}
        self.exams_path.write_text(json.dumps(old))
        marker = self.directory / 'exams_meta.json'
        marker.write_text('{"manual_updated_at_ns": 13}')
        empty = f'<table>{EXAM_HEADER_9_HTML}<tbody></tbody></table>'
        for html in (
            empty.replace('</tbody>', '<tr><th colspan="9">没有权限查看考试安排</th></tr></tbody>'),
            '<div>暂无<span>访问权限</span></div>' + empty,
            '<div>您没有此功能的使用权限</div>' + empty,
            '<div>当前账号无查询权限</div>' + empty,
            '<p>您没有<span>该功能的</span>使用权限。</p>' + empty,
            '<div hidden>如无查询权限，请联系教务处。</div><p>权限不足</p>' + empty,
            empty + '<p>登录已失效，请重新登录</p>',
            empty.replace('</tbody>', '<tr><th colspan="9">请求异常</th></tr></tbody>'),
        ):
            with self.subTest(html=html):
                self._mock_exam_html(html)
                with self.assertRaises(ValueError):
                    self.query.exam_cx()
                self.assertEqual(json.loads(self.exams_path.read_text()), old)
                self.assertEqual(json.loads(marker.read_text()), {'manual_updated_at_ns': 13})

    def test_hidden_or_conditional_notices_do_not_mask_valid_results(self):
        for notice in (
            '<div hidden>登录已失效</div>',
            '<div class="hidden">登录已失效</div>',
            '<div aria-hidden="true"><b>权限不足</b></div>',
            '<div style="color:red; DISPLAY: none !important"><span>登录已失效</span></div>',
            '<div style="visibility: hidden">无访问权限</div>',
            '<template>您没有此功能的使用权限</template>',
            '<p>如无查询权限，请联系教务处。</p>',
            '<p>提示：如果您没有此功能的使用权限，请联系管理员。</p>',
        ):
            for table in (EXAM_TABLE_9_HTML, EXAM_EMPTY_HTML):
                with self.subTest(notice=notice, empty=table == EXAM_EMPTY_HTML):
                    self.exams_path.write_text('{"4":[{"位置":"B202"}]}')
                    self._mock_exam_html(notice + table)
                    result = self.query.exam_cx()
                    self.assertEqual(json.loads(self.exams_path.read_text()), result)
                    if table == EXAM_TABLE_9_HTML:
                        self.assertEqual(result['4'][0]['位置'], '仙林校区教A101')
                    else:
                        self.assertEqual(result, {})

    def test_hidden_error_row_does_not_hide_visible_exam(self):
        hidden = '<tr hidden><td colspan="9">没有查询权限</td></tr>'
        html = EXAM_TABLE_9_HTML.replace('<tbody>', '<tbody>' + hidden)
        self._mock_exam_html(html.replace('<td>18</td>', '<td class="d-none">18</td>'))
        exam = self.query.exam_cx()['4'][0]
        self.assertEqual(exam['位置'], '仙林校区教A101')
        self.assertEqual(exam['座位号'], '18')

    def test_course_only_in_full_width_row_is_an_unplaced_exam(self):
        cells = ''.join(f'<td>{v}</td>' for v in ('', '', '', '', '高数', '', '', '', ''))
        self._mock_exam_html(f'<table>{EXAM_HEADER_9_HTML}<tbody><tr>{cells}</tr></tbody></table>')
        self.assertEqual(self.query.exam_cx()[''][0]['课程'], '高数')
        snapshot = service.get_exams_state('student', {})
        self.assertEqual(snapshot['status'], 'ready')
        self.assertEqual(snapshot['records'][0]['course'], '高数')

    def test_truncated_exam_html_raises_and_preserves_existing_cache(self):
        original = {'4': [{'课程': '高等数学', '位置': 'A101'}]}
        self.exams_path.write_text(json.dumps(original, ensure_ascii=False), encoding='utf-8')
        self._mock_exam_html(EXAM_TRUNCATED_HTML)
        with self.assertRaises(ValueError):
            self.query.exam_cx()
        self.assertEqual(json.loads(self.exams_path.read_text(encoding='utf-8')), original)

    def test_malformed_short_exam_row_raises_and_preserves_existing_cache(self):
        original = {'4': [{'课程': '高等数学', '位置': 'A101'}]}
        self.exams_path.write_text(json.dumps(original, ensure_ascii=False), encoding='utf-8')
        self._mock_exam_html(EXAM_MALFORMED_ROW_HTML)
        with self.assertRaises(ValueError):
            self.query.exam_cx()
        self.assertEqual(json.loads(self.exams_path.read_text(encoding='utf-8')), original)


class UrgentEventSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.directory = Path(self.tmpdir.name)
        self.config = {'semester_start': '2026-09-07'}
        self.enterContext(patch.object(service, 'get_config', return_value=self.config))
        self.enterContext(patch.object(service, 'user_data_file', side_effect=lambda _, name: str(self.directory / name)))
        self.enterContext(patch('services.personal_schedule_service.read_personal_schedule', return_value=([], 0)))
        self.clock = self.enterContext(patch.object(service, 'datetime', wraps=datetime))
        # Week 4 Wednesday = 2026-09-30
        self.clock.now.return_value = datetime(2026, 9, 30, 9, 0, 0, tzinfo=CHINA)

    def _write(self, name, payload):
        path = self.directory / name
        if isinstance(payload, str):
            path.write_text(payload, encoding='utf-8')
        else:
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_cache_shape_errors_are_distinct_from_valid_empty_weeks(self):
        for payload in ({'4': [None]}, {'4': 'not an array'}, {'4': [{}]}):
            with self.subTest(payload=payload):
                self._write('exams.json', payload)
                self._write('schedule.json', payload)
                event = service.get_urgent_event('student')
                self.assertEqual((event['schedule_status'], event['exams_status']), ('error', 'error'))
        for payload in ([], {}, {'4': []}):
            self._write('exams.json', payload)
            self.assertEqual(service.get_urgent_event('student')['exams_status'], 'empty')

    def test_daily_completion_during_snapshot_cannot_publish_old_room_as_ready(self):
        def put(room):
            self._write('exams.json', {'4': [{'课程': '高数', '位置': room, '考试星期': '3', '考试时间': '09:00-11:00'}]})
        put('A101')
        read = service._read_exams_state
        def finish_after_read(*args):
            snapshot = read(*args)
            if snapshot['records'][0]['location'] == 'A101':
                put('B202')
                os.utime(self.directory / 'exams.json', (1700000000, 1700000000))
            return snapshot
        with patch.object(service, '_read_exams_state', side_effect=finish_after_read), \
                patch.object(service, 'is_daily_exam_update_running', return_value=False):
            event = service.get_urgent_event('student')
        self.assertEqual(event['current']['location'], 'B202')
        self.assertFalse(event['exams_syncing'])

    def test_cross_week_exam_and_last_second_keep_exact_end_time(self):
        self._write('exams.json', {'4': [{'课程': '跨周考试', '考试星期': '7', '考试时间': '23:00-01:00'}]})
        for minute, second, remaining in ((15, 0, 45), (59, 59, 1)):
            self.clock.now.return_value = datetime(2026, 10, 5, 0, minute, second, tzinfo=CHINA)
            current = service.get_urgent_event('student')['current']
            self.assertEqual(current['remaining'], remaining)
            self.assertEqual(current['end_at'], '2026-10-05T01:00:00+08:00')
        self.clock.now.return_value = datetime(2026, 10, 5, 1, 0, tzinfo=CHINA)
        self.assertIsNone(service.get_urgent_event('student')['current'])

    def test_ongoing_exam_09_to_11_stays_visible_at_0900_and_0930(self):
        self._write('schedule.json', {})
        self._write('exams.json', {
            '4': [{
                '考试名': '期中考试', '课程': '高等数学', '位置': '教A101',
                '考试周次': '4', '考试星期': '3', '考试时间': '09:00-11:00', '座位号': '18',
            }]
        })

        self.clock.now.return_value = datetime(2026, 9, 30, 9, 0, 0, tzinfo=CHINA)
        at_start = service.get_urgent_event('student')
        self.assertIsNotNone(at_start['current'])
        self.assertEqual(at_start['current']['type'], 'exam')
        self.assertEqual(at_start['current']['title'], '高等数学')
        self.assertEqual(at_start['current']['location'], '教A101')
        self.assertEqual(at_start['current']['seat'], '18')
        self.assertEqual(at_start['current']['remaining'], 120)

        self.clock.now.return_value = datetime(2026, 9, 30, 9, 30, 0, tzinfo=CHINA)
        mid_exam = service.get_urgent_event('student')
        self.assertIsNotNone(mid_exam['current'])
        self.assertEqual(mid_exam['current']['type'], 'exam')
        self.assertEqual(mid_exam['current']['remaining'], 90)

        self.clock.now.return_value = datetime(2026, 9, 30, 11, 0, 0, tzinfo=CHINA)
        after_exam = service.get_urgent_event('student')
        self.assertIsNone(after_exam['current'])

    def test_ongoing_exam_takes_priority_over_overlapping_class_and_tracks_unplaced_exams(self):
        self._write('schedule.json', {
            '4': [{'课程名': '普通课程', '星期': '3', '节次': '2', '节数': '2', '位置': '教C101'}]
        })
        self._write('exams.json', {
            '4': [{
                '考试名': '期中考试', '课程': '高等数学', '位置': '教A101',
                '考试周次': '4', '考试星期': '3', '考试时间': '09:00-11:00', '座位号': '18',
            }],
            '': [{
                '考试名': '期末考试', '课程': '大学体育', '位置': '操场',
                '考试周次': '', '考试星期': '', '考试时间': '', '座位号': '',
            }],
        })
        self.clock.now.return_value = datetime(2026, 9, 30, 9, 30, 0, tzinfo=CHINA)
        event = service.get_urgent_event('student')
        self.assertEqual(event['current']['type'], 'exam')
        self.assertEqual(event['current']['title'], '高等数学')
        self.assertEqual(event['exams_total_count'], 2)
        self.assertEqual(event['unplaced_exams_count'], 1)

    def test_list_format_exams_cache_is_supported_in_urgent_event(self):
        self._write('schedule.json', {})
        self._write('exams.json', [{
            'exam_name': '期末考试', 'course': '线性代数', 'location': '教B202',
            'week': '4', 'day': '3', 'time': '14:00-16:00', 'seat': '09',
        }])
        event = service.get_urgent_event('student')
        self.assertEqual(event['exams_status'], 'ready')
        self.assertIsNotNone(event['next'])
        self.assertEqual(event['next']['type'], 'exam')
        self.assertEqual(event['next']['title'], '线性代数')
        self.assertEqual(event['next']['location'], '教B202')
        self.assertEqual(event['next']['seat'], '09')
        self.assertEqual(len(event['upcoming_exams']), 1)

    def test_distinguishes_unsynced_valid_empty_stale_and_partial_failure(self):
        # 1. Both unsynced
        unsynced = service.get_urgent_event('student')
        self.assertEqual(unsynced['schedule_status'], 'unsynced')
        self.assertEqual(unsynced['exams_status'], 'unsynced')
        self.assertIsNone(unsynced['schedule_cached_at'])
        self.assertIsNone(unsynced['exams_cached_at'])

        # 2. Both valid empty
        self._write('schedule.json', {})
        self._write('exams.json', {})
        valid_empty = service.get_urgent_event('student')
        self.assertEqual(valid_empty['schedule_status'], 'empty')
        self.assertEqual(valid_empty['exams_status'], 'empty')
        self.assertIsNotNone(valid_empty['schedule_cached_at'])
        self.assertIsNotNone(valid_empty['exams_cached_at'])

        # 3. Partial failure: corrupt exams.json does not break valid schedule.json
        self._write('schedule.json', {
            '4': [{'课程名': '数据结构', '星期': '3', '节次': '5', '节数': '2', '位置': '教C303'}]
        })
        self._write('exams.json', '{corrupt json')
        partial_exam_err = service.get_urgent_event('student')
        self.assertEqual(partial_exam_err['schedule_status'], 'ready')
        self.assertEqual(partial_exam_err['exams_status'], 'error')
        self.assertTrue(partial_exam_err['exams_error'])
        self.assertEqual(partial_exam_err['next']['title'], '数据结构')

        # 4. Partial failure: corrupt schedule.json does not break valid exams.json
        self._write('schedule.json', '{corrupt json')
        self._write('exams.json', {
            '4': [{'课程': '大学英语', '位置': '教D404', '考试周次': '4', '考试星期': '3', '考试时间': '14:00-16:00', '座位号': '12'}]
        })
        partial_sched_err = service.get_urgent_event('student')
        self.assertEqual(partial_sched_err['schedule_status'], 'error')
        self.assertTrue(partial_sched_err['schedule_error'])
        self.assertEqual(partial_sched_err['exams_status'], 'ready')
        self.assertEqual(partial_sched_err['next']['title'], '大学英语')

        # 5. Stale caches keep real last sync time while hiding stale events
        sched_path = self._write('schedule.json', {
            '4': [{'课程名': '旧课', '星期': '3', '节次': '5', '节数': '2', '位置': '旧楼'}]
        })
        exam_path = self._write('exams.json', {
            '4': [{'课程': '旧考', '位置': 'A101', '考试周次': '4', '考试星期': '3', '考试时间': '14:00-16:00', '座位号': '1'}]
        })
        reset_ns = max(sched_path.stat().st_mtime_ns, exam_path.stat().st_mtime_ns) + 1_000_000
        self.config['semester_cache_reset_at_ns'] = reset_ns
        stale = service.get_urgent_event('student')
        self.assertEqual(stale['schedule_status'], 'stale')
        self.assertEqual(stale['exams_status'], 'stale')
        self.assertTrue(stale['schedule_cache_stale'])
        self.assertTrue(stale['exams_cache_stale'])
        self.assertIsNotNone(stale['schedule_cached_at'])
        self.assertIsNotNone(stale['exams_cached_at'])
        self.assertIsNone(stale['current'])
        self.assertIsNone(stale['next'])
        self.assertEqual(stale['upcoming_exams'], [])


class DailyVsManualExamRaceTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.directory = Path(self.tmpdir.name)
        self.app = Flask(__name__)
        self.app.register_blueprint(data_bp)
        self.enterContext(patch.object(service, 'get_current_urp_url', return_value='https://urp.example/'))
        self.enterContext(patch('routes.data_routes.get_current_urp_url', return_value='https://urp.example/'))
        self.enterContext(patch.object(service, 'get_config', return_value={'semester_start': '2026-09-07'}))
        self.enterContext(patch.object(service, 'check_login_status', return_value=(True, {})))
        for module in ('urp.query', 'services.urp_service'):
            patcher = patch(f'{module}.user_data_file', side_effect=lambda _, name: str(self.directory / name))
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _query(html, wait=None):
        query = object.__new__(URP_query)
        query.url, query.account = 'https://urp.example/', 'student'
        def request(*args, **kwargs):
            if wait:
                wait()
            return SimpleNamespace(text=html, content=html.encode(), raise_for_status=lambda: None)
        query._request = request
        return query

    def test_daily_login_window_preserves_manual_result(self):
        def login(*args, **kwargs):
            service.persist_exams_cache('student', {'4': [{'位置': '教B202'}]})
            return True, {}
        with self.app.test_request_context('/'), patch.object(service, 'check_login_status', side_effect=login), \
                patch('urp.URP_query', return_value=self._query(EXAM_TABLE_9_HTML)):
            service.update_daily_exams({'username': 'student'})
            self.assertEqual(service.get_exams('student')[0]['location'], '教B202')

    def test_post_order_including_login_delay_newer_empty_and_newer_failure(self):
        for delay_login, newer, expected, newer_ok in (
            (False, EXAM_TABLE_10_B202_HTML, '仙林校区教B202', True),
            (True, EXAM_TABLE_10_B202_HTML, '仙林校区教B202', True),
            (False, EXAM_EMPTY_HTML, None, True),
            (False, EXAM_MALFORMED_ROW_HTML, '仙林校区教A101', False),
        ):
            with self.subTest(delay_login=delay_login, expected=expected):
                started, release = threading.Event(), threading.Event()
                results = {}
                def wait():
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError('test barrier timed out')
                def session(user, url, action):
                    if delay_login and threading.current_thread() is slow:
                        wait()
                    return action()
                def make_query(*args):
                    if threading.current_thread() is slow:
                        return self._query(EXAM_TABLE_9_HTML, None if delay_login else wait)
                    return self._query(newer)
                def post(key):
                    results[key] = self.app.test_client().post('/api/update_exams', headers={'X-Device-ID': 'dev'}).get_json()
                slow = threading.Thread(target=post, args=('old',))
                with patch('urp.URP_query', side_effect=make_query), \
                        patch('auth.get_user_by_device', return_value={'username': 'student'}), \
                        patch('auth._run_with_urp_session', side_effect=session):
                    slow.start()
                    try:
                        self.assertTrue(started.wait(3))
                        post('new')
                    finally:
                        release.set()
                        slow.join(5)
                    self.assertFalse(slow.is_alive())
                    self.assertEqual(results['new']['success'], newer_ok)
                    self.assertEqual(results['old']['success'], not newer_ok)
                    records = service.get_exams('student')
                    self.assertEqual([r['location'] for r in records], [expected] if expected else [])

    def test_slow_daily_exam_update_cannot_overwrite_newer_manual_update(self):
        daily_started = threading.Event()
        release_daily = threading.Event()
        exams_path = self.directory / 'exams.json'
        exams_path.write_text(json.dumps({'4': [{'课程': '高等数学', '位置': '教A101'}]}, ensure_ascii=False), encoding='utf-8')

        def make_query(url, account):
            q = object.__new__(URP_query)
            q.url = url
            q.account = account
            if threading.current_thread().name == 'daily-thread':
                def slow_request(*args, **kwargs):
                    daily_started.set()
                    release_daily.wait(timeout=5)
                    return SimpleNamespace(text=EXAM_TABLE_9_HTML, content=EXAM_TABLE_9_HTML.encode('utf-8'), raise_for_status=lambda: None)
                q._request = slow_request
            else:
                q._request = lambda *args, **kwargs: SimpleNamespace(
                    text=EXAM_TABLE_10_B202_HTML, content=EXAM_TABLE_10_B202_HTML.encode('utf-8'), raise_for_status=lambda: None
                )
            return q

        def run_daily():
            with self.app.test_request_context('/api/check_bind'):
                service.update_daily_exams({'username': 'student', 'password': 'secret'})

        with patch('urp.URP_query', side_effect=make_query), \
                patch('auth.get_user_by_device', return_value={'username': 'student', 'password': 'secret'}), \
                patch('auth._run_with_urp_session', side_effect=lambda user, url, action: action()):
            daily_thread = threading.Thread(target=run_daily, name='daily-thread')
            daily_thread.start()
            self.assertTrue(daily_started.wait(timeout=3))

            # While daily sync is in flight, urgent_event reports exams_syncing=True
            with self.app.test_request_context('/api/urgent_event'):
                mid_event = service.get_urgent_event('student')
                self.assertTrue(mid_event['exams_syncing'])

            # Manual update completes first with B202
            resp = self.app.test_client().post('/api/update_exams', headers={'X-Device-ID': 'dev'})
            self.assertTrue(resp.get_json()['success'])
            self.assertEqual(json.loads(exams_path.read_text(encoding='utf-8'))['4'][0]['位置'], '仙林校区教B202')

            # Now slow daily sync finishes with stale A101 -> MUST NOT overwrite B202!
            release_daily.set()
            daily_thread.join(timeout=5)
            self.assertFalse(daily_thread.is_alive())

        saved = json.loads(exams_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['4'][0]['位置'], '仙林校区教B202')


class DataRoutesAuthAndAccountTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.directory = Path(self.tmpdir.name)
        self.app = Flask(__name__)
        self.app.register_blueprint(data_bp)
        self.client = self.app.test_client()
        self.config = {'semester_start': '2026-09-07'}
        self.enterContext(patch.object(service, 'get_config', return_value=self.config))
        self.enterContext(patch('routes.data_routes.get_config', return_value=self.config))
        self.enterContext(patch.object(service, 'user_data_file', side_effect=lambda _, name: str(self.directory / name)))
        self.enterContext(patch('services.personal_schedule_service.read_personal_schedule', return_value=([], 0)))

    def test_unbound_http_200_routes_include_auth_expired_contract(self):
        with patch.object(auth, 'get_user_by_device', return_value=None):
            sched_resp = self.client.get('/api/schedule', headers={'X-Device-ID': 'dev'})
            self.assertEqual(sched_resp.status_code, 200)
            sched_json = sched_resp.get_json()
            self.assertFalse(sched_json['success'])
            self.assertEqual(sched_json.get('code'), 'AUTH_EXPIRED')
            self.assertTrue(sched_json.get('requires_relogin'))

            urgent_resp = self.client.get('/api/urgent_event', headers={'X-Device-ID': 'dev'})
            self.assertEqual(urgent_resp.status_code, 401)
            urgent_json = urgent_resp.get_json()
            self.assertFalse(urgent_json['success'])
            self.assertEqual(urgent_json.get('code'), 'AUTH_EXPIRED')
            self.assertTrue(urgent_json.get('requires_relogin'))

    def test_urgent_event_returns_account_no_store_and_rejects_mismatched_account(self):
        with patch.object(auth, 'get_user_by_device', return_value={'username': 'userB'}):
            ok = self.client.get('/api/urgent_event', headers={'X-Device-ID': 'dev', 'X-Account': 'userB'})
            self.assertEqual(ok.status_code, 200)
            self.assertIn('no-store', ok.headers.get('Cache-Control', ''))
            body = ok.get_json()
            self.assertTrue(body['success'])
            self.assertEqual(body['account'], 'userB')

            mismatch = self.client.get('/api/urgent_event', headers={'X-Device-ID': 'dev', 'X-Account': 'userA'})
            self.assertEqual(mismatch.status_code, 409)
            mbody = mismatch.get_json()
            self.assertFalse(mbody['success'])
            self.assertEqual(mbody['code'], 'ACCOUNT_MISMATCH')
            self.assertEqual(mbody['account'], 'userB')
            self.assertNotIn('event', mbody)

    def test_schedule_and_exam_reads_and_writes_reject_other_bound_account(self):
        with patch.object(auth, 'get_user_by_device', return_value={'username': 'userB'}), \
                patch('auth._run_with_urp_session', side_effect=lambda user, url, action: action()), \
                patch('urp.URP_query') as query:
            for method, path in [('GET', '/api/exams'), ('POST', '/api/update_exams'),
                                 ('GET', '/api/schedule'), ('POST', '/api/update_schedule')]:
                response = self.client.open(path, method=method, headers={'X-Device-ID': 'dev', 'X-Account': 'userA'})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json()['code'], 'ACCOUNT_MISMATCH')
                self.assertNotIn('exams', response.get_json())
            query.assert_not_called()

    def test_modal_distinguishes_missing_empty_corrupt_and_populated_exam_file(self):
        with patch.object(auth, 'get_user_by_device', return_value={'username': 'student'}):
            for payload, expected in [(None, 'unsynced'), ({}, 'empty'), ([], 'empty'),
                                      ({'4': [None]}, 'error'), ({'4': [{'课程': '高数'}]}, 'ready')]:
                with self.subTest(status=expected):
                    if payload is not None:
                        (self.directory / 'exams.json').write_text(json.dumps(payload))
                    response = self.client.get('/api/exams', headers={'X-Device-ID': 'dev', 'X-Account': 'student'})
                    body = response.get_json()
                    self.assertEqual(body['exams_status'], expected)
                    self.assertEqual(body['success'], expected != 'error')
                    self.assertEqual(len(body['exams']), int(expected == 'ready'))
                    self.assertIn('no-store', response.headers['Cache-Control'])

    def test_schedule_and_exams_routes_do_not_leak_stale_exams(self):
        exam_path = self.directory / 'exams.json'
        exam_path.write_text(json.dumps({
            '4': [{'课程': '旧考', '位置': 'A101', '考试周次': '4', '考试星期': '3', '考试时间': '09:00-11:00'}]
        }, ensure_ascii=False), encoding='utf-8')
        self.config['semester_cache_reset_at_ns'] = exam_path.stat().st_mtime_ns + 1_000_000

        with patch.object(auth, 'get_user_by_device', return_value={'username': 'student'}):
            sched = self.client.get('/api/schedule', headers={'X-Device-ID': 'dev'}).get_json()
            self.assertTrue(sched['data']['exams_cache_stale'])
            self.assertEqual(sched['data']['exams'], [])

            exams = self.client.get('/api/exams', headers={'X-Device-ID': 'dev'}).get_json()
            self.assertTrue(exams['cache_stale'])
            self.assertEqual(exams['exams'], [])


if __name__ == '__main__':
    unittest.main()
