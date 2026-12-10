"""可配置 WebVPN 网关回归测试。所有响应均由本地传输替身提供。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from services import config_service
from urp import login, query


GATEWAY = 'https://vpn.example.test:7443'
APP_URL = f'{GATEWAY}/course-entry/'
LOGIN_FORM = '<form name="loginForm" action="loginAction.do"></form>'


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


class VPNRoutingTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = directory / 'config.json'
        self.legacy_cookie = directory / 'vpn_cookie.json'
        self.enterContext(patch.object(config_service, 'CONFIG_FILE', self.config))
        self.enterContext(patch.object(login, 'VPN_COOKIE_FILE', str(self.legacy_cookie)))
        self.enterContext(patch.object(login, '_load_vpn_credentials', return_value=('vpn-user', 'vpn-password', None)))
        self.enterContext(patch.object(login, 'start_vpn_keepalive'))
        self.set_routing()

    def set_routing(self, mode='vpn', url=APP_URL):
        self.config.write_text(json.dumps({
            'urp_routing': {'mode': mode, 'direct_urls': [], 'vpn_url': url},
        }))

    def transport(self, session, *outcomes):
        self.addCleanup(session.close)
        session.trust_env = False
        adapter = OfflineAdapter(outcomes)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        return adapter

    def test_gateway_auth_uses_configured_origin_and_cookie_scope(self):
        login.save_shared_vpn_cookies({'VSG_SESSIONID': 'legacy'})
        helper = login.URP_login(APP_URL, 'student', 'password')
        self.assertTrue(helper._requires_vpn_auth())
        self.assertFalse(login._is_vpn_url(login.VPN_KEEPALIVE_URL))
        self.assertFalse(login._is_vpn_url(f'{GATEWAY}/other-application/'))
        helper.x.cookies.set('VSG_SESSIONID', 'new', domain='vpn.example.test')
        adapter = self.transport(helper.x, (302, '', '/vpn/auth'), (200, '', None),
                                 (200, '0x00000000', None), (200, '', None))

        self.assertTrue(helper._vpn_password_auth()[0])
        self.assertEqual([(call.method, call.url) for call in adapter.calls], [
            ('GET', f'{GATEWAY}/vpn/theme/auth_home.html'),
            ('GET', f'{GATEWAY}/vpn/auth'),
            ('POST', f'{GATEWAY}/vpn/user/auth/password'),
            ('GET', f'{GATEWAY}/vpn/theme/portal_home.html'),
        ])
        request = adapter.calls[2]
        self.assertEqual(request.headers['Origin'], GATEWAY)
        self.assertEqual(request.headers['Referer'], f'{GATEWAY}/vpn/theme/auth_home.html')
        self.assertIn('VSG_LANGUAGE=zh_CN', request.headers['Cookie'])
        self.assertEqual(login.load_shared_vpn_cookies(GATEWAY)['VSG_SESSIONID'], 'new')
        self.assertEqual(login.load_shared_vpn_cookies()['VSG_SESSIONID'], 'legacy')
        self.assertEqual(login.load_shared_vpn_cookies('https://next.example.test:7443'), {})

    def test_password_post_does_not_follow_cross_origin_redirect(self):
        helper = login.URP_login(APP_URL, 'student', 'password')
        adapter = self.transport(helper.x, (200, '', None),
                                 (307, '', '/vpn/password'),
                                 (307, '', 'https://vpn.example.test:7444/other'))
        with self.assertRaises(login.VPNUnavailableError):
            helper._vpn_password_auth()
        self.assertEqual(len(adapter.calls), 3)
        self.assertEqual(adapter.calls[-1].url, f'{GATEWAY}/vpn/password')
        self.assertEqual(adapter.calls[1].body, adapter.calls[-1].body)

    def test_urp_login_form_cannot_submit_password_to_another_origin(self):
        helper = login.URP_login(APP_URL, 'student', 'password')
        adapter = self.transport(helper.x)
        parser = login._parse_login_form(LOGIN_FORM.replace('loginAction.do', '//other.example.test/loginAction.do'))
        with self.assertRaises(login.VPNUnavailableError):
            helper._submit_login(APP_URL, parser, '1234')
        self.assertEqual(adapter.calls, [])

    def test_query_blocks_cross_origin_redirect_with_shared_cookie_loaded(self):
        login.save_shared_vpn_cookies({'VSG_SESSIONID': 'new'}, GATEWAY)
        querier = query.URP_query(APP_URL, 'routing-test-student')
        adapter = self.transport(querier.x, (302, '', '//other.example.test/redirect'))
        with self.assertRaises(login.VPNUnavailableError):
            querier._request('GET', f'{APP_URL}menu/top.jsp')
        self.assertEqual(len(adapter.calls), 1)
        self.assertIn('VSG_SESSIONID=new', adapter.calls[0].headers['Cookie'])

    def test_query_at_another_gateway_port_does_not_inherit_cookies(self):
        login.save_shared_vpn_cookies({'VSG_SESSIONID': 'previous'}, GATEWAY)
        other_url = APP_URL.replace(':7443', ':7444')
        self.set_routing(url=other_url)
        querier = query.URP_query(other_url, 'routing-test-student')
        adapter = self.transport(querier.x, (200, 'ok', None))
        querier._request('GET', f'{other_url}menu/top.jsp')
        self.assertNotIn('VSG_SESSIONID', adapter.calls[0].headers.get('Cookie', ''))

    def test_keepalive_uses_vpn_route_only_when_selected(self):
        login.save_shared_vpn_cookies({'VSG_SESSIONID': 'new'}, GATEWAY)
        session = requests.Session()
        adapter = self.transport(session, (200, LOGIN_FORM, None))
        with patch.object(login.requests, 'session', return_value=session):
            login._vpn_keepalive_once()
            self.set_routing(mode='direct')
            login._vpn_keepalive_once()
            self.set_routing(mode='direct', url='')
            login._vpn_keepalive_once()
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(adapter.calls[0].url, APP_URL)
        self.assertEqual(adapter.calls[0].headers['Referer'], f'{GATEWAY}/vpn/theme/portal_home.html')


if __name__ == '__main__':
    unittest.main()
