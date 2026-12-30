"""选退课写入保护，全部使用模拟教务响应和临时目录。"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from services import urp_service as service
from urp.login import URPSessionExpiredError


class CourseWriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.enterContext(patch('services.course_write_guard.STATE_DIR', self.directory))
        self.version = self.enterContext(patch.object(service, 'user_cookie_version', return_value='v1'))
        self.route = self.enterContext(patch.object(service, 'get_current_urp_url', return_value='https://a.test/'))
        self.query = self.enterContext(patch('urp.URP_query')).return_value
        self.query.course_selection_submit.return_value = {'selected_ok': True, 'overview': {'courses': []}}
        self.query.course_selection_drop.return_value = {'dropped_ok': True}

    def child(self, mode):
        subprocess.run([sys.executable, '-c', """
import sys
from pathlib import Path
from unittest.mock import patch
from services import course_write_guard, urp_service as s
course_write_guard.STATE_DIR = Path(sys.argv[1])
with patch.object(s, 'get_current_urp_url', return_value='https://b.test/'), patch('urp.URP_query') as q:
    if sys.argv[2] == 'busy':
        try:
            s.drop_course_selection_course('student', course_id='aa')
        except s.CourseSelectionInProgressError:
            pass
        else:
            raise AssertionError('concurrent drop allowed')
    else:
        assert s.submit_course_selection_courses('student', ['aa'], request_id='id')['selected_ok']
    q.assert_not_called()
""", str(self.directory), mode], check=True, timeout=10)

    def test_process_lock_and_replay(self):
        def submit(*args, **kwargs):
            self.child('busy')
            return {'selected_ok': True}
        self.query.course_selection_submit.side_effect = submit
        service.submit_course_selection_courses('student', ['aa'], request_id='id')
        self.child('replay')

    def test_route_session_and_payload(self):
        result = service.submit_course_selection_courses('student', ['aa'], request_id='id')
        self.assertEqual(service.submit_course_selection_courses('student', ['aa'], request_id='id'), result)
        self.route.return_value = 'https://b.test/'
        with patch.object(service, 'current_temporary_session', return_value={'session_id': 'other'}):
            replay = service.submit_course_selection_courses('student', ['aa'], request_id='id')
            self.assertTrue(replay['selected_ok'])
            self.assertNotIn('overview', replay)
            with self.assertRaises(service.CourseSelectionInProgressError):
                service.submit_course_selection_courses('student', ['bb'], request_id='id')
        self.assertEqual(self.query.course_selection_submit.call_count, 1)
        self.assertTrue(result['selected_ok'])

    def test_relogin_and_missing_cookie_never_return_previous_drop_links(self):
        self.query.course_selection_drop.return_value = {'dropped_ok': True, 'selected': {'sections': []}}
        def drop():
            return service.drop_course_selection_course('student', course_id='aa', request_id='same')
        self.assertIn('selected', drop())
        self.assertIn('selected', drop())
        for version in ('v2', ''):
            self.version.return_value = version
            self.assertNotIn('selected', drop())
        self.query.course_selection_drop.assert_called_once()

    def test_no_id_still_serializes_only_same_account(self):
        def submit(*args, **kwargs):
            self.route.return_value = 'https://b.test/'
            with self.assertRaises(service.CourseSelectionInProgressError):
                service.drop_course_selection_course('student', course_id='aa')
            return service.drop_course_selection_course('other', course_id='aa')
        self.query.course_selection_submit.side_effect = submit
        self.assertTrue(service.submit_course_selection_courses('student', ['aa'])['dropped_ok'])

    def test_drop_replay_expires(self):
        with patch('services.course_write_guard.time.time', return_value=100):
            for _ in range(2):
                service.drop_course_selection_course('student', course_id='aa', request_id='id')
            self.query.course_selection_drop.assert_called_once()
        service.drop_course_selection_course('student', course_id='aa', request_id='id')
        self.assertEqual(self.query.course_selection_drop.call_count, 2)

    def test_expired_read_can_retry_but_ambiguous_write_cannot(self):
        from urp.course_selection import submit_course_selection
        query = Mock(url='https://a.test/')
        self.query.course_selection_submit.side_effect = lambda ids, **kw: submit_course_selection(query, ids, **kw)
        with patch('urp.course_selection.fetch_course_selection_overview', side_effect=[
                URPSessionExpiredError(), {'available': True, 'submit': {}, 'active_tab_href': ''}]), \
                patch('urp.course_selection._post_gbk_form', side_effect=URPSessionExpiredError()) as write:
            for error in (URPSessionExpiredError, ValueError, service.CourseSelectionInProgressError):
                with self.assertRaises(error):
                    service.submit_course_selection_courses('student', ['aa'], request_id='id')
            write.assert_called_once()

    def test_expired_drop_is_not_automatically_replayed(self):
        from urp.course_selection import drop_selected_course
        query = Mock(url='https://a.test/', account='student')
        query._request.side_effect = URPSessionExpiredError()
        course = {'drop_href': 'xkAction.do', 'course_id': 'aa', 'droppable': True, 'kc_id': 'aa'}
        before = {'sections': [{'title': '选中课程', 'courses': [course]}]}
        with patch('urp.course_selection.fetch_selected_courses', return_value=before):
            with self.assertRaisesRegex(ValueError, '退课结果尚未确认'):
                drop_selected_course(query, course_id='aa')
            query._request.assert_called_once()

    def test_missing_or_rotating_cookie_during_write_skips_full_cache(self):
        for initial, final in [('', ''), ('old', 'new')]:
            with self.subTest(initial=initial):
                self.version.return_value = initial
                def submit(*args, **kwargs):
                    self.version.return_value = final
                    return {'selected_ok': True, 'overview': {'courses': []}}
                self.query.course_selection_submit.side_effect = submit
                request_id = 'rotate-' + initial
                service.submit_course_selection_courses('student', ['aa'], request_id=request_id)
                self.version.return_value = initial
                replay = service.submit_course_selection_courses('student', ['aa'], request_id=request_id)
                self.assertNotIn('overview', replay)
                self.assertTrue(replay['selected_ok'])
        self.assertEqual(self.query.course_selection_submit.call_count, 2)

    def test_interrupted_slow_write_blocks_new_ids_and_no_id_until_verified(self):
        def submit(request_id=''):
            return service.submit_course_selection_courses('student', ['aa'], request_id=request_id)

        def interrupted(*args, **kwargs):
            clock.return_value += 90
            raise SystemExit

        self.query.course_selection_submit.side_effect = interrupted
        with patch('services.course_write_guard.time.time', return_value=100.0) as clock:
            with self.assertRaises(SystemExit):
                submit('first')
            clock.return_value += .1
            for key in ('first', 'second', ''):
                with self.assertRaises(service.CourseSelectionInProgressError):
                    submit(key)
            self.query.course_selection_selected.return_value = {'verified': False, 'sections': []}
            with self.assertRaises(ValueError):
                service.get_selected_courses_readonly('student')
            with self.assertRaises(service.CourseSelectionInProgressError):
                submit('third')
            self.query.course_selection_submit.assert_called_once()
            self.query.course_selection_selected.return_value = {'verified': True, 'sections': [{'courses': []}]}
            service.get_selected_courses_readonly('student')
            self.query.course_selection_submit.side_effect = None
            with self.assertRaises(service.CourseSelectionInProgressError):
                submit('first')
            self.assertTrue(submit('after-check')['selected_ok'])

    def test_timeout_with_no_request_id_is_protected_across_sessions(self):
        import requests

        def timeout(*, record_group, **options):
            record_group('志愿课程')
            records = json.loads(next(self.directory.glob('*.json')).read_text())
            self.assertNotIn('志愿课程', str(records))
            raise requests.Timeout()

        self.query.course_selection_drop.side_effect = timeout
        with self.assertRaises(requests.Timeout):
            service.drop_course_selection_course('student', course_id='aa')
        self.route.return_value = 'https://b.test/'
        self.query.course_selection_selected.return_value = {
            'verified': True, 'sections': [{'title': '选中课程', 'courses': []}]}
        with self.assertRaises(service.CourseSelectionInProgressError):
            service.get_selected_courses_readonly('student')
        self.child('busy')
        with self.assertRaises(service.CourseSelectionInProgressError):
            service.drop_course_selection_course('student', course_id='aa', request_id='fresh')
        self.query.course_selection_drop.assert_called_once()

    def test_unverified_response_blocks_further_writes(self):
        self.query.course_selection_drop.return_value = {'dropped_ok': False, 'needs_verification': True}
        service.drop_course_selection_course('student', course_id='aa', request_id='drop')
        with self.assertRaises(service.CourseSelectionInProgressError):
            service.drop_course_selection_course('student', course_id='aa', request_id='other')
        self.query.course_selection_drop.assert_called_once()

    def test_invalid_input_does_not_block_corrected_request(self):
        self.query.course_selection_submit.side_effect = [ValueError('bad input'), {'selected_ok': True}]
        with self.assertRaises(ValueError):
            service.submit_course_selection_courses('student', [], request_id='bad')
        self.assertTrue(service.submit_course_selection_courses('student', ['aa'], request_id='good')['selected_ok'])

    def test_old_request_never_replaces_newer_selected_list(self):
        self.query.course_selection_drop.side_effect = [
            {'dropped_ok': True, 'selected': {'total_count': n}} for n in (1, 0)]
        def drop(name):
            return service.drop_course_selection_course('student', course_id=name, request_id=name)
        self.assertEqual(drop('aa')['selected']['total_count'], 1)
        self.assertEqual(drop('bb')['selected']['total_count'], 0)
        old = drop('aa')
        self.assertTrue(old['dropped_ok'])
        self.assertNotIn('selected', old)
        self.assertEqual(self.query.course_selection_drop.call_count, 2)
