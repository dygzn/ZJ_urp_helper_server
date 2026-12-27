"""考试缓存原子发布、代次失效和登录日更快速判断的离线测试。"""

import json
import multiprocessing
import os
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

from flask import Flask, g
from requests import Response

from services import config_service, exam_cache_service, urp_service
from services.personal_schedule_service import CHINA
from urp.query import URP_query


def exam_page(body=''):
    headers = ('考试名称', '校区', '教学楼', '教室', '课程', '考试周次', '考试星期', '考试时间', '座位号', '备注')
    return ('<table><thead><tr>' + ''.join(f'<th>{text}</th>' for text in headers)
            + '</tr></thead><tbody>' + body + '</tbody></table>')


def exam_row(course):
    cells = ('期中', '东校区', 'A', '101', course, '6', '5', '09:00-10:00', '01', '')
    return '<tr>' + ''.join(f'<td>{text}</td>' for text in cells) + '</tr>'


def publish_in_worker():
    update = exam_cache_service.begin_exam_update('student')
    update.publish('student', {'2': []})


class ExamCachePublicationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory)
        self.app = Flask(__name__)
        self.user = {'username': 'student', 'password': 'test'}
        self.cache = Path('user_data/student/exams.json')
        self.cache.parent.mkdir(parents=True)
        self.previous = b'{"1": [{"course": "old"}]}'
        self.cache.write_bytes(self.previous)
        self.config = {'semester_start': '2026-09-07', 'semester_cache_reset_at_ns': 1}
        config_service.save_config(self.config)

    def scrape(self, page, during_request=None):
        query = URP_query('https://urp.example.invalid/', self.user['username'])
        def respond(*args, **kwargs):
            if during_request:
                during_request()
            response = Response()
            response.encoding = 'utf-8'
            response.status_code = 200
            response._content = page.encode('utf-8')
            return response

        with query.x, patch.object(query, '_request', side_effect=respond):
            return query.exam_cx()

    def test_unrecognized_short_truncated_and_blank_rows_keep_previous_version(self):
        for page in (
            '<table><tr><th>考试名</th></tr></table>',
            exam_page('<tr><td colspan="10">系统维护，请稍后再试</td></tr>'),
            exam_page('<tr><td>考试</td><td>残缺</td></tr>'),
            exam_page(exam_row('完整行') + '<tr><td>考试</td><td>残缺</td></tr>'),
            exam_page('<tr>' + '<td></td>' * 10 + '</tr>'),
            exam_page().split('</tbody>')[0],
        ):
            with self.subTest(page=page):
                with self.assertRaises(ValueError):
                    self.scrape(page)
                self.assertEqual(self.cache.read_bytes(), self.previous)

    def test_empty_body_or_explicit_notice_publishes_empty_version(self):
        for page in (exam_page(), exam_page('<tr><td colspan="10">暂无考试安排。</td></tr>')):
            self.cache.write_bytes(self.previous)
            self.assertEqual(self.scrape(page), {})
            self.assertEqual(self.cache.read_bytes(), b'{}')

    def test_failed_manual_update_invalidates_study_verification_until_next_success(self):
        self.scrape(exam_page())
        self.assertEqual(urp_service.verified_exam_slots('student', self.config), [])
        with self.assertRaises(ValueError):
            self.scrape(exam_page('<tr><td>残缺</td></tr>'))
        self.assertEqual(self.cache.read_bytes(), b'{}')
        self.assertIsNone(urp_service.verified_exam_slots('student', self.config))
        self.scrape(exam_page(exam_row('数学')))
        self.assertEqual(len(urp_service.verified_exam_slots('student', self.config)), 1)

    def verify_for_study(self, html, *, user=None):
        response = Response()
        response.status_code = 200
        response.encoding = 'utf-8'
        response._content = html.encode('utf-8')
        with patch.object(urp_service, 'check_login_status', return_value=(True, {})), \
                patch.object(urp_service, 'get_current_urp_url', return_value='https://urp.example.invalid/'), \
                patch.object(URP_query, '_request', return_value=response) as fetch:
            urp_service.update_daily_exams(user or self.user, ensure_cache=True)
            return fetch.call_count

    def test_study_refresh_is_separate_and_keeps_old_exam_even_after_empty_response(self):
        self.scrape(exam_page(exam_row('保留')))
        old = time.time() - 86400
        os.utime(self.cache, (old, old))
        daily = self.cache.with_name('daily_exams.json')
        daily.write_text('{"date":"2000-01-01"}')
        files = [self.cache, daily, self.cache.with_name('.exams.generation')]
        before = [(f.read_bytes(), f.stat().st_mtime_ns) for f in files]
        self.assertEqual(self.verify_for_study(exam_page()), 1)
        self.assertEqual([(f.read_bytes(), f.stat().st_mtime_ns) for f in files], before)
        self.assertEqual(urp_service.verified_exam_slots('student', self.config)[0][:4], (6, 5, 540, 600))
        self.assertEqual(self.verify_for_study(exam_page()), 0)
        self.assertIsNone(urp_service.verified_exam_slots('student', dict(self.config, semester_cache_reset_at_ns=2)))
        self.scrape(exam_page())
        self.assertEqual(urp_service.verified_exam_slots('student', self.config), [])

    def test_study_missing_source_refresh_does_not_publish_regular_files_or_hide_new_failure(self):
        self.cache.unlink()
        self.assertEqual(self.verify_for_study(exam_page(exam_row('自习核验'))), 1)
        self.assertEqual(urp_service.verified_exam_slots('student', self.config)[0][:4], (6, 5, 540, 600))
        for name in ('exams.json', 'daily_exams.json', '.exams.generation', '.exams.failed'):
            self.assertFalse(self.cache.with_name(name).exists(), name)
        self.assertIsNone(urp_service.verified_exam_slots('other', self.config))
        with self.assertRaises(ValueError):
            self.scrape(exam_page('<tr><td>残缺</td></tr>'))
        self.assertIsNone(urp_service.verified_exam_slots('student', self.config))

    def test_study_failure_does_not_mark_normal_exam_refresh_as_failed(self):
        self.assertEqual(self.verify_for_study(exam_page('<tr><td>残缺</td></tr>')), 1)
        self.assertEqual(self.verify_for_study(exam_page()), 0)
        self.assertIsNone(urp_service.verified_exam_slots('student', self.config))
        self.assertFalse(self.cache.with_name('.exams.failed').exists())
        self.assertFalse(self.cache.with_name('daily_exams.json').exists())

    def test_study_empty_refresh_cannot_resolve_ambiguous_original_records(self):
        for clock in ('09:15', '09:15-10:15,14:30-16:00'):
            with self.subTest(clock=clock):
                self.cache.write_text(json.dumps({'1':[{'考试星期':1, '考试时间':clock}]}))
                update = exam_cache_service.begin_exam_update('student', study_day=datetime.now(CHINA).date().isoformat())
                update.publish('student', {})
                self.assertIsNone(urp_service.verified_exam_slots('student', self.config))

    def test_study_temporary_refresh_isolated_from_persistent_account(self):
        with self.app.test_request_context():
            g.temporary_session = {'username':'student', 'session_id':'b'*32}
            self.assertEqual(self.verify_for_study(exam_page(), user={**self.user, 'temporary':True}), 1)
            self.assertEqual(urp_service.verified_exam_slots('student', self.config), [])
            self.assertFalse(Path(exam_cache_service.user_data_file('student', 'exams.json')).exists())
        self.assertIsNone(urp_service.verified_exam_slots('student', self.config))
        self.assertEqual(self.cache.read_bytes(), self.previous)

    def test_study_verification_expires_at_china_midnight_and_rejects_pending_days(self):
        self.cache.unlink()
        self.assertEqual(self.verify_for_study(exam_page(exam_row('新考试'))), 1)
        tomorrow = datetime.now(CHINA) + timedelta(days=1)
        with patch.object(urp_service, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = tomorrow
            self.assertIsNone(urp_service.verified_exam_slots('student', self.config))
            self.assertEqual(self.verify_for_study(exam_page(exam_row('待定').replace('09:00-10:00', ''))), 1)
            self.assertIsNone(urp_service.verified_exam_slots('student', self.config))
        self.assertFalse(self.cache.exists())

    def test_slow_study_request_cannot_override_manual_publication(self):
        self.cache.unlink()
        pending = exam_cache_service.begin_exam_update('student', study_day=datetime.now(CHINA).date().isoformat())
        latest = self.scrape(exam_page(exam_row('最新')))
        with self.assertRaises(RuntimeError):
            pending.publish('student', {})
        self.assertEqual(json.loads(self.cache.read_bytes()), latest)
        self.assertEqual(len(urp_service.verified_exam_slots('student', self.config)), 1)
        self.assertFalse(self.cache.with_name('.study-exams.json').exists())

    def test_concurrent_study_rechecks_use_one_login_without_publishing_regular_exams(self):
        self.cache.unlink()
        response = Response()
        response.status_code = 200
        response.encoding = 'utf-8'
        response._content = exam_page().encode()
        with patch.object(urp_service, 'check_login_status', return_value=(True, {})) as login, \
             patch.object(urp_service, 'get_current_urp_url', return_value='https://urp.example.invalid/'), \
             patch.object(URP_query, '_request', return_value=response) as fetch, \
             ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: urp_service.update_daily_exams(self.user, ensure_cache=True), range(8)))
        login.assert_called_once()
        fetch.assert_called_once()
        self.assertEqual(urp_service.verified_exam_slots('student', self.config), [])
        self.assertFalse(self.cache.exists())

    def test_interrupted_publication_keeps_old_file_and_removes_temporary(self):
        def fail_replace(source, target):
            self.assertEqual(Path(source).parent, self.cache.resolve().parent)
            self.assertEqual(Path(target), self.cache)
            self.assertEqual(json.loads(Path(source).read_bytes())['6'][0]['课程'], '代数')
            self.assertEqual(self.cache.read_bytes(), self.previous)
            raise OSError('publication interrupted')

        with patch.object(exam_cache_service.os, 'replace', side_effect=fail_replace):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.scrape(exam_page(exam_row('代数')))
        self.assertEqual(self.cache.read_bytes(), self.previous)
        self.assertFalse(list(self.cache.parent.glob('*.tmp')))

    def test_slow_result_cannot_overwrite_newer_result(self):
        requested, finish = Event(), Event()

        def delay():
            requested.set()
            self.assertTrue(finish.wait(5))

        with ThreadPoolExecutor(max_workers=1) as pool:
            slow = pool.submit(self.scrape, exam_page(exam_row('旧数据')), delay)
            try:
                self.assertTrue(requested.wait(5))
                latest = self.scrape(exam_page(exam_row('新数据')))
            finally:
                finish.set()
            with self.assertRaisesRegex(RuntimeError, '更新的考试查询'):
                slow.result()
        self.assertEqual(json.loads(self.cache.read_bytes()), latest)

    def test_publication_in_another_worker_invalidates_previous_generation(self):
        update = exam_cache_service.begin_exam_update('student')
        worker = multiprocessing.get_context('spawn').Process(target=publish_in_worker)
        worker.start()
        worker.join(10)
        if worker.is_alive():
            worker.terminate()
            worker.join()
        self.assertEqual(worker.exitcode, 0)
        with self.assertRaisesRegex(RuntimeError, '更新的考试查询'):
            update.publish('student', {})
        self.assertEqual(json.loads(self.cache.read_bytes()), {'2': []})

    def test_later_failure_does_not_discard_valid_inflight_result(self):
        update = exam_cache_service.begin_exam_update('student')
        with self.assertRaises(ValueError):
            self.scrape(exam_page('<tr><td colspan="10">系统维护</td></tr>'))
        later = exam_cache_service.begin_exam_update('student')
        with patch.object(os, 'replace', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            later.publish('student', {})
        update.publish('student', {'3': []})
        self.assertEqual(json.loads(self.cache.read_bytes()), {'3': []})

    def test_earlier_success_does_not_block_later_success(self):
        first = exam_cache_service.begin_exam_update('student')
        second = exam_cache_service.begin_exam_update('student')
        first.publish('student', {'1': []})
        second.publish('student', {'2': []})
        self.assertEqual(json.loads(self.cache.read_bytes()), {'2': []})

    def test_preserve_pending_exams_without_a_time(self):
        result = self.scrape(exam_page(exam_row('待定').replace('09:00-10:00', '')))
        self.assertEqual(result['6'][0]['考试时间'], '')

    def test_readers_keep_previous_version_during_partial_serialization(self):
        writing, finish = Event(), Event()

        def pause_write(value, stream, **options):
            stream.write('{"2":')
            stream.flush()
            writing.set()
            self.assertTrue(finish.wait(5))
            stream.write('[]}')

        update = exam_cache_service.begin_exam_update('student')
        with patch.object(exam_cache_service.json, 'dump', side_effect=pause_write), ThreadPoolExecutor(1) as pool:
            writer = pool.submit(update.publish, 'student', {'2': []})
            try:
                self.assertTrue(writing.wait(5))
                self.assertEqual(self.cache.read_bytes(), self.previous)
            finally:
                finish.set()
            writer.result()
        self.assertEqual(json.loads(self.cache.read_bytes()), {'2': []})

    def test_reset_during_request_bypasses_flask_config_snapshot(self):
        def reset():
            # 模拟另一进程重置同一学期，当前请求仍持有旧的配置副本。
            config_service.save_json_file(config_service.CONFIG_FILE, {**self.config, 'semester_cache_reset_at_ns': 2})

        with self.app.test_request_context():
            with self.assertRaisesRegex(RuntimeError, '学期已变更'):
                self.scrape(exam_page(), reset)
        self.assertEqual(self.cache.read_bytes(), self.previous)

    def test_changed_session_cannot_write_to_either_directory(self):
        with self.app.test_request_context():
            g.temporary_session = {'username': 'student', 'session_id': 'a' * 32}
            temporary = Path('user_data/.temporary') / g.temporary_session['session_id']
            temporary.mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, '会话已变更'):
                self.scrape(exam_page(), lambda: setattr(g, 'temporary_session', None))
            self.assertFalse((temporary / 'exams.json').exists())
            self.assertEqual(self.cache.read_bytes(), self.previous)

    def test_deleted_temporary_session_is_not_recreated_by_scrape_or_daily_worker(self):
        with self.app.test_request_context(), patch.object(exam_cache_service, 'get_temporary_session', return_value=None):
            g.temporary_session = {'username': 'student', 'session_id': 'a' * 32, 'device_id': 'device'}
            temporary = Path('user_data/.temporary') / g.temporary_session['session_id']
            temporary.mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, '临时会话已失效'):
                self.scrape(exam_page(), lambda: shutil.rmtree(temporary))
            with patch.object(urp_service, 'check_login_status') as login:
                urp_service.update_daily_exams({**self.user, 'temporary': True, 'password': None})
                login.assert_not_called()
            self.assertFalse(temporary.exists())
            self.assertEqual(self.cache.read_bytes(), self.previous)

    def test_daily_success_and_cooldown_do_not_create_threads_or_claim_slots(self):
        marker = self.cache.with_name('daily_exams.json')
        today = datetime.now(CHINA).date().isoformat()
        semester = exam_cache_service.exam_semester(self.config)
        with self.app.test_request_context(), patch.object(urp_service.threading, 'Thread') as thread, \
                patch.object(urp_service, '_try_start_auto_update') as claim:
            for value in ({'date': today, 'semester': semester}, {'retry_at': time.time() + 60},
                          {'semester': semester, 'retry_at': time.time() + 60}):
                marker.write_text(json.dumps(value))
                urp_service.start_daily_exam_update(self.user)
            claim.assert_not_called()
            thread.assert_not_called()

    def test_stale_or_broken_marker_defers_to_locked_recheck(self):
        marker = self.cache.with_name('daily_exams.json')
        today = datetime.now(CHINA).date().isoformat()
        semester = exam_cache_service.exam_semester(self.config)
        with self.app.test_request_context(), patch.object(urp_service.threading, 'Thread') as thread, \
                patch.object(urp_service, 'check_login_status') as login:
            for content in ('{', '{"retry_at":"broken"}', json.dumps({'date': today, 'semester': ['old', 1]})):
                marker.write_text(content)
                urp_service.start_daily_exam_update(self.user)
                thread.return_value.start.assert_called_once()
                marker.write_text(json.dumps({'date': today, 'semester': semester}))
                thread.call_args.kwargs['target']()
                login.assert_not_called()
                thread.reset_mock()


if __name__ == '__main__':
    unittest.main()
