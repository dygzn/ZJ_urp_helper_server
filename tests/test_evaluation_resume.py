"""离线验证批量评教在读取问卷过期与提交结果不明时的不同处理。"""
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import requests
from flask import Flask

from routes.data_routes import data_bp
from services import course_write_guard
from urp.login import URPSessionExpiredError

QUESTIONNAIRE = '<table><tr><td><input type="radio" name="1" value="5_1"></td></tr></table>'


class EvaluationResumeTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(data_bp)
        self.app = app
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(course_write_guard, 'STATE_DIR', self.directory))
        self.enterContext(patch.object(course_write_guard, 'get_db'))
        self.binding = self.enterContext(patch.object(course_write_guard, 'binding_is_current', return_value=True))
        self.courses = [dict(wjbm='form', bpr=t, pgnr='item') for t in 'AB']
        self.writes = []
        self.expire_on_show = True
        self.submit_error = None
        for name, value in [
            ('auth.get_user_by_device', {'username': 'student', 'password': ''}),
            ('auth._check_member_access', (True, None)),
            ('auth.invalidate_login_cache', None),
            ('auth.get_current_urp_url', 'http://offline.test/'),
            ('services.urp_service.get_current_urp_url', 'http://offline.test/'),
            ('routes.data_routes.get_current_urp_url', 'http://offline.test/'),
            ('urp.query.load_user_cookies', ({}, '')),
            ('services.urp_transport.get_urp_routing', {'transport': 'zerotier'}),
        ]:
            self.enterContext(patch(name, return_value=value))
        self.login = self.enterContext(patch('auth.check_login_status', return_value=(True, {})))
        self.transport = self.enterContext(patch('urp.URP_query._request', side_effect=self.request))
        self.enterContext(patch('urp.query._response_text', side_effect=lambda html: html))
        self.lists = []
        self.available = list(self.courses)

    def request(self, method, url, *, data=None, **kwargs):
        if method == 'GET':
            self.assertEqual(kwargs['params']['oper'], 'listWj')
            self.lists.append(list(self.writes))
            rows = ''.join(
                f'<tr><td><img name="form#@{c["bpr"]}#@教师#@0#@课程#@{c["pgnr"]}"></td>'
                '<td>课程</td><td>教师</td><td>否</td></tr>'
                for c in self.available if c['bpr'] not in self.writes)
            return f'<table>{rows}</table>' if rows else '非教学评估时期'
        teacher = data['bpr']
        if data.get('oper') == 'wjShow':
            if teacher in self.writes:
                return '您没有可回答的问卷'
            if teacher == 'B' and self.expire_on_show:
                self.expire_on_show = False
                raise URPSessionExpiredError()
            return QUESTIONNAIRE
        self.writes.append(teacher)
        if teacher == 'B' and self.submit_error:
            raise self.submit_error
        return '评估成功'

    def post(self):
        return self.app.test_client().post('/api/evaluation', json={'courses': self.courses},
                                           headers={'X-Device-ID': 'test'})

    def submit(self):
        return self.post().get_json()

    def test_resume_after_expiry_only_submits_remaining_questionnaire(self):
        result = self.submit()
        self.assertTrue(result['success'], result)
        self.assertEqual(self.lists, [[], ['A']])
        self.assertEqual(self.writes, ['A', 'B'])
        self.assertEqual(result['message'], '成功评价 2 门课程')

    def test_changed_teacher_questionnaire_is_not_submitted(self):
        def changed(*args, **kwargs):
            try:
                return self.request(*args, **kwargs)
            except URPSessionExpiredError:
                self.available = [dict(self.courses[1], pgnr='other')]
                raise
        self.transport.side_effect = changed
        result = self.submit()
        self.assertFalse(result['success'])
        self.assertEqual(result['completed'], 1)
        self.assertEqual(self.writes, ['A'])

    def test_relogin_failure_preserves_partial_result(self):
        self.login.side_effect = [(True, {}), (False, {'retryable': True, 'message': '教务暂不可用'})]
        result = self.submit()
        self.assertFalse(result['success'])
        self.assertTrue(result['retryable'])
        self.assertIn('已完成 1/2', result['message'])
        self.assertIn('教务暂不可用', result['message'])

    def test_ambiguous_write_never_replays(self):
        for error in [requests.Timeout(), URPSessionExpiredError()]:
            with self.subTest(error=type(error).__name__), \
                    patch.object(course_write_guard, 'STATE_DIR', self.directory / type(error).__name__):
                self.expire_on_show = False
                self.writes.clear()
                self.lists.clear()
                self.submit_error = error
                result = self.submit()
                self.assertFalse(result['success'])
                self.assertIn('无法确认', result['message'])
                self.assertEqual(result['completed'], 1)
                self.assertEqual(self.writes, ['A', 'B'])
                self.assertEqual(self.lists, [[]])

    def test_changed_list_before_first_write_is_rejected(self):
        self.available = self.courses[1:]
        self.assertFalse(self.submit()['success'])
        self.assertEqual(self.writes, [])

    def test_changed_binding_stops_before_each_write_without_claiming_the_question(self):
        self.expire_on_show = False
        self.binding.side_effect = [True, False]
        result = self.submit()
        self.assertFalse(result['success'])
        self.assertIn('账号已切换', result['message'])
        self.assertEqual(result['completed'], 1)
        self.assertEqual(self.writes, ['A'])
        self.binding.side_effect = None
        self.courses = self.courses[1:]
        self.assertTrue(self.submit()['success'])
        self.assertEqual(self.writes, ['A', 'B'])

    def test_unverified_temporary_login_cannot_be_verified_by_stale_page(self):
        self.login.return_value = (False, {'probe_uncertain':True})
        with patch('auth.get_user_by_device', return_value={
                'username':'student', 'password':'', 'temporary':True}), \
                patch('auth.mark_login_verified') as verify:
            resp = self.app.test_client().get('/api/unevaluated_courses', headers={
                'X-Device-ID':'test', 'X-Academic-Account':'other'})
            self.assertEqual(resp.status_code, 409)
            verify.assert_not_called()

    def test_same_pending_question_blocks_after_success_or_unknown_then_expires(self):
        self.expire_on_show = False
        self.courses = self.available = self.courses[1:]
        for error in (None, requests.Timeout()):
            with self.subTest(error=type(error).__name__), \
                    patch.object(course_write_guard, 'STATE_DIR', self.directory / type(error).__name__), \
                    patch('services.evaluation_guard.time.time', return_value=100) as clock:
                self.writes.clear()
                self.submit_error = error
                self.assertEqual(self.submit()['success'], error is None)
                self.assertEqual(self.writes, ['B'])
                self.writes.clear()  # 上游暂未同步，仍返回相同的待评列表和问卷。
                self.submit_error = None
                clock.return_value = 159
                replay = self.submit()
                self.assertFalse(replay['success'])
                self.assertIn('请', replay['message'])
                self.assertEqual(self.writes, [])
                clock.return_value = 161
                self.assertTrue(self.submit()['success'])
                self.assertEqual(self.writes, ['B'])

    def test_receipt_is_private_and_visible_across_processes_before_and_after_write(self):
        self.courses = self.available = [dict(self.courses[0], bpr='private-teacher')]

        def verify_receipt(*args, **kwargs):
            if kwargs.get('data') and not kwargs['data'].get('oper'):
                from services.evaluation_guard import EvaluationReceipts
                current = EvaluationReceipts('student')
                self.assertIn('尚未确认', current.check(('form', 'private-teacher', 'item')))
            return self.request(*args, **kwargs)

        self.transport.side_effect = verify_receipt
        self.assertTrue(self.submit()['success'])
        receipt, = self.directory.glob('evaluation-*.json')
        for text in ('private-teacher', 'student', 'form', 'item'):
            self.assertNotIn(text, receipt.name + receipt.read_text())
        subprocess.run([sys.executable, '-B', '-c', """
from pathlib import Path
import sys
from services import course_write_guard as guard
from services.evaluation_guard import EvaluationReceipts
guard.STATE_DIR = Path(sys.argv[1])
with guard.evaluation_lock('student'):
    receipts = EvaluationReceipts('student')
    assert '已提交' in receipts.check(('form', 'private-teacher', 'item'))
    assert not receipts.check(('form', 'another-teacher', 'item'))
with guard.evaluation_lock('another'):
    assert not EvaluationReceipts('another').check(('form', 'private-teacher', 'item'))
""", str(self.directory)], check=True, timeout=10)

    def test_unwritable_receipt_blocks_post_and_releases_the_lock(self):
        self.expire_on_show = False
        with patch.object(course_write_guard, '_save', side_effect=OSError('disk full')):
            self.assertFalse(self.submit()['success'])
        self.assertEqual(self.writes, [])
        self.assertTrue(self.submit()['success'])

    def test_stale_tab_cannot_read_or_submit_another_accounts_identical_courses(self):
        for expected in ('other', ''):
            with self.subTest(expected=expected):
                headers = {'X-Device-ID':'test', 'X-Academic-Account':expected}
                client = self.app.test_client()
                write = client.post('/api/evaluation', json={'courses':self.courses}, headers=headers)
                self.assertEqual(write.status_code, 409)
                self.assertFalse(write.get_json()['success'])
                read = client.get('/api/unevaluated_courses', headers=headers)
                self.assertEqual(read.status_code, 409)
                self.assertFalse(read.get_json()['success'])
                self.transport.assert_not_called()
        with patch('auth.get_user_by_device', return_value={'username':'ab+c', 'password':''}):
            read = self.app.test_client().get('/api/unevaluated_courses', headers={
                'X-Device-ID':'test', 'X-Academic-Account':'ab%2Bc'})
            self.assertTrue(read.get_json()['success'])

    def test_empty_identifiers_are_not_valid_questionnaires(self):
        for field in ('wjbm', 'bpr', 'pgnr'):
            with self.subTest(field=field):
                self.courses = [dict(self.available[0], **{field: ' '})]
                self.assertFalse(self.submit()['success'])
                self.assertEqual(self.writes, [])
                self.transport.assert_not_called()

    def test_overlapping_batches_and_late_replay_only_write_once(self):
        self.courses = self.available = self.courses[:1]
        entered, release = Event(), Event()

        def hold_first(*args, **kwargs):
            if kwargs.get('data', {}).get('oper') == 'wjShow' and not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(5))
            return self.request(*args, **kwargs)

        self.transport.side_effect = hold_first
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.submit)
            try:
                self.assertTrue(entered.wait(3))
                conflict = self.post()
                self.assertEqual(conflict.status_code, 409)
                self.assertFalse(conflict.get_json()['success'])
                self.login.assert_called_once()
            finally:
                release.set()
            self.assertTrue(first.result()['success'])
        self.assertFalse(self.submit()['success'])
        self.assertEqual(self.writes, ['A'])

    def test_login_and_relogin_share_the_same_cross_process_lock(self):
        def check_lock(*args, **kwargs):
            subprocess.run([sys.executable, '-B', '-c', """
from pathlib import Path
import sys
from services import course_write_guard as guard
guard.STATE_DIR = Path(sys.argv[1])
with guard.evaluation_lock('other'):
    try:
        with guard.evaluation_lock('student'):
            raise AssertionError('second worker acquired a busy evaluation lock')
    except guard.CourseSelectionInProgressError:
        pass
""", str(self.directory)], check=True, timeout=10)
            return True, {}
        self.login.side_effect = check_lock
        self.assertTrue(self.submit()['success'])
        self.assertEqual(self.login.call_count, 2)

    def test_duplicate_input_is_rejected_before_writing(self):
        self.courses[1] = self.courses[0]
        self.assertFalse(self.submit()['success'])
        self.assertEqual(self.writes, [])

    def test_membership_and_login_required_before_any_write(self):
        error = {'success': False, 'message': '会员已过期', 'require_member': 'basic'}
        with patch('auth._check_member_access', return_value=(False, error)):
            self.assertEqual(self.submit(), error)
            self.login.assert_not_called()
        self.login.return_value = (False, {})
        self.assertFalse(self.submit()['success'])
        self.assertEqual(self.writes, [])

    def test_temporary_session_expiry_reports_progress_without_relogin(self):
        with patch('auth.get_user_by_device', return_value={
                'username': 'student', 'password': '', 'temporary': True}):
            result = self.submit()
        self.assertFalse(result['success'])
        self.assertIn('已完成 1/2', result['message'])
        self.login.assert_called_once()
        self.assertEqual(self.writes, ['A'])

    def test_uncertain_temporary_login_is_not_verified_by_failed_submission(self):
        self.login.return_value = (False, {'probe_uncertain': True})
        self.submit_error = URPSessionExpiredError()
        self.expire_on_show = False
        with patch('auth.get_user_by_device', return_value={
                'username': 'student', 'password': '', 'temporary': True}), \
                patch('auth.mark_login_verified') as verify:
            result = self.submit()
            self.assertFalse(result['success'])
            self.assertEqual(result['completed'], 1)
            verify.assert_not_called()
