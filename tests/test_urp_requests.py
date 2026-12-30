"""教务请求的离线回归测试。"""
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from urp import login, query

APP_URL = 'http://campus.test:9001/'
COURSE = dict(wjbm='survey', bpr='teacher', pgnr='subject')
FORM = '''<form action="jxpgXsAction.do?oper=wjpg"><table>
    <tr><td><input type="radio" name="1" value="1_0.2"></td></tr>
    <tr><td><input type="radio" name="1" value="5_1"></td></tr>
    <tr><td><input type="checkbox" name="2" value="10_1"></td></tr>
    </table><input type="hidden" name="3" value="原值"></form>'''


class OfflineAdapter(requests.adapters.BaseAdapter):
    def __init__(self, outcomes):
        self.calls = []
        self.outcomes = iter(outcomes)

    def send(self, request, **kwargs):
        self.calls.append(request)
        status, html, redirect = next(self.outcomes)
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response.encoding = 'utf-8'
        response._content = html.encode('utf-8')
        response._content_consumed = True
        if redirect is not None:
            response.headers['Location'] = redirect
        return response

    def close(self):
        pass


class UrpRequestTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('urp.query.load_user_cookies', return_value=({}, '')))
        self.enterContext(patch('services.urp_transport.get_urp_routing', return_value={'transport': 'zerotier'}))

    def transport(self, session, *outcomes):
        self.addCleanup(session.close)
        adapter = OfflineAdapter(outcomes)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        return adapter.calls

    def test_evaluation_list_sends_single_parameter_set_and_menu_referer(self):
        helper = query.URP_query(APP_URL, 'student')
        calls = self.transport(helper.x, (200, '非教学评估时期', None))
        self.assertEqual(helper.check_evaluation(), [])
        request, = calls
        url = urlsplit(request.url)
        self.assertEqual(request.method, 'GET')
        self.assertEqual(url.path, '/jxpgXsAction.do')
        self.assertEqual(parse_qs(url.query), {'oper': ['listWj'], 'yzxh': ['student']})
        self.assertEqual(request.headers['Referer'], APP_URL + 'menu/menu.jsp')
        for key in ('Host', 'Content-Length', 'Origin'):
            self.assertNotIn(key, request.headers)

    def test_evaluation_form_requires_answerable_questions_and_correct_identity(self):
        for page in ('<h2>正在维护</h2>', '<table></table>', '<form><input name="1" value="3"></form>',
                     FORM.replace('<table>', '<input name="wjbm" value="other"><table>'),
                     FORM[:FORM.index('</table>')], FORM.replace('</form>', ''),
                     '<p>教务系统正在维护</p>' + FORM,
                     '<p>正在维护，请勿提交</p>' + FORM, FORM + '非教学评估时期',
                     '<script>alert("系统维护")</script>' + FORM,
                     FORM.replace('oper=wjpg', 'oper=wjpg&amp;wjbm=other'),
                     FORM.replace('oper=wjpg', 'oper=wjpg&amp;bpr=teacher&amp;bpr=other'),
                     FORM.replace('oper=wjpg', 'oper=wjpg&amp;pgnr='),
                     FORM.replace('jxpgXsAction.do', 'otherAction.do'),
                     FORM.replace('oper=wjpg', 'oper=listWj'),
                     FORM.replace('10_1', 'unrecognized')):
            with self.subTest(page=page):
                helper = query.URP_query(APP_URL, 'student')
                calls = self.transport(helper.x, (200, page, None), (200, '评估成功', None))
                self.assertFalse(helper.do_evaluation([COURSE])[0])
                self.assertEqual(len(calls), 1)

    def test_evaluation_success_requires_an_explicit_unambiguous_receipt(self):
        for message in ('未评估成功', '未 <b>评估成功</b>', '评估成功率为 0', '<td>评估成功</td><td>提交失败</td>',
                        '<script>alert("评估成功");alert("保存失败")</script>',
                        '评估成功 0 门', '评估成功！但未保存', '未提交，评估成功。',
                        '<script>alert("评估成功");alert("未能保存")</script>',
                        '<!-- 评估成功 -->', '正在维护', '<script>var tip = "评估成功";</script>'):
            with self.subTest(message=message):
                helper = query.URP_query(APP_URL, 'student')
                calls = self.transport(helper.x, (200, FORM, None), (200, message, None))
                self.assertFalse(helper.do_evaluation([COURSE])[0])
                self.assertEqual(len(calls), 2)

    def test_evaluation_valid_form_preserves_fields_and_collects_options_across_rows(self):
        for message in ('评估成功', '<td><strong>教学评估成功！</strong></td>', '<script>alert("评估成功！")</script>',
                        '<html><head><title>错误信息</title></head><body><b>评估成功！</b></body></html>'):
            with self.subTest(message=message):
                helper = query.URP_query(APP_URL, 'student')
                calls = self.transport(helper.x, (200, FORM, None), (200, message, None))
                self.assertTrue(helper.do_evaluation([COURSE])[0])
                self.assertEqual(len(calls), 2)
                for req in calls:
                    self.assertNotIn('Host', req.headers)
                    self.assertEqual(req.headers['Origin'], 'http://campus.test:9001')
                    self.assertEqual(int(req.headers['Content-Length']), len(req.body))
                body = parse_qs(calls[1].body)
                self.assertEqual(body['1'], ['5_1'])
                self.assertEqual(body['2'], ['10_1'])
                self.assertEqual(body['3'], ['原值'])

    def test_evaluation_redirect_is_not_followed_or_counted_as_success(self):
        for status in (302, 307, 308):
            with self.subTest(status=status):
                helper = query.URP_query(APP_URL, 'student')
                calls = self.transport(helper.x, (200, FORM, None),
                                       (status, '评估成功', APP_URL + 'jxpgXsAction.do?oper=wjpg'),
                                       (200, '评估成功', None))
                self.assertFalse(helper.do_evaluation([COURSE])[0])
                self.assertEqual(len(calls), 2)

    def test_cross_origin_login_form_is_rejected_before_submission(self):
        helper = login.URP_login(APP_URL, 'student', 'password')
        calls = self.transport(helper.x)
        parser = login._parse_login_form('<form name="loginForm" action="//other.test/login"></form>')
        with self.assertRaises(requests.RequestException):
            helper._submit_login(APP_URL, parser, '1234')
        self.assertEqual(calls, [])

    def test_cross_origin_redirect_does_not_replay_post(self):
        helper = query.URP_query(APP_URL, 'student')
        calls = self.transport(helper.x, (307, '', APP_URL.replace('9001', '9002')))
        with self.assertRaises(requests.RequestException):
            helper._request('POST', APP_URL, data={'id': 'student'})
        self.assertEqual(len(calls), 1)

    def test_login_redirect_cannot_replay_credentials(self):
        for status in (307, 308):
            with self.subTest(status=status):
                helper = login.URP_login(APP_URL, 'student', 'password')
                calls = self.transport(helper.x, (status, '', 'http://other.test/login'))
                parser = login._parse_login_form('<form name="loginForm" action="/login"></form>')
                with self.assertRaises(requests.RequestException):
                    helper._submit_login(APP_URL, parser, '1234')
                self.assertEqual(len(calls), 1)
