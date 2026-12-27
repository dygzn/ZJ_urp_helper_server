"""用可控的本地传输检查并发合并，不发送网络请求。"""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import unittest
from unittest.mock import patch

import requests
from flask import Flask, g

from services import grade_reads, grade_recovery
from urp.query import URP_query, GradeEvaluationRequiredError

URL = 'https://example.invalid/'
GPA = '<input style="width:60px;" value="3.75">'


class GradeReadTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.enterContext(patch('services.config_service.get_urp_routing', return_value={}))
        self.enterContext(patch('urp.query.get_urp_routing', return_value={}))
        self.enterContext(patch('services.urp_transport.get_urp_routing', return_value={}))
        self.enterContext(patch('urp.query.load_user_cookies', return_value=({'id': 'test'}, 'v1')))
        self.enterContext(patch.object(grade_reads, 'get_config', return_value={'semester_start': '2026-09-07'}))
        self.calls = []
        self.first = threading.Event()
        self.release = threading.Event()
        self.waiting = threading.Event()
        self.html = GPA
        self.failure = None
        self.rotate = False
        wait = grade_reads.wait

        def joined(*args, **kwargs):
            self.waiting.set()
            return wait(*args, **kwargs)

        def transport(query, method, url, **options):
            self.calls.append(url)
            if len(self.calls) == 1:
                self.first.set()
                if not self.release.wait(3):
                    raise AssertionError('leader was never released')
            if self.failure:
                raise self.failure
            if self.rotate:
                query.x.cookies.set('new', '1')
            response = requests.Response()
            response.status_code = 200
            response._content = self.html.encode()
            return response

        self.enterContext(patch.object(grade_reads, 'wait', joined))
        self.enterContext(patch.object(URP_query, '_request', transport))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=3))
        self.addCleanup(self.release.set)

    def tearDown(self):
        self.release.set()
        self.pool.shutdown()
        self.assertEqual(grade_reads._pending, {})
        self.assertEqual(grade_reads._active, {})

    def read(self, name='demo', url=URL, temporary=None, version='v1', cookie='test',
             kind='gpa', exam='A', budget=10):
        with self.app.test_request_context('/api/grades/' + kind):
            if temporary:
                g.temporary_session = dict(username=name, session_id=temporary)
            query = URP_query(url, name)
            query._cookie_version = version
            with query.x:
                query.x.cookies.set('id', cookie)
                if kind == 'gpa':
                    return query.score_gpa()
                return query._grade_page('POST', url, data={'exam': exam}, timeout=budget)

    def pair(self):
        first = self.pool.submit(self.read)
        self.assertTrue(self.first.wait(2))
        second = self.pool.submit(self.read)
        self.assertTrue(self.waiting.wait(2))
        self.release.set()
        return first, second

    def test_merge_only_while_in_flight_and_parse_independently(self):
        first, second = self.pair()
        self.assertEqual(first.result()['学分绩点'], '3.75')
        self.assertEqual(second.result(), first.result())
        self.assertIsNot(second.result(), first.result())
        self.assertEqual(len(self.calls), 1)
        self.read()
        self.assertEqual(len(self.calls), 2)

    def test_cookie_rotation_requires_own_session(self):
        first = self.pool.submit(self.read)
        self.assertTrue(self.first.wait(2))
        self.rotate = True
        second = self.pool.submit(self.read)
        self.assertTrue(self.waiting.wait(2))
        self.release.set()
        self.assertEqual(first.result(), second.result())
        self.assertEqual(len(self.calls), 2)

    def test_authorization_rejection_reaches_each_caller(self):
        self.html = '<td>没有完成评估,不能查看成绩信息!</td>'
        for future in self.pair():
            with self.assertRaises(GradeEvaluationRequiredError):
                future.result()
        self.assertEqual(len(self.calls), 1)

    def test_http_error_is_not_replayed_by_joiner(self):
        response = requests.Response()
        response.status_code = 403
        self.failure = requests.HTTPError('denied', response=response)
        for future in self.pair():
            with self.assertRaises(requests.HTTPError) as error:
                future.result()
            self.assertEqual(error.exception.response.status_code, 403)
            self.assertEqual(error.exception.cookie_version, 'v1')
        self.assertEqual(len(self.calls), 1)

    def test_isolated_keys_do_not_wait(self):
        first = self.pool.submit(self.read, kind='exam_scores')
        self.assertTrue(self.first.wait(2))
        variants = [dict(name='other'), dict(url='https://other.invalid/'), dict(temporary='tmp'),
                    dict(version='v2'), dict(cookie='other'), dict(exam='B')]
        for options in variants:
            self.pool.submit(self.read, kind='exam_scores', **options).result(timeout=1)
        self.release.set()
        first.result()
        self.assertFalse(self.waiting.is_set())
        self.assertEqual(len(self.calls), len(variants) + 1)

    def test_waiter_deadline_does_not_cancel_owner(self):
        first = self.pool.submit(self.read, kind='exam_scores', budget=.1)
        self.assertTrue(self.first.wait(2))
        with self.assertRaises(grade_reads.GradeReadBusy):
            self.read(kind='exam_scores', budget=.1)
        self.release.set()
        self.assertEqual(first.result()[0], GPA)
        self.assertEqual(len(self.calls), 1)

    def test_queued_auxiliary_can_join_primary_with_reserved_capacity(self):
        queued = threading.Event()
        joined = threading.Event()
        wait_for = grade_reads._condition.wait_for

        def signal_wait(predicate, timeout):
            if not predicate():
                queued.set()
            return wait_for(predicate, timeout)

        def auxiliary():
            with grade_reads._capacity(URL, False, time.monotonic() + 5, 'overview') as (pending, leader):
                self.assertFalse(leader)
                joined.set()
                return pending.result(timeout=1)

        with patch.object(grade_reads, '_limit', 2), grade_reads._capacity(URL, False, time.monotonic()+1), \
                patch.object(grade_reads._condition, 'wait_for', signal_wait):
            job = self.pool.submit(auxiliary)
            self.assertTrue(queued.wait(1))
            with grade_reads._capacity(URL, True, time.monotonic() + 5, 'overview') as (pending, leader):
                self.assertTrue(leader)
                self.assertTrue(joined.wait(1))
                pending.set_result('page')
            self.assertEqual(job.result(), 'page')

    def test_capacity_reserves_primary_and_never_quarantines_route(self):
        with patch.object(grade_reads, '_limit', 2), grade_reads._capacity(URL, False, time.monotonic()+1):
            with grade_reads._capacity(URL, True, time.monotonic()+1):
                self.assertEqual(grade_reads._active[URL], 2)
            with self.assertRaises(grade_reads.GradeReadBusy):
                self.read(kind='exam_scores', budget=.01)
            self.assertFalse(self.calls)

        def busy():
            raise grade_reads.GradeReadBusy('busy')

        user = {'username': 'demo', 'password': None}
        with self.app.test_request_context('/api/grades/gpa'), \
                patch.object(grade_recovery, 'flag_grade_session') as flag, \
                patch.object(grade_recovery, 'get_current_urp_url', return_value=URL), \
                patch.object(grade_recovery, 'user_cookie_version', return_value='v1'), \
                patch.object(grade_recovery, 'load_grade_snapshot', return_value={'stale': True}) as snapshot:
            response = grade_recovery.run_grade_query(user, URL, busy, lambda *a, **kw: (True, {}), None)
            self.assertTrue(response.json['stale'])
            result, (_, code) = grade_recovery.run_wechat_grade_recovery(user, busy)
            self.assertIsNone(result)
            self.assertEqual(code, 503)
            snapshot.assert_called_once()
            flag.assert_not_called()
