import os
import unittest
from unittest.mock import patch

from services import urp_route_probe as probe


class RouteProbeTests(unittest.TestCase):
    url = 'http://school.example:9001/'
    settings = {'mode': 'direct', 'direct_urls': [{'url': url, 'enabled': True}], 'vpn_url': ''}

    def test_unconfigured_target_never_uses_credentials(self):
        with patch.object(probe, 'get_urp_routing', return_value=self.settings), \
                patch.object(probe, '_sign_in') as sign_in:
            with self.assertRaises(probe.ProbeError):
                probe.probe_direct('http://other.example:9001/')
            sign_in.assert_not_called()

    def test_failed_sign_in_does_not_verify_route(self):
        with patch.object(probe, 'get_urp_routing', return_value=self.settings), \
                patch.dict(os.environ, {'URP_PROBE_USERNAME': 'test', 'URP_PROBE_PASSWORD': 'fake',
                                        'URP_PROBE_ALLOW_HTTP': '1'}), \
                patch.object(probe.routing, 'claim_route_probe', return_value=(self.url, 10)), \
                patch.object(probe.routing, 'finish_route_probe', return_value=True) as finish, \
                patch.object(probe, '_sign_in', return_value=False) as sign_in:
            self.assertFalse(probe.probe_direct(self.url))
            sign_in.assert_called_once_with(self.url, 'test', 'fake')
            finish.assert_called_once_with((self.url, 10), success=False)

    def test_plain_http_requires_explicit_opt_in_before_attempt(self):
        with patch.object(probe, 'get_urp_routing', return_value=self.settings), \
                patch.dict(os.environ, {'URP_PROBE_ALLOW_HTTP': '0'}), \
                patch.object(probe, '_sign_in') as sign_in:
            with self.assertRaisesRegex(probe.ProbeError, 'HTTP'):
                probe.probe_direct(self.url)
            sign_in.assert_not_called()

    def test_sign_in_uses_fresh_session_and_never_persists_cookies(self):
        with patch.object(probe, '_DirectLineLogin') as login:
            instance = login.return_value
            instance._requires_vpn_auth.return_value = False
            instance.login.return_value = (True, 'ok', {'JSESSIONID': 'fake'})
            self.assertTrue(probe._sign_in(self.url, 'test', 'fake'))
            login.assert_called_once_with(self.url, 'test', 'fake', persist_cookies=False)
            self.assertIs(instance.x.verify, True)
            self.assertIs(instance.x.trust_env, False)
            instance.login.assert_called_once_with(verify_data=True)
            instance.x.close.assert_called_once()

    def test_periodic_probe_skips_disabled_routes_and_records_outcome(self):
        settings = dict(self.settings, direct_urls=self.settings['direct_urls'] +
                        [{'url': 'http://school.example:9002/', 'enabled': False}])
        with patch.object(probe, 'get_urp_routing', return_value=settings), \
                patch.dict(os.environ, {'URP_PROBE_USERNAME': 'test', 'URP_PROBE_PASSWORD': 'fake',
                                        'URP_PROBE_ALLOW_HTTP': '1'}), \
                patch.object(probe.routing, 'claim_due_probe', return_value=(self.url, 20)) as claim, \
                patch.object(probe.routing, 'finish_route_probe', return_value=True) as finish, \
                patch.object(probe, '_sign_in', return_value=True):
            self.assertTrue(probe.run_due_probe())
            claim.assert_called_once_with([self.url])
            finish.assert_called_once_with((self.url, 20), success=True)
