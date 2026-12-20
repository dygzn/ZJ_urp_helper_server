"""成绩异常页面校验、自动重登重试、跨进程同步、历史快照降级与脱敏日志回归。

全部在本地临时目录与离线 Transport 下执行，禁止访问外网。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from flask import Flask, g

from routes.data_routes import data_bp
from routes.wechat_routes import wechat_bp
from services import grade_cache, grade_recovery, urp_routing_store, urp_service
from urp import session_store
from urp.login import LOGIN_CREDENTIALS_ERROR, URPSessionExpiredError, VPN_BASE_URL
from urp.query import GradeEvaluationRequiredError, GradePageError, URP_query

DIRECT = [f'http://192.168.16.207:{port}/' for port in range(9001, 9005)]
VPN = f'{VPN_BASE_URL}/7b68f983/'
SEMESTER = '2026-2027学年第一学期'
SUMMARY_HTML = (
    f'<a name="{SEMESTER}"></a>'
    '<table class="displayTag" id="user">'
    '<tr><td>1</td><td>c1</td><td>高等数学</td><td>必修</td><td>4.0</td><td>64</td><td>考试</td><td>92</td></tr>'
    '</table>'
)
FAILED_EMPTY_HTML = '<html><body>无不及格记录</body></html>'
GPA_HTML = (
    '<input style="width: 60px;" value="3.85">'
    '<input style="width: 60px;" value="3.90">'
    '<input style="width: 60px;" value="3.88">'
    '<table class="displayTag">'
    '<tr><th>学年学期</th><th>学分绩点</th><th>学位绩点</th><th>加权学分学位绩点</th></tr>'
    f'<tr><td>{SEMESTER}</td><td>3.85</td><td>3.90</td><td>3.88</td></tr>'
    '</table>'
)
EVAL_BLOCK_HTML = '<td class="errorTop"><strong>没有完成评估,不能查看成绩信息!</strong></td>'


def make_response(html, *, status=200, url=DIRECT[0] + 'gradeLnAllAction.do'):
    resp = requests.Response()
    resp.status_code = status
    resp.url = url
    resp.encoding = 'utf-8'
    resp._content = html.encode('utf-8')
    return resp


class GradeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(session_store, 'USER_DATA_DIR', self.root / 'users'))
        self.enterContext(patch.dict(os.environ, {'URP_ROUTING_DB_PATH': str(self.root / 'routing.db')}))
        self.enterContext(patch.object(
            grade_cache, 'user_data_file',
            side_effect=lambda username, filename: str(self.root / 'users' / username / filename),
        ))
        self.config = {
            'grades_require_member': False,
            'urp_routing': {
                'mode': 'direct',
                'direct_urls': [{'url': url, 'enabled': True} for url in DIRECT],
                'vpn_url': VPN,
            },
        }
        self.enterContext(patch('services.config_service.get_config', return_value=self.config))
        self.enterContext(patch('auth.get_config', return_value=self.config))
        self.enterContext(patch('services.wechat_access.config_service.get_config', return_value=self.config))

        self.user = {'username': '2415108118', 'password': 'secret-password-do-not-log'}
        self.enterContext(patch('auth.get_user_by_device', return_value=self.user))
        self.enterContext(patch('auth.get_wechat_request_session', return_value={'openid': 'test-openid'}))
        self.enterContext(patch('services.wechat_access.get_account', return_value=self.user))

        urp_service._login_cache.clear()
        urp_service._login_failures.clear()
        urp_service._login_locks.clear()
        self.addCleanup(urp_service._login_cache.clear)
        self.addCleanup(urp_service._login_failures.clear)

        self.app = Flask(__name__)
        self.app.register_blueprint(data_bp)
        self.app.register_blueprint(wechat_bp)
        self.client = self.app.test_client()
        self.headers = {'X-Device-ID': 'recovery-test-device'}

    def _seed_valid_login(self, url=DIRECT[0], cookie='stale-cookie-val'):
        session_store.save_user_cookies(self.user['username'], url, {'JSESSIONID': cookie})
        urp_routing_store.remember_affinity(self.user['username'], url, time.time())
        urp_service.mark_login_verified(self.user['username'], url)

    def test_abnormal_200_pages_classify_page_types_and_login_redirects(self):
        cases = [
            ('', 'empty_body', False),
            ('   \n\t  ', 'empty_body', False),
            ('<form name="loginForm" action="loginAction.do"><input type="password"></form>', 'login_form', True),
            ('<input type="password"><table class="displayTag"></table>', 'login_form', True),
            ('<script>top.location.href="/loginAction.do";</script>', 'login_redirect', True),
            ('<meta http-equiv="refresh" content="0;url=/index.jsp">', 'login_redirect', True),
            ('<p>会话已超时，请您重新登录</p>', 'session_expired_notice', True),
            ('<td class="errorTop"><strong><font color="#990000">请您登录后再使用</font></strong></td>', 'session_expired_notice', True),
            ('<script>location.href="/other.do";</script>', 'redirect_page', False),
            ('<td class="errorTop">系统异常，请稍后再试</td>', 'error_top', False),
            ('<html><body><p>系统繁忙</p></body></html>', 'missing_semesters', False),
        ]
        for html, expected_type, expected_expired in cases:
            with self.subTest(expected_type=expected_type, html=html[:40]):
                query = URP_query(DIRECT[0], self.user['username'])
                with query.x, patch.object(query, '_request', return_value=make_response(html)):
                    with self.assertRaises(GradePageError) as ctx:
                        query.get_semesters()
                self.assertEqual(ctx.exception.page_type, expected_type)
                self.assertEqual(ctx.exception.session_expired, expected_expired)
                self.assertEqual(ctx.exception.body_bytes, len(html.encode('utf-8')))

    def test_cached_login_abnormal_page_triggers_relogin_retry_and_recovers(self):
        self._seed_valid_login(DIRECT[0], 'expired-cookie-secret')
        login_calls = 0

        class FakeLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.account = account
                self.x = requests.Session()
                self.login_check_uncertain = False

            def is_logined(self):
                return False

            def login(self):
                nonlocal login_calls
                login_calls += 1
                session_store.save_user_cookies(self.account, self.url, {'JSESSIONID': 'fresh-cookie-val'})
                return True, '登录成功', {'JSESSIONID': 'fresh-cookie-val'}

        responses = [
            make_response('<html><body>unexpected tiny error</body></html>'),
            make_response(SUMMARY_HTML),
            make_response(FAILED_EMPTY_HTML),
        ]
        with patch('urp.URP_login', FakeLogin), \
             patch('requests.sessions.Session.request', side_effect=responses) as transport, \
             self.assertLogs(grade_recovery.__name__, level='INFO') as logs:
            res = self.client.get('/api/grades/latest_summary', headers=self.headers)

        payload = res.get_json()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get('Cache-Control'), 'no-store')
        self.assertTrue(payload['success'])
        self.assertNotIn('stale', payload)
        self.assertEqual(payload['semester'], SEMESTER)
        self.assertEqual(payload['passed'][0]['course'], '高等数学')
        self.assertEqual(login_calls, 1)
        self.assertEqual(transport.call_count, 3)

        joined = '\n'.join(logs.output)
        self.assertIn('grades_anomaly', joined)
        self.assertIn('page_type=missing_semesters', joined)
        self.assertIn('route=direct:9001#', joined)
        self.assertIn('elapsed_ms=', joined)
        self.assertIn('grades_recovered', joined)
        self.assertIn('relogged=True', joined)
        # 脱敏核验：绝不能泄露学号、密码、Cookie、内网 IP 或 HTML 原文
        for secret in (
            self.user['username'], self.user['password'], 'expired-cookie-secret',
            'fresh-cookie-val', '192.168.16.207', 'unexpected tiny error',
        ):
            self.assertNotIn(secret, joined)

    def test_confirmed_login_form_skips_probe_and_relogs_in_once(self):
        self._seed_valid_login(DIRECT[0], 'old-cookie')
        is_logined_calls = 0
        login_calls = 0

        class FakeLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.account = account
                self.x = requests.Session()

            def is_logined(self):
                nonlocal is_logined_calls
                is_logined_calls += 1
                return True  # 即使 top.jsp 误判有效，明确登录页仍应触发重登。

            def login(self):
                nonlocal login_calls
                login_calls += 1
                session_store.save_user_cookies(self.account, self.url, {'JSESSIONID': 'fresh-after-form'})
                return True, '登录成功', {'JSESSIONID': 'fresh-after-form'}

        responses = [
            make_response('<input type="password"><p>请登录</p>'),
            make_response(GPA_HTML),
        ]
        with patch('urp.URP_login', FakeLogin), \
             patch('requests.sessions.Session.request', side_effect=responses):
            payload = self.client.get('/api/grades/gpa', headers=self.headers).get_json()

        self.assertTrue(payload['success'])
        self.assertEqual(payload['gpa']['学分绩点'], '3.85')
        self.assertEqual(is_logined_calls, 0)
        self.assertEqual(login_calls, 1)

    def test_persistent_anomaly_falls_back_to_saved_snapshot_and_retries_at_most_once(self):
        self._seed_valid_login(DIRECT[0], 'valid-cookie')
        with patch('requests.sessions.Session.request', return_value=make_response(GPA_HTML)):
            live = self.client.get('/api/grades/gpa', headers=self.headers).get_json()
        self.assertTrue(live['success'])
        self.assertNotIn('stale', live)

        class StillValidLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.account = account
                self.x = requests.Session()

            def is_logined(self):
                return True

        with patch('urp.URP_login', StillValidLogin), \
             patch('requests.sessions.Session.request', return_value=make_response('')) as transport, \
             self.assertLogs(grade_recovery.__name__, level='WARNING') as logs:
            res = self.client.get('/api/grades/gpa', headers=self.headers)

        fallback = res.get_json()
        self.assertEqual(res.headers.get('Cache-Control'), 'no-store')
        self.assertTrue(fallback['success'])
        self.assertTrue(fallback['stale'])
        self.assertEqual(fallback['gpa']['学分绩点'], '3.85')
        self.assertEqual(datetime.fromisoformat(fallback['cached_at']).utcoffset(), timedelta(hours=8))
        self.assertEqual(transport.call_count, 2)
        joined = '\n'.join(logs.output)
        self.assertIn('page_type=empty_body', joined)
        self.assertIn('body_bytes=0', joined)
        self.assertIn('fallback=snapshot', joined)

    def test_login_outage_serves_saved_snapshot_but_wrong_credentials_never_do(self):
        self._seed_valid_login(DIRECT[0], 'valid-cookie')
        with patch('requests.sessions.Session.request', return_value=make_response(GPA_HTML)):
            self.assertTrue(self.client.get('/api/grades/gpa', headers=self.headers).get_json()['success'])

        # 教务线路暂时不可用（retryable=True）：允许展示带时间戳的历史快照。
        with patch('auth.check_login_status', return_value=(False, {'retryable': True, 'message': '当前没有可用的教务线路，请稍后重试。'})):
            outage = self.client.get('/api/grades/gpa', headers=self.headers).get_json()
        self.assertTrue(outage['success'])
        self.assertTrue(outage['stale'])
        self.assertEqual(outage['gpa']['学分绩点'], '3.85')

        # 密码错误（retryable=False）：禁止回退历史快照，必须提示重新登录。
        with patch('auth.check_login_status', return_value=(False, {'retryable': False, 'message': LOGIN_CREDENTIALS_ERROR})):
            rejected = self.client.get('/api/grades/gpa', headers=self.headers).get_json()
        self.assertFalse(rejected['success'])
        self.assertNotIn('gpa', rejected)
        self.assertEqual(rejected['message'], LOGIN_CREDENTIALS_ERROR)

    def test_evaluation_required_and_closed_current_semester_never_use_snapshot(self):
        self._seed_valid_login(DIRECT[0], 'valid-cookie')
        current_html = (
            '<table class="displayTag">'
            '<tr><td>1</td><td>c1</td><td>物理</td><td>必修</td><td>3</td><td>48</td><td>考试</td><td>88</td></tr>'
            '</table>'
        )
        with patch('requests.sessions.Session.request', return_value=make_response(current_html)):
            first = self.client.get('/api/grades/current', headers=self.headers).get_json()
        self.assertTrue(first['success'])

        with patch('requests.sessions.Session.request', return_value=make_response(EVAL_BLOCK_HTML)) as transport:
            blocked = self.client.get('/api/grades/current', headers=self.headers).get_json()
        self.assertFalse(blocked['success'])
        self.assertEqual(blocked['code'], 'EVALUATION_REQUIRED')
        self.assertNotIn('grades', blocked)
        transport.assert_called_once()

        for closed_html in (
            '<td class="errorTop">查询未开放</td>',
            '<td class="errorTop"><strong><font color="#990000">本学期成绩查询开关已关闭！</font></strong></td>',
        ):
            with self.subTest(closed_html=closed_html), \
                 patch('requests.sessions.Session.request', return_value=make_response(closed_html)) as transport:
                closed = self.client.get('/api/grades/current', headers=self.headers).get_json()
            self.assertFalse(closed['success'])
            self.assertIn('未打开', closed['message'])
            self.assertNotIn('grades', closed)
            transport.assert_called_once()

    def test_healthy_login_probe_does_not_pin_a_failing_grade_route(self):
        self._seed_valid_login(DIRECT[0], 'old-route')
        calls = []

        class Login:
            def __init__(self, url, account, *args, **kwargs):
                self.url, self.account = url, account
                self.x = requests.Session()

            def is_logined(self):
                return self.url == DIRECT[0]

            def login(self):
                session_store.save_user_cookies(self.account, self.url, {'JSESSIONID': 'alternate'})
                return True, 'ok', {'JSESSIONID': 'alternate'}

        def transport(session, method, url, **kwargs):
            calls.append(url)
            if url.startswith(DIRECT[0]):
                return make_response('busy', status=503, url=url)
            self.assertEqual(session.cookies.get('JSESSIONID'), 'alternate')
            return make_response(GPA_HTML, url=url)

        with patch('urp.URP_login', Login), patch('requests.sessions.Session.request', autospec=True, side_effect=transport):
            result = self.client.get('/api/grades/gpa', headers=self.headers).get_json()
        self.assertTrue(result['success'])
        self.assertNotIn('stale', result)
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[1].startswith(DIRECT[0]))
        self.assertTrue(session_store.user_cookie_exists(self.user['username'], DIRECT[0]))

    def test_late_login_page_from_old_query_does_not_invalidate_new_cookie(self):
        self._seed_valid_login(cookie='old')
        username, url = self.user['username'], DIRECT[0]
        old = URP_query(url, username)
        self._seed_valid_login(cookie='new')
        login = make_response('<form name="loginForm" action="loginAction.do"></form>')
        with old.x, self.assertRaises(URPSessionExpiredError):
            old._check_login_response(login)
        urp_service._login_cache.clear()
        self.assertTrue(urp_service._has_fresh_login_cache(username, url, time.time()))

    def test_transport_failure_switches_to_another_direct_route_on_retry(self):
        self._seed_valid_login(DIRECT[0], 'cookie-9001')
        chosen_login_urls = []

        class SwitchLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.account = account
                self.x = requests.Session()
                self.login_check_uncertain = False

            def is_logined(self):
                return False

            def login(self):
                chosen_login_urls.append(self.url)
                session_store.save_user_cookies(self.account, self.url, {'JSESSIONID': 'cookie-other'})
                return True, '登录成功', {'JSESSIONID': 'cookie-other'}

        def transport(session, method, url, **kwargs):
            if url.startswith(DIRECT[0]):
                return make_response('<html>503</html>', status=503, url=url)
            return make_response(GPA_HTML, status=200, url=url)

        with patch('urp.URP_login', SwitchLogin), \
             patch('requests.sessions.Session.request', autospec=True, side_effect=transport):
            payload = self.client.get('/api/grades/gpa', headers=self.headers).get_json()

        self.assertTrue(payload['success'])
        self.assertEqual(len(chosen_login_urls), 1)
        self.assertNotEqual(chosen_login_urls[0], DIRECT[0])

    def test_cross_process_invalidation_and_late_stale_failure_do_not_clobber_new_cookie(self):
        url = DIRECT[0]
        username = self.user['username']
        session_store.save_user_cookies(username, url, {'JSESSIONID': 'v1'})
        v1 = session_store.user_cookie_version(username, url)
        urp_service.mark_login_verified(username, url)

        # 模拟进程 B：进程内缓存为空，应直接复用磁盘共享的已验证状态。
        urp_service._login_cache.clear()
        self.assertTrue(urp_service._has_fresh_login_cache(username, url, time.time()))

        # 模拟进程 A 发现 v1 异常并标废：进程 B 的内存缓存必须立即失效。
        urp_service.flag_grade_session(username, url, failed_version=v1)
        self.assertFalse(urp_service._has_fresh_login_cache(username, url, time.time()))

        # 进程 A 完成重登，写入 v2 并标记已验证。
        session_store.save_user_cookies(username, url, {'JSESSIONID': 'v2'})
        v2 = session_store.user_cookie_version(username, url)
        self.assertNotEqual(v1, v2)
        urp_service.mark_login_verified(username, url)

        # 进程 B 之前使用 v1 发出的并发请求迟到失败，调用 flag_grade_session(failed_version=v1) 不能误伤 v2。
        urp_service._login_cache.clear()
        urp_service.flag_grade_session(username, url, failed_version=v1)
        self.assertTrue(urp_service._has_fresh_login_cache(username, url, time.time()))

    def test_real_subprocess_flock_synchronizes_login_without_duplicate_relogin(self):
        if os.name != 'posix':
            self.skipTest('POSIX flock only')
        url = DIRECT[0]
        username = self.user['username']
        account_dir = self.root / 'users' / username
        account_dir.mkdir(parents=True)
        session_store.save_user_cookies(username, url, {'JSESSIONID': 'v1'})
        urp_service.flag_grade_session(username, url)

        ready_file = self.root / 'lock_ready'
        child_script = f"""
import fcntl, json, os, sys, time
from pathlib import Path
sys.path.insert(0, {os.getcwd()!r})
from urp import session_store
from services import urp_service
session_store.USER_DATA_DIR = Path({str(self.root / 'users')!r})
fd = os.open({str(account_dir)!r}, os.O_RDONLY | os.O_DIRECTORY)
fcntl.flock(fd, fcntl.LOCK_EX)
Path({str(ready_file)!r}).write_text('locked')
time.sleep(0.25)
session_store.save_user_cookies({username!r}, {url!r}, {{'JSESSIONID': 'v2-from-worker-a'}})
urp_service.mark_login_verified({username!r}, {url!r})
os.close(fd)
"""
        proc = subprocess.Popen([sys.executable, '-c', child_script])
        try:
            deadline = time.monotonic() + 5
            while not ready_file.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

            with patch('urp.URP_login', side_effect=AssertionError('子进程已重登，不应重复登录')):
                valid, details = urp_service.check_login_status(username, self.user['password'], url=url)
            self.assertTrue(valid)
            self.assertEqual(details.url, url)
        finally:
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)

    def test_login_cache_ttl_is_shortened_and_expires_after_ttl(self):
        self.assertLessEqual(urp_service.LOGIN_CACHE_TTL, 180)
        self.assertEqual(urp_service.LOGIN_SHORT_TTL, 30)
        url = DIRECT[0]
        username = self.user['username']
        session_store.save_user_cookies(username, url, {'JSESSIONID': 'ttl-cookie'})
        now = 1_700_000_000.0
        with patch('services.urp_service.time.time', return_value=now):
            urp_service.mark_login_verified(username, url)
        self.assertTrue(urp_service._has_fresh_login_cache(username, url, now + urp_service.LOGIN_CACHE_TTL - 1))
        self.assertFalse(urp_service._has_fresh_login_cache(username, url, now + urp_service.LOGIN_CACHE_TTL + 1))

    def test_latest_makeup_recovers_when_all_resit_sessions_fail_but_keeps_partial_success(self):
        self._seed_valid_login(DIRECT[0], 'makeup-v1')
        sessions_html = (
            '<select name="jxzxjh"><option value="2026-2027-1-1">2026秋</option></select>'
            '<script>new Array("2026秋学期补考-仙林","ks1","2026-2027-1-1");'
            'new Array("2026秋学期补考-高淳","ks2","2026-2027-1-1");</script>'
        )
        resit_ok_html = (
            '<table class="displayTag">'
            '<tr><td>1</td><td>c1</td><td>大学英语</td><td>必修</td><td>2</td><td>84</td></tr>'
            '</table>'
        )
        login_calls = 0

        class FakeLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.account = account
                self.x = requests.Session()

            def is_logined(self):
                return False

            def login(self):
                nonlocal login_calls
                login_calls += 1
                session_store.save_user_cookies(self.account, self.url, {'JSESSIONID': 'makeup-v2'})
                return True, '登录成功', {'JSESSIONID': 'makeup-v2'}

        # 第一次：场次列表成功，但两个补考场次都返回异常页 -> 触发重登重试 -> 第二次成功！
        outcomes = [
            make_response(sessions_html),
            make_response(''),
            make_response(''),
            make_response(sessions_html),
            make_response(resit_ok_html),
            make_response('<html><body>暂无成绩</body></html>'),
        ]
        with patch('urp.URP_login', FakeLogin), \
             patch('requests.sessions.Session.request', side_effect=outcomes):
            payload = self.client.get('/api/grades/latest_makeup', headers=self.headers).get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(login_calls, 1)
        self.assertEqual(payload['latest_published']['results'][0]['course'], '大学英语')

        # 单场次失败但同周期另一场次成功：保留已有结果并附带 errors，不丢弃数据。
        partial_outcomes = [
            make_response(sessions_html),
            make_response(resit_ok_html),
            make_response('<p>临时故障</p>'),
        ]
        with patch('requests.sessions.Session.request', side_effect=partial_outcomes):
            partial = self.client.get('/api/grades/latest_makeup', headers=self.headers).get_json()
        self.assertTrue(partial['success'])
        self.assertEqual(partial['latest_published']['results'][0]['course'], '大学英语')
        self.assertEqual(len(partial['errors']), 1)

    def test_vpn_route_logging_redacts_secret_path(self):
        self.config['urp_routing']['mode'] = 'vpn'
        self._seed_valid_login(VPN, 'vpn-user-cookie')
        with patch('urp.query.load_shared_vpn_cookies', return_value={'VSG_SESSIONID': 'vsg-secret'}), \
             patch('urp.query.start_vpn_keepalive'), \
             patch('auth.check_login_status', return_value=(True, urp_service._LoginDetails(url=VPN))), \
             patch('requests.sessions.Session.request', return_value=make_response('', url=VPN + 'gradeLnAllAction.do')), \
             self.assertLogs(grade_recovery.__name__, level='WARNING') as logs:
            res = self.client.get('/api/grades/gpa', headers=self.headers).get_json()
        self.assertFalse(res['success'])
        joined = '\n'.join(logs.output)
        self.assertIn('route=vpn#', joined)
        self.assertNotIn('7b68f983', joined)
        self.assertNotIn('223.112.21.198', joined)
        self.assertNotIn('vsg-secret', joined)

    def test_wechat_grades_recover_on_abnormal_page_and_never_return_stale_snapshot(self):
        self._seed_valid_login(DIRECT[0], 'wx-old')
        # 先写入网页端快照，确认微信接口持续失败时不会返回带 stale 标记的快照。
        grade_cache.save_grade_snapshot(
            self.user['username'], json.dumps(['gpa']),
            {'success': True, 'gpa': {'学分绩点': '3.50'}},
        )
        relogin_calls = 0

        class FakeLogin:
            def __init__(self, url, account, password, **kwargs):
                self.url = url
                self.account = account
                self.x = requests.Session()

            def is_logined(self):
                return False

            def login(self):
                nonlocal relogin_calls
                relogin_calls += 1
                session_store.save_user_cookies(self.account, self.url, {'JSESSIONID': 'wx-fresh'})
                return True, '登录成功', {'JSESSIONID': 'wx-fresh'}

        with patch('urp.URP_login', FakeLogin), \
             patch('requests.sessions.Session.request', side_effect=[make_response(''), make_response(GPA_HTML)]):
            res = self.client.get('/api/wechat/grades/gpa', headers={'Authorization': 'Bearer test'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()['gpa']['学分绩点'], '3.85')
        self.assertEqual(relogin_calls, 1)

        # 两次均失败时返回 502，不向小程序返回未适配的 stale 历史数据。
        with patch('urp.URP_login', FakeLogin), \
             patch('requests.sessions.Session.request', return_value=make_response('')):
            failed = self.client.get('/api/wechat/grades/gpa', headers={'Authorization': 'Bearer test'})
        self.assertEqual(failed.status_code, 502)
        self.assertFalse(failed.get_json()['success'])
        self.assertNotIn('stale', failed.get_json())


    def test_failed_grade_layout_can_be_unbalanced_but_data_tables_must_close(self):
        # 教务页面两层布局表未闭合，两个成绩表都完整，后一张有一条历史记录。
        header = '<tr>' + ''.join(f'<th>{h}</th>' for h in (
            '课程号', '课序号', '课程名', '英文课程名', '学分', '课程属性', '是否学位课', '成绩', '考试时间', '特殊原因'
        )) + '</tr>'
        row = '<tr><td>1</td><td>2</td><td>物理</td><td></td><td>3</td><td></td><td></td><td>55</td><td>20260101</td><td></td></tr>'
        start = '<table class="displayTag striped">' + header
        body = '<html><body><table><tr><td><table>' + start + '</table>' + start + row
        self._seed_valid_login()
        with patch('requests.sessions.Session.request', side_effect=[
            make_response(SUMMARY_HTML), make_response(body + '</table></body></html>'),
        ]) as transport:
            result = self.client.get('/api/grades/latest_summary', headers=self.headers).get_json()
        self.assertTrue(result['success'])
        self.assertNotIn('stale', result)
        self.assertEqual(len(result['passed']), 1)
        self.assertEqual(result['failed']['current'], [])
        self.assertEqual(result['failed']['past'][0]['course'], '物理')
        self.assertEqual(transport.call_count, 2)
        query = URP_query(DIRECT[0], self.user['username'])
        with query.x, patch.object(query, '_request', return_value=make_response(body + '</body></html>')):
            with self.assertRaises(GradePageError):
                query.score_failed()

    def test_truncated_term_retries_without_replacing_known_grades_with_empty(self):
        self._seed_valid_login()
        path = '/api/grades/latest_summary'
        truncated = make_response(f'<a name="{SEMESTER}"></a><table class="displayTag" id="user"><tr><td>1')
        with patch('auth.check_login_status', return_value=(True, {})), patch(
            'requests.sessions.Session.request',
            side_effect=[make_response(SUMMARY_HTML), make_response(FAILED_EMPTY_HTML), truncated, truncated],
        ) as transport:
            live = self.client.get(path, headers=self.headers).get_json()
            result = self.client.get(path, headers=self.headers).get_json()
        self.assertEqual(transport.call_count, 4)
        self.assertTrue(result['stale'])
        self.assertEqual(result['passed'], live['passed'])
        self.assertEqual(len(result['passed']), 1)

    def test_makeup_denial_does_not_become_partial_or_stale(self):
        self._seed_valid_login()
        sessions = make_response(
            '<select name="jxzxjh"><option value="2026-2027-1-1">秋</option></select>'
            '<script>new Array("2026秋学期补考","ks1","2026-2027-1-1");'
            'new Array("2026秋学期补考","ks2","2026-2027-1-1");</script>'
        )
        for denied in [make_response('<p>禁止访问</p>'), make_response('', status=403)]:
            with patch('requests.sessions.Session.request', side_effect=[
                sessions, make_response('<p>暂无成绩</p>'), denied,
            ]) as transport, patch.object(grade_recovery, 'load_grade_snapshot') as snapshot:
                result = self.client.get('/api/grades/latest_makeup', headers=self.headers).get_json()
                self.assertEqual(result['code'], 'GRADE_ACCESS_DENIED')
                self.assertEqual(transport.call_count, 3)
                snapshot.assert_not_called()

    def test_access_denial_is_final_for_both_clients_even_with_saved_grades(self):
        self._seed_valid_login()
        grade_cache.save_grade_snapshot(
            self.user['username'], json.dumps(['gpa']),
            {'success': True, 'gpa': {'学分绩点': '3.50'}},
        )
        for path, headers, expected in [
            ('/api/grades/gpa', self.headers, 200),
            ('/api/wechat/grades/gpa', {'Authorization': 'Bearer test'}, 403),
        ]:
            for html, status in [
                ('<td class="errorTop">您无成绩查询权限</td>', 200),
                ('<p>您没有查询成绩的权限</p>', 200),
                ('<script>alert("您无成绩查询权限");history.back()</script>', 200),
                ('<td class="errorTop">您没有成绩查询资格</td>', 200),
                ('<p>禁止访问</p>' + GPA_HTML, 200),
                ('<p>无权查看成绩</p><p>暂无成绩</p>', 200),
                ('', 403),
            ]:
                with (
                    self.subTest(path=path, html=html[:20], status=status),
                    patch('requests.sessions.Session.request', return_value=make_response(html, status=status)) as transport,
                    patch.object(grade_recovery, 'flag_grade_session') as flag,
                    patch.object(grade_recovery, 'load_grade_snapshot') as snapshot,
                ):
                    response = self.client.get(path, headers=headers)
                    data = response.get_json()
                    self.assertEqual(response.status_code, expected)
                    self.assertFalse(data['success'])
                    self.assertEqual(data['code'], 'GRADE_ACCESS_DENIED')
                    self.assertFalse(data['retryable'])
                    self.assertNotIn('stale', data)
                    self.assertNotIn('gpa', data)
                    transport.assert_called_once()
                    flag.assert_not_called()
                    snapshot.assert_not_called()


    def test_cookie_version_is_captured_by_the_actual_http_query(self):
        self._seed_valid_login(cookie='sent')
        username, url = self.user['username'], DIRECT[0]
        query = URP_query(url, username)
        self.addCleanup(query.x.close)
        sent = session_store.user_cookie_version(username, url)
        self._seed_valid_login(cookie='replacement')
        for status, exception in [(401, requests.HTTPError), (200, GradePageError)]:
            with patch('requests.sessions.Session.request', return_value=make_response('', status=status)):
                with self.assertRaises(exception) as caught:
                    query.score_gpa()
            self.assertEqual(caught.exception.cookie_version, sent)
            urp_service.flag_grade_session(username, url, failed_version=caught.exception.cookie_version)
            self.assertTrue(urp_service._has_fresh_login_cache(username, url, time.time()))

    def test_vpn_403_is_not_a_reconnect_or_snapshot_trigger(self):
        self._seed_valid_login()
        query = URP_query(DIRECT[0], self.user['username'])
        self.addCleanup(query.x.close)
        query._vpn_origin = ('https', 'test.invalid', 443)
        response = make_response('<script>var errmsg="禁止访问"</script>', status=403)
        with patch('urp.query._request_with_origin_guard', return_value=response), \
             patch('urp.query.recover_vpn_session') as reconnect:
            with self.assertRaises(requests.HTTPError):
                query.score_gpa()
            reconnect.assert_not_called()

    def test_session_failure_marks_the_cookie_version_used_by_the_request(self):
        self._seed_valid_login()
        for path, headers in [
            ('/api/grades/gpa', self.headers),
            ('/api/wechat/grades/gpa', {'Authorization': 'Bearer test'}),
        ]:
            for version in ('', 'earlier-request-version'):
                error = GradePageError()
                error.cookie_version = version
                with (
                    self.subTest(path=path, version=version),
                    patch.object(URP_query, 'score_gpa', side_effect=[error, {'学分绩点': '3.5'}]),
                    patch.object(grade_recovery, 'flag_grade_session') as flag,
                ):
                    response = self.client.get(path, headers=headers)
                    self.assertTrue(response.get_json()['success'])
                    flag.assert_called_once_with(self.user['username'], DIRECT[0], failed_version=version)


if __name__ == '__main__':
    unittest.main()
