import json
import multiprocessing
import os
import tempfile
import time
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


def publish_in_worker(directory):
    query = object.__new__(URP_query)
    query.account, query._session_id, query.url = 'student', None, 'https://urp.example/'
    query._request = lambda *a, **kw: SimpleNamespace(text=DETAIL_TABLE.replace('机械制造基础C', '其他进程'))
    with patch('services.config_service.CONFIG_FILE', str(directory / 'config.json')), \
         patch('urp.query.user_data_file', side_effect=lambda _, name: str(directory / name)):
        query.schedule_cx()


class ScheduleUpdateFallbackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.cache = self.directory / 'schedule.json'
        self.reference = self.directory / 'schedule_reference.json'
        self.config_path = self.directory / 'config.json'
        self.config_path.write_text(json.dumps({'semester_start': '2026-09-07'}))
        self.enterContext(patch('services.config_service.CONFIG_FILE', str(self.config_path)))
        self.query = object.__new__(URP_query)
        self.query.account = 'student'
        self.query._session_id = None
        self.query.url = 'https://urp.example/'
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

    def view(self):
        return get_schedule('student', config={'semester_start': '2026-09-07'})

    def test_nonempty_primary_uses_only_the_original_endpoint(self):
        data, calls = self.update(DETAIL_TABLE, '')
        self.assertEqual(list(data), ['2', '14', '15'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), data)

    def test_partial_current_or_historical_rows_cannot_replace_either_cache(self):
        second = '<tr>' + ''.join(f'<td>{v}</td>' for v in ('M2', '第二门', *DETAIL_ROW[2:])) + '</tr>'
        full = DETAIL_TABLE.replace('</tbody>', second + '</tbody>')
        self.update(full, '')
        self.update(EMPTY_TABLE, OPTIONS + GRID)
        before = {path: (path.stat().st_ino, path.read_bytes()) for path in (self.cache, self.reference)}
        broken = (
            full[:full.index('第二门') + 1],
            full.split(second)[0] + '<!-- </table> --><script>"</table>"</script>',
            full.replace(second, '<tr><td>M2</td><td>第二门</td></tr>'),
            full.replace('<td>第二门', '<td rowspan="2">第二门'),
            full.replace('第一节', '第十节'),
        )
        for html in broken:
            for pages in ((html,), (EMPTY_TABLE, OPTIONS, OPTIONS + GRID + html)):
                with self.subTest(pages=len(pages), tail=html[-60:]):
                    self.mock_school(*pages)
                    with self.assertRaisesRegex(ValueError, '不完整'):
                        self.query.schedule_cx()
                    for path, snapshot in before.items():
                        self.assertEqual((path.stat().st_ino, path.read_bytes()), snapshot)

    def test_truncated_grid_or_selector_cannot_replace_reference(self):
        self.update(EMPTY_TABLE, OPTIONS + GRID)
        before = self.reference.stat().st_ino
        for broken in (GRID.split('</table>')[0], OPTIONS.split('</select>')[0],
                       GRID.replace('<td>机械', '<td rowspan="2">机械'),
                       GRID.replace('</tbody>', '<tr><td>第二节</td><td>第二门</td></tr></tbody>')):
            with self.subTest(tail=broken[-60:]):
                self.mock_school(EMPTY_TABLE, OPTIONS, OPTIONS + broken)
                with self.assertRaisesRegex(ValueError, '不完整'):
                    self.query.schedule_cx()
                self.assertEqual(self.reference.stat().st_ino, before)
                self.assertFalse(self.cache.exists())

    def test_requested_semester_removed_from_history_cannot_replace_current_courses(self):
        self.update(DETAIL_TABLE, '')
        before = self.cache.read_bytes()
        disappeared = OPTIONS.replace(f'<option value="{LATEST}">2026-2027学年秋</option>', '')
        self.mock_school(EMPTY_TABLE, OPTIONS, disappeared + DETAIL_TABLE.replace('机械制造基础C', '上学期课程'))
        with self.assertRaisesRegex(ValueError, '学期'):
            self.query.schedule_cx()
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertFalse(self.reference.exists())

    def test_partial_or_invalid_slot_in_full_width_row_rejects_the_whole_update(self):
        def page(**fields):
            row = dict(zip(HEADERS, DETAIL_ROW))
            row.update({'课程号': 'M2', '课程名': '第二门', **fields})
            cells = ''.join(f'<td>{value}</td>' for value in row.values())
            return DETAIL_TABLE.replace('</tbody>', f'<tr>{cells}</tr></tbody>')

        original, _ = self.update(page(), '')
        self.assertEqual(len(original['2']), 2)
        self.update(EMPTY_TABLE, OPTIONS + GRID)
        before = [(p.stat().st_ino, p.read_bytes()) for p in (self.cache, self.reference)]
        for field, value in (
            ('课程名', ''), ('周次', ''), ('周次', '第14-12周'), ('周次', '第2,14-12周'),
            ('周次', '第0周'), ('周次', '第26周'), ('星期', ''), ('星期', '8'),
            ('节次', ''), ('节次', '不详'), ('节次', '11'), ('节数', ''), ('节数', '0'),
        ):
            broken = page(**{field: value})
            for pages in ((broken,), (EMPTY_TABLE, OPTIONS, OPTIONS + GRID + broken)):
                with self.subTest(field=field, value=value, pages=len(pages)):
                    self.mock_school(*pages)
                    with self.assertRaisesRegex(ValueError, '不完整'):
                        self.query.schedule_cx()
                    self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (self.cache, self.reference)], before)

    def test_unscheduled_course_with_no_time_fields_does_not_block_other_courses(self):
        cells = '<td>M2</td><td>尚未排课</td><td>3</td><td>教师</td>' + '<td></td>' * 7
        html = DETAIL_TABLE.replace('</tbody>', f'<tr>{cells}</tr></tbody>')
        for pages in ((html,), (EMPTY_TABLE, OPTIONS, OPTIONS + html)):
            with self.subTest(pages=len(pages)):
                self.mock_school(*pages)
                data = self.query.schedule_cx()
                self.assertEqual([row['课程名'] for row in data['2']], ['机械制造基础C'])

    def test_empty_notice_and_merged_grid_remain_available_as_reference(self):
        row = '<tr><td>第二节</td>' + '<td></td>' * 6 + '</tr>'
        grid = GRID.replace('<td>机械', '<td rowspan="2">机械').replace('</tbody>', row + '</tbody>')
        self.update(EMPTY_TABLE.replace(' colspan="11"', ''), OPTIONS + grid)
        course = self.view()['schedule_reference']['courses'][0]
        self.assertEqual((course['星期'], course['节次'], course['节数']), ('1', '1', '2'))

    def test_late_update_cannot_overwrite_a_newer_success_across_sources(self):
        for old_reference in (True, False):
            for new_reference in (True, False):
                with self.subTest(old_reference=old_reference, new_reference=new_reference):
                    def school(*args, **kwargs):
                        if old_reference and args[0] == 'GET':
                            return SimpleNamespace(text=EMPTY_TABLE)
                        fresh = (GRID if new_reference else DETAIL_TABLE).replace('机械制造基础C', '新请求')
                        self.update(EMPTY_TABLE if new_reference else fresh, OPTIONS + fresh)
                        return SimpleNamespace(text=GRID if old_reference else DETAIL_TABLE)

                    self.query._request = school
                    with self.assertRaisesRegex(RuntimeError, '更新的课表'):
                        self.query.schedule_cx()
                    path = self.reference if new_reference else self.cache
                    self.assertIn('新请求', path.read_text(encoding='utf-8'))

    def test_failed_newer_request_does_not_discard_pending_success(self):
        self.update(DETAIL_TABLE, '')
        marker = self.directory / '.schedule.generation'
        previous = marker.read_bytes()
        replace = os.replace

        def fail_schedule(source, target):
            if Path(target) == self.cache:
                self.assertNotEqual(marker.read_bytes(), previous)
                raise OSError('写入失败')
            replace(source, target)

        def school(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, '未查到'):
                self.update(EMPTY_TABLE, OPTIONS)
            with patch('os.replace', side_effect=fail_schedule), self.assertRaisesRegex(OSError, '写入失败'):
                self.update(DETAIL_TABLE, '')
            self.assertEqual(marker.read_bytes(), previous)
            self.assertFalse(list(self.directory.glob('*.tmp')))
            return SimpleNamespace(text=DETAIL_TABLE)

        self.query._request = school
        data = self.query.schedule_cx()
        self.assertEqual(json.loads(self.cache.read_text(encoding='utf-8')), data)

    def test_marker_write_failure_cannot_let_an_older_request_overwrite_a_success(self):
        from services.schedule_cache_service import begin_schedule_update

        slow = begin_schedule_update('student', None, self.cache)
        original, _ = self.update(DETAIL_TABLE, '')
        marker = self.directory / '.schedule.generation'
        before = marker.read_bytes()
        replace = os.replace
        write = Path.write_text

        def fail_write(path, *args, **kwargs):
            if path == marker:
                write(path, '')
                raise OSError('磁盘写满')
            return write(path, *args, **kwargs)

        def fail_replace(source, target):
            if Path(target) == marker:
                raise OSError('磁盘写满')
            replace(source, target)

        with patch.object(Path, 'write_text', fail_write), patch('os.replace', side_effect=fail_replace), \
             self.assertRaisesRegex(OSError, '磁盘写满'):
            self.update(DETAIL_TABLE, '')
        self.assertEqual(marker.read_bytes(), before)
        with self.assertRaisesRegex(RuntimeError, '更新的课表'):
            slow.publish('student', {'1': []})
        self.assertEqual(json.loads(self.cache.read_bytes()), original)
        self.assertFalse(list(self.directory.glob('*.tmp')))

    def test_corrupt_marker_blocks_an_inflight_write_and_allows_a_new_attempt(self):
        from services.schedule_cache_service import begin_schedule_update

        slow = begin_schedule_update('student', None, self.cache)
        original, _ = self.update(DETAIL_TABLE, '')
        marker = self.directory / '.schedule.generation'
        marker.write_bytes(b'')
        with self.assertRaises(RuntimeError):
            slow.publish('student', {'1': []})
        self.assertEqual(json.loads(self.cache.read_bytes()), original)
        self.update(DETAIL_TABLE, '')
        self.assertGreater(int(marker.read_bytes()), 0)

    def test_publication_in_another_worker_invalidates_slow_response(self):
        def school(*args, **kwargs):
            worker = multiprocessing.get_context('spawn').Process(target=publish_in_worker, args=(self.directory,))
            worker.start()
            worker.join(10)
            if worker.is_alive():
                worker.terminate()
                worker.join()
            self.assertEqual(worker.exitcode, 0)
            return SimpleNamespace(text=DETAIL_TABLE)

        self.query._request = school
        with self.assertRaisesRegex(RuntimeError, '更新的课表'):
            self.query.schedule_cx()
        self.assertEqual(json.loads(self.cache.read_bytes())['2'][0]['课程名'], '其他进程')

    def test_earlier_publication_does_not_block_newer_complete_data_or_lose_its_metadata(self):
        from services.schedule_cache_service import begin_schedule_update
        from services.urp_service import read_raw_schedule

        for complete in (True, False):
            self.cache.unlink(missing_ok=True)
            earlier = begin_schedule_update('student', None, self.cache)
            old = {'2': [{'课程名': '较早的完整课表', '教师': '张老师', '星期': '2', '节次': '1', '节数': '2'}]}
            details = DETAIL_TABLE if complete else DETAIL_TABLE.replace('张老师', '')
            self.mock_school(EMPTY_TABLE, OPTIONS, OPTIONS + details)

            def overlap(*args, **kwargs):
                cached = read_raw_schedule(*args, **kwargs)
                if not cached:
                    earlier.publish('student', old)
                return cached

            with self.subTest(complete=complete), patch('services.urp_service.read_raw_schedule', side_effect=overlap):
                if complete:
                    self.query.schedule_cx()
                    self.assertEqual(json.loads(self.cache.read_bytes())['2'][0]['课程名'], '机械制造基础C')
                else:
                    with self.assertRaisesRegex(RuntimeError, '完整课表'):
                        self.query.schedule_cx()
                    self.assertEqual(json.loads(self.cache.read_bytes()), old)

    def test_semester_or_reset_change_during_update_rejects_both_cache_writes(self):
        self.update(DETAIL_TABLE, '')
        self.update(EMPTY_TABLE, OPTIONS + GRID)
        before = [path.stat().st_ino for path in (self.cache, self.reference)]
        for pages in ((DETAIL_TABLE,), (EMPTY_TABLE, GRID), (EMPTY_TABLE, OPTIONS, OPTIONS + DETAIL_TABLE)):
            for change in ({'semester_start': '2027-03-01'}, {'semester_cache_reset_at_ns': time.time_ns()}):
                term = {'semester_start': '2026-09-07'}
                self.config_path.write_text(json.dumps(term))
                responses = iter(pages)

                def school(*args, **kwargs):
                    self.config_path.write_text(json.dumps({**term, **change}))
                    return SimpleNamespace(text=next(responses))

                self.query._request = school
                with self.subTest(pages=len(pages), change=change), Flask(__name__).test_request_context():
                    with self.assertRaisesRegex(RuntimeError, '学期'):
                        self.query.schedule_cx()
                    self.assertEqual([path.stat().st_ino for path in (self.cache, self.reference)], before)

    def test_unreadable_config_at_publication_cannot_mark_old_data_as_fresh(self):
        from services.config_service import ConfigUnavailable

        self.update(DETAIL_TABLE, '')
        before = self.cache.stat().st_ino

        def school(*args, **kwargs):
            self.config_path.write_text('{')
            return SimpleNamespace(text=DETAIL_TABLE)

        self.query._request = school
        with Flask(__name__).test_request_context(), self.assertRaises(ConfigUnavailable):
            self.query.schedule_cx()
        self.assertEqual(self.cache.stat().st_ino, before)
        self.assertFalse(list(self.directory.glob('*.tmp')))

    def test_expired_temporary_session_cannot_publish_or_recreate_directory(self):
        with Flask(__name__).test_request_context():
            self.query._session_id = 'temporary'
            for remove in (False, True):
                for reference in (False, True):
                    directory = self.directory / f'temporary-{remove}-{reference}'
                    directory.mkdir()
                    g.temporary_session = {'username': 'student', 'session_id': 'temporary',
                                           'expires_at': time.time() + 10}

                    def school(method, *args, **kwargs):
                        if reference and method == 'GET':
                            return SimpleNamespace(text=EMPTY_TABLE)
                        g.temporary_session['expires_at'] = time.time() - 1
                        if remove:
                            directory.rmdir()
                        return SimpleNamespace(text=GRID if reference else DETAIL_TABLE)

                    self.query._request = school
                    with self.subTest(remove=remove, reference=reference), \
                         patch('urp.query.user_data_file', side_effect=lambda _, name: str(directory / name)):
                        with self.assertRaisesRegex(RuntimeError, '会话'):
                            self.query.schedule_cx()
                        self.assertEqual(directory.exists(), not remove)
                        self.assertEqual(list(directory.glob('*')), [])

    def test_replaced_device_session_cannot_publish_from_an_old_request_snapshot(self):
        with Flask(__name__).test_request_context():
            self.query._session_id = 'temporary'
            g.temporary_session = {'username': 'student', 'session_id': 'temporary',
                                   'device_id': 'device', 'expires_at': time.time() + 60}
            replacement = dict(g.temporary_session, session_id='replacement')
            with patch('services.schedule_cache_service.get_temporary_session', return_value=replacement), \
                 self.assertRaisesRegex(RuntimeError, '临时会话已失效'):
                self.update(DETAIL_TABLE, '')
            self.assertFalse(self.cache.exists())
            self.assertFalse(list(self.directory.glob('*.tmp')))

    def test_unchanged_school_schedule_is_prepared_once_without_sharing_mutable_results(self):
        self.update(DETAIL_TABLE.replace('501', '缓存测试教室'), '')
        with patch('services.personal_schedule_service.identify_schedule', wraps=identify_schedule) as prepare:
            first = self.view()
            first['schedule']['2'][0]['教室'] = 'local'
            second = self.view()

        self.assertEqual(second['schedule']['2'][0]['教室'], '缓存测试教室')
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

    def test_legacy_history_without_duration_column_uses_grid_reference(self):
        legacy = ('<table><thead><tr><th>课程名</th><th>周次</th><th>星期</th><th>节次</th><th>教室</th>'
                  '</tr></thead><tbody><tr><td>机械制造基础C</td><td>第2周</td><td>1</td>'
                  '<td>第一节</td><td>501</td></tr></tbody></table>')
        self.update(EMPTY_TABLE, OPTIONS + GRID + legacy)
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.view()['schedule_reference']['courses'][0]['课程名'], '机械制造基础C')

    def test_unknown_history_term_is_reference_only_even_when_it_has_complete_details(self):
        original, _ = self.update(DETAIL_TABLE, '')
        for selector in ('', '<select name="zxjxjhh"><option value="unknown" selected>未知学期</option></select>'):
            with self.subTest(selector=selector):
                self.mock_school(EMPTY_TABLE, selector + DETAIL_TABLE.replace('机械制造基础C', '未知学期课程'))
                self.assertEqual(self.query.schedule_cx(), original)
                self.assertEqual(json.loads(self.cache.read_bytes()), original)
                self.assertEqual(json.loads(self.reference.read_bytes())['courses'][0]['课程名'], '未知学期课程')

    def test_requested_history_term_remains_known_if_response_omits_selector(self):
        weekly, _ = self.update(EMPTY_TABLE, DETAIL_TABLE)
        self.assertEqual(weekly['2'][0]['课程名'], '机械制造基础C')
        self.assertTrue(self.cache.exists())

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

    def test_school_schedule_and_reminders_skip_personal_tables(self):
        from services.urp_service import get_urgent_event

        self.update(DETAIL_TABLE, '')
        with patch('services.personal_schedule_service.get_db', side_effect=AssertionError('读取了个人课表')), \
             patch('services.study_service.saved_study_entries', return_value=[]), \
             patch('services.urp_service.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 9, 14, 8, 31, tzinfo=CHINA)
            result = self.view()
            event = get_urgent_event('student')
        self.assertFalse({'revision', 'personal_schedule_notices', 'semester_key', 'owner_token'} & result.keys())
        self.assertEqual(result['schedule']['2'][0]['星期'], 1)
        self.assertEqual(event['current']['title'], '机械制造基础C')
        self.assertEqual(event['current']['time'], '08:20-10:00')

    def test_personal_write_endpoints_are_removed(self):
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        client = app.test_client()
        for method, path in [('POST', 'personal'), ('PATCH', 'personal/id'), ('DELETE', 'personal/id'),
                             ('PUT', 'overrides/id'), ('DELETE', 'overrides/id'), ('POST', 'undo')]:
            with self.subTest(method=method, path=path):
                self.assertEqual(client.open('/api/schedule/' + path, method=method).status_code, 404)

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
