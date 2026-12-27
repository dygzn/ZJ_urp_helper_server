"""隔离数据库与教务请求，验证网页账号免密和密钥两条路径。"""
import os
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from flask import Flask

from database import get_db, init_db
from routes.admin_routes import admin_bp
from routes.auth_routes import auth_bp
from services.config_service import _admin_username
from services.urp_service import AllLoginRoutesUnavailable

OWNER = 'owner01'
DEVICE = {'X-Device-ID': 'browser-1'}
AUTH = '/api/admin/auth'
COOKIE = 'urp_admin_login'
PATH = '/api/admin'


class AdminAccountTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            'URP_CREDENTIAL_KEY': Fernet.generate_key().decode(), 'ADMIN_KEY': 'test-admin',
        }))
        self.enterContext(patch('services.config_service.CONFIG_FILE', str(root / 'config.json')))
        config = {'database': {'type': 'sqlite', 'sqlite_path': str(root / 'test.db')}}
        self.enterContext(patch('database.get_config', return_value=config))
        self.enterContext(patch('services.temporary_session_service.TEMPORARY_DATA_ROOT', str(root / 'sessions')))
        self.enterContext(patch('routes.auth_routes.start_daily_exam_update'))
        self.enterContext(patch('routes.auth_routes.record_daily_activity'))
        self.urp = self.enterContext(patch('routes.auth_routes.urp_login', return_value=(True, 'ok', {})))
        self.config = config
        init_db(config)
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY='test-signing-key', ADMIN_USERNAME=OWNER)
        self.app.register_blueprint(auth_bp)
        self.app.register_blueprint(admin_bp)
        self.client = self.app.test_client()
        self.owner_file = root / 'admin_username'

    def login(self, username=OWNER, bind=True, headers=DEVICE):
        response = self.client.post('/api/login', headers=headers, json={
            'username': username, 'password': 'test-pass', 'bind_account': bind,
        })
        self.assertTrue(response.json['success'])
        return response

    def proof(self):
        return self.client.get_cookie(COOKIE, path=PATH)

    def test_existing_logins_upgrade_once_without_password_or_rebinding(self):
        self.app.config['ADMIN_USERNAME'] = ''
        devices = [{'X-Device-ID': str(uuid.uuid4())} for _ in range(2)]
        for headers, bind in zip(devices, (True, False)):
            self.login(bind=bind, headers=headers)
        self.assertIsNone(self.proof())
        self.app.config['ADMIN_USERNAME'] = OWNER
        init_db(self.config, admin_username=OWNER)
        self.urp.reset_mock()
        for headers, bind in zip(devices, (True, False)):
            with self.subTest(bound=bind):
                client = self.app.test_client()
                before = client.get('/api/check_bind', headers=headers).json
                self.assertTrue(before['bound'])
                self.assertEqual(client.get('/api/admin/users', headers=headers).status_code, 403)
                self.assertEqual(client.head(AUTH, headers=headers).status_code, 403)
                response = client.get(AUTH, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual('expires_in' in response.json, not bind)
                self.assertTrue(client.get_cookie(COOKIE, path=PATH).http_only)
                self.assertEqual(client.get('/api/admin/users', headers=headers).status_code, 200)
                self.assertEqual(client.get('/api/check_bind', headers=headers).json, before)
                init_db(self.config, admin_username=OWNER)
                self.assertEqual(self.app.test_client().get(AUTH, headers=headers).status_code, 403)
                self.assertEqual(client.get(AUTH, headers=headers).status_code, 200)
                self.assertTrue(client.post('/api/request_rebind', headers=headers).json['success'])
                self.assertEqual(client.get(AUTH, headers=headers).status_code, 403)
        self.urp.assert_not_called()

    def test_upgrade_excludes_other_users_legacy_fingerprints_and_replaced_bindings(self):
        self.app.config['ADMIN_USERNAME'] = ''
        other = {'X-Device-ID': str(uuid.uuid4())}
        changed = {'X-Device-ID': str(uuid.uuid4())}
        legacy = {'X-Device-ID': 'a' * 32}
        self.login('student', headers=other)
        self.login(headers=changed)
        self.login(headers=legacy)
        init_db(self.config, admin_username=OWNER)
        self.login(headers=changed)
        self.app.config['ADMIN_USERNAME'] = OWNER
        init_db(self.config, admin_username=OWNER)
        for headers in (other, changed, legacy):
            self.assertEqual(self.client.get(AUTH, headers=headers).status_code, 403)
            self.assertTrue(self.client.get('/api/check_bind', headers=headers).json['bound'])
        self.assertNotIn('Set-Cookie', self.client.post('/api/request_rebind', headers=other).headers)

    def test_concurrent_upgrade_issues_one_credential(self):
        headers = {'X-Device-ID': str(uuid.uuid4())}
        self.app.config['ADMIN_USERNAME'] = ''
        self.login(headers=headers)
        init_db(self.config, admin_username=OWNER)
        self.app.config['ADMIN_USERNAME'] = OWNER

        def claim(_):
            return self.app.test_client().get(AUTH, headers=headers).status_code

        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(sorted(workers.map(claim, range(4))), [200, 403, 403, 403])

    def test_admin_entry_only_for_server_confirmed_owner(self):
        for bind in (True, False):
            with self.subTest(bind=bind):
                owner = self.login(bind=bind)
                self.assertIs(owner.json['show_admin_entry'], True)
                restored = self.client.get('/api/check_bind', headers=DEVICE)
                self.assertIs(restored.json['show_admin_entry'], True)
                student = self.login('other-student', bind=bind)
                self.assertNotIn('show_admin_entry', student.json)
                restored = self.client.get('/api/check_bind?show_admin_entry=true', headers=DEVICE)
                self.assertNotIn('show_admin_entry', restored.json)
                self.client.post('/api/request_rebind', headers=DEVICE)
                self.assertNotIn('show_admin_entry', self.client.get('/api/check_bind', headers=DEVICE).json)

    def test_per_install_configuration(self):
        os.environ.pop('ADMIN_USERNAME', None)
        self.assertEqual(_admin_username(), '')
        self.owner_file.write_text(OWNER + '\n')
        self.assertEqual(_admin_username(), OWNER)
        os.environ['ADMIN_USERNAME'] = ''
        self.assertEqual(_admin_username(), '')
        os.environ['ADMIN_USERNAME'] = 'override'
        self.assertEqual(_admin_username(), 'override')

    def test_owner_requires_cookie_device_and_current_binding(self):
        response = self.login()
        proof = self.proof()
        self.assertTrue(proof.secure and proof.http_only and proof.same_site == 'Strict')
        self.assertNotIn(proof.value, response.get_data(as_text=True))
        self.assertNotIn('test-admin', response.get_data(as_text=True))
        self.assertEqual(self.client.get(AUTH, headers=DEVICE).status_code, 200)
        self.assertEqual(self.client.get(AUTH).status_code, 403)
        self.assertEqual(self.app.test_client().get(AUTH, headers=DEVICE).status_code, 403)
        self.assertEqual(self.client.get(AUTH, headers={**DEVICE, 'X-Admin-Key': 'wrong'}).status_code, 403)
        self.assertEqual(self.client.get(AUTH, headers={**DEVICE, 'X-Admin-Key': ''}).status_code, 403)
        self.app.config['ADMIN_USERNAME'] = ''
        self.assertEqual(self.client.get(AUTH, headers=DEVICE).status_code, 403)
        self.app.config['ADMIN_USERNAME'] = OWNER
        other = {'X-Device-ID': 'browser-2'}
        self.login(headers=other)
        self.assertEqual(self.client.get(AUTH, headers=DEVICE).status_code, 403)
        self.client.set_cookie(COOKIE, 'a' * 64, path=PATH)
        self.assertEqual(self.client.get(AUTH, headers=other).status_code, 403)

    def test_unbind_relogin_and_switch_revoke_old_proof_on_write(self):
        for bind in (True, False):
            with self.subTest(bind=bind):
                self.login(bind=bind)
                old = self.proof().value
                with patch('routes.admin_routes.update_config', return_value={}) as update:
                    def write():
                        return self.client.post('/api/admin/config/grades_member', headers=DEVICE,
                                                json={'grades_require_member': False})
                    self.assertEqual(write().status_code, 200)
                    self.assertTrue(self.client.post('/api/request_rebind', headers=DEVICE).json['success'])
                    self.assertIsNone(self.proof())
                    self.client.set_cookie(COOKIE, old, path=PATH)
                    self.assertEqual(write().status_code, 403)
                    self.login(bind=bind)
                    self.client.set_cookie(COOKIE, old, path=PATH)
                    self.assertEqual(write().status_code, 403)
                    switched = self.login('someone-else')
                    self.assertNotIn('Set-Cookie', switched.headers)
                    self.assertEqual(write().status_code, 403)
                    self.client.set_cookie(COOKIE, old, path=PATH)
                    self.assertEqual(write().status_code, 403)
                    update.assert_called_once()

    def test_server_rejects_expired_signature_even_if_cookie_is_replayed(self):
        self.login()
        with patch('time.time', return_value=time.time() + 366 * 86400):
            denied = self.client.get(AUTH, headers=DEVICE)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.headers['X-Admin-Auth'], 'denied')

    def test_temporary_expiry(self):
        self.login(bind=False)
        self.assertGreater(self.client.get(AUTH, headers=DEVICE).json['expires_in'], 0)
        with get_db() as db:
            db.execute('UPDATE temporary_sessions SET expires_at = ?', (int(time.time()) - 1,))
        self.assertEqual(self.client.get(AUTH, headers=DEVICE).status_code, 403)

    def test_no_grant_for_offline_or_failed_login_or_supplied_username(self):
        self.login()
        self.urp.return_value = (False, AllLoginRoutesUnavailable('offline'), None)
        self.assertTrue(self.login().json['offline'])
        self.assertIsNone(self.proof())
        self.assertEqual(self.client.get(AUTH, headers=DEVICE).status_code, 403)
        self.urp.return_value = (False, 'invalid', None)
        response = self.client.post('/api/login', headers=DEVICE, json={'username': OWNER, 'password': 'bad'})
        self.assertFalse(response.json['success'])
        headers = {**DEVICE, 'X-Username': OWNER}
        self.assertEqual(self.client.get(AUTH + '?username=' + OWNER, headers=headers).status_code, 403)

    def test_key_fallback_is_independent_of_database(self):
        with patch('services.admin_session_service.get_user_by_device', side_effect=AssertionError):
            self.assertEqual(self.client.get(AUTH, headers={'X-Admin-Key': 'test-admin'}).status_code, 200)
            self.assertEqual(self.client.get(AUTH + '?admin_key=test-admin').status_code, 403)
