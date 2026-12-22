"""教务请求的离线回归测试。"""
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from urp import login, query

APP_URL = 'http://campus.test:9001/'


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
