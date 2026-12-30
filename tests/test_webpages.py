"""仅在临时 SQLite 和测试蓝图中验证网页管理及用户访问。"""

import io
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from flask import Flask, Response

import database
from routes.webpage_routes import webpage_bp
from services import webpage_service as pages
from services.admin_session_service import set_admin_login


ADMIN = {'X-Admin-Key': 'test-webpage-key'}
DEVICE = {'X-Device-ID': 'student-device'}
A = '/api/admin/webpages'
U = '/api/webpages'
HTML = '<!doctype html><style>p{color:red}</style><p>测试📚</p><script>window.demo = 1</script>'
PUBLIC = {'id', 'title', 'description', 'category', 'published', 'updated_at'}
PRIVATE = PUBLIC | {'filename', 'revision', 'size_bytes'}


def upload(raw=HTML.encode(), name='demo.html'):
    return io.BytesIO(raw), name


class WebpageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = {'database': {'type': 'sqlite', 'sqlite_path': str(self.root / 'webpages.db')}}
        self.enterContext(patch('database.get_config', return_value=config))
        self.enterContext(patch('auth.get_admin_key', return_value=ADMIN['X-Admin-Key']))
        self.enterContext(patch('auth.check_login_status', side_effect=AssertionError('无需登录教务系统')))
        database.init_db()
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY='test-webpage-signing', ADMIN_USERNAME='owner')
        database.init_database_connections(self.app)
        self.app.register_blueprint(webpage_bp)
        self.client = self.app.test_client()
        with database.get_db() as conn:
            for username in ('student', 'owner'):
                conn.execute('INSERT INTO user_account VALUES (?, ?, ?, ?, ?)', (username, '', '1', '1', '1'))
                conn.execute('INSERT INTO users (device_id, username, password, bind_time) VALUES (?, ?, ?, ?)',
                             (username + '-device', username, '', '1'))

    def result(self, response, status=200):
        self.assertEqual(response.status_code, status, response.json)
        self.assertEqual(response.mimetype, 'application/json')
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(response.headers['Cross-Origin-Resource-Policy'], 'same-origin')
        self.assertIn('sandbox', response.headers['Content-Security-Policy'])
        self.assertEqual(response.json['success'], status < 400)
        if status >= 400:
            self.assertTrue(response.json['message'])
        return response.json.get('data')

    def form(self, path=A, *, headers=ADMIN, client=None, **changes):
        body = {'title': '  演示网页  ', 'description': ' 简介 ', **changes}
        response = (client or self.client).post(path, headers=headers, data=body, content_type='multipart/form-data')
        response.request.input_stream.close()
        return response

    def create(self, category='scenery'):
        return self.result(self.form(file=upload(), category=category), 201)

    def read(self, path, status=200):
        return self.result(self.client.get(path, headers=ADMIN if path.startswith(A) else DEVICE), status)

    def visibility(self, revision, published=True, client=None):
        return (client or self.client).post(A + '/1/visibility', headers=ADMIN,
                                            json={'revision': revision, 'published': published})

    def test_access_controls_on_every_endpoint(self):
        for path in (U, U + '/1'):
            response = self.client.get(path, headers=ADMIN)
            self.result(response, 401)
            self.assertEqual(response.json['code'], 'AUTH_EXPIRED')
        for method, path in [('GET', A), ('GET', A + '/1'), ('POST', A), ('POST', A + '/1'),
                             ('POST', A + '/1/visibility'), ('DELETE', A + '/1')]:
            response = self.client.open(path, method=method, headers=DEVICE,
                                        query_string={'admin_key': ADMIN['X-Admin-Key']})
            self.result(response, 403)
            self.assertEqual(response.headers['X-Admin-Auth'], 'denied')
        self.assertEqual(self.read(A)['items'], [])

    def test_draft_preview_publish_edit_replace_unpublish_delete(self):
        raw = b'\xef\xbb\xbf' + HTML.encode()
        draft = self.result(self.form(file=upload(raw, r'C:\fakepath\演示.HTM'), category='game'), 201)
        self.assertEqual(set(draft), PRIVATE)
        self.assertEqual(draft['category'], 'game')
        self.assertEqual((draft['title'], draft['description'], draft['filename']), ('演示网页', '简介', '演示.HTM'))
        self.assertEqual(draft['size_bytes'], len(raw))
        self.assertTrue(1 <= draft['revision'] <= pages.MAX_INTEGER)
        self.assertIs(draft['published'], False)
        self.assertIs(type(draft['updated_at']), int)
        self.assertEqual(self.read(A)['items'], [draft])
        self.assertEqual(self.read(A + '/1'), {**draft, 'html': HTML})
        self.assertEqual(self.read(U)['items'], [])
        self.read(U + '/1', 404)

        published = self.result(self.visibility(draft['revision']))
        self.assertIs(published['published'], True)
        public = {key: published[key] for key in PUBLIC}
        self.assertEqual(self.read(U)['items'], [public])
        self.assertEqual(self.read(U + '/1'), {**public, 'html': HTML})
        edited = self.result(self.form(A + '/1', title='新标题', description='', revision=published['revision']))
        self.assertIs(edited['published'], True)
        self.assertEqual(edited['category'], 'game')
        self.assertEqual(self.read(U + '/1')['title'], '新标题')
        self.assertEqual(self.read(U + '/1')['html'], HTML)

        replaced = self.result(self.form(A + '/1', file=upload(b'<p>2</p>'), revision=edited['revision']))
        self.assertEqual(replaced['revision'], draft['revision'] + 3)
        self.assertEqual(replaced['category'], 'game')
        self.assertIs(replaced['published'], False)
        self.read(U + '/1', 404)
        self.assertEqual(self.read(A + '/1')['html'], '<p>2</p>')
        published = self.result(self.visibility(replaced['revision']))
        self.assertEqual(self.read(U + '/1')['html'], '<p>2</p>')
        hidden = self.result(self.visibility(published['revision'], False))
        self.read(U + '/1', 404)
        self.result(self.client.delete(A + '/1', headers=ADMIN, json={'revision': hidden['revision']}))
        self.read(U + '/1', 404)
        self.read(A + '/1', 404)
        self.assertEqual(self.read(A)['items'], [])
        self.assertNotEqual(self.create()['id'], 1)

    def test_lists_include_all_categories_in_order_even_when_empty(self):
        categories = [
            {'value': 'scenery', 'label': '观景'},
            {'value': 'game', 'label': '小游戏'},
            {'value': 'quiz', 'label': '趣味测试'},
            {'value': 'tool', 'label': '实用工具'},
            {'value': 'other', 'label': '其他'},
        ]
        for path in (A, U):
            self.assertEqual(self.read(path), {'items': [], 'categories': categories})
        for category in categories:
            self.assertEqual(self.create(category['value'])['category'], category['value'])
        self.assertEqual(self.read(U), {'items': [], 'categories': categories})
        self.assertCountEqual([item['category'] for item in self.read(A)['items']],
                              [item['value'] for item in categories])

    def test_category_mandatory_for_new_uploads_and_invalid_edits_leave_data_intact(self):
        response = self.form(file=upload())
        self.result(response, 400)
        self.assertIn('分类', response.json['message'])
        invalid = ['', '  ', 'GAME', ' 游戏 ', ' game', 'sports', ['game', 'quiz']]
        for value in invalid:
            self.result(self.form(file=upload(), category=value), 400)
        self.assertEqual(self.read(A)['items'], [])
        published = self.result(self.visibility(self.create('game')['revision']))
        for value in invalid:
            self.result(self.form(A + '/1', category=value, revision=published['revision'], file=upload()), 400)
        self.assertEqual(self.read(A + '/1'), {**published, 'html': HTML})

    def test_category_only_edit_stays_published_but_replacement_is_a_draft(self):
        published = self.result(self.visibility(self.create('scenery')['revision']))
        edit = self.result(self.form(A + '/1', category='quiz', revision=published['revision']))
        self.assertTrue(edit['published'])
        self.assertEqual(edit['revision'], published['revision'] + 1)
        self.assertEqual(self.read(U)['items'][0]['category'], 'quiz')
        self.assertEqual(self.read(U + '/1')['category'], 'quiz')
        self.result(self.form(A + '/1', category='tool', revision=published['revision']), 409)
        self.assertEqual(self.read(A + '/1')['category'], 'quiz')
        replacement = self.result(self.form(A + '/1', category='tool', revision=edit['revision'],
                                            file=upload(b'<p>tool</p>')))
        self.assertFalse(replacement['published'])
        self.assertEqual(replacement['category'], 'tool')
        self.read(U + '/1', 404)

    def test_old_revision_cannot_publish_edit_or_delete_new_html(self):
        revision = self.create()['revision']
        self.result(self.form(A + '/1', file=upload(b'<div>new</div>'), revision=revision))
        for response in (self.visibility(revision), self.form(A + '/1', revision=revision),
                         self.client.delete(A + '/1', headers=ADMIN, json={'revision': revision})):
            self.result(response, 409)
            self.assertIn('刷新', response.json['message'])
        self.assertEqual(self.read(A + '/1')['html'], '<div>new</div>')
        self.read(U + '/1', 404)
        self.read(U + '/' + '9' * 80, 404)

    def test_publish_and_replacement_race_never_publishes_new_html(self):
        revision = self.create()['revision']
        barrier = Barrier(2)

        def submit(replace):
            client = self.app.test_client()
            barrier.wait(timeout=5)
            if replace:
                return self.form(A + '/1', file=upload(b'<p>new</p>'), revision=revision, client=client)
            return self.visibility(revision, client=client)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replacement, publication = pool.map(submit, [True, False])
        self.assertEqual(sorted([replacement.status_code, publication.status_code]), [200, 409])
        if publication.status_code == 200:
            self.assertEqual(self.read(U + '/1')['html'], HTML)
        else:
            self.read(U + '/1', 404)
            self.assertEqual(self.read(A + '/1')['html'], '<p>new</p>')

    def test_invalid_files_fields_and_sizes(self):
        for fields in [
            {}, {'file': upload(b'')}, {'file': upload(b'plain text')}, {'file': upload(b'\xff<div>')},
            {'file': upload(b'<div>\x00')}, {'file': upload(name='page.html.exe')}, {'file': upload(name='')},
            {'file': [upload(), upload()]}, {'other': upload()}, {'file': upload(), 'extra': upload()},
            {'title': ' ', 'file': upload()}, {'title': '文' * 61, 'file': upload()},
            {'title': ['标题', '重复'], 'file': upload()}, {'description': '文' * 201, 'file': upload()},
            {'file': upload(), 'published': 'true'}, {'file': upload(), 'revision': '1'},
        ]:
            self.result(self.form(category='other', **fields), 400)
        raw = b'<p>' + b'a' * (pages.MAX_BYTES - 7) + b'</p>'
        for extra in (1, 65536):
            self.result(self.form(file=upload(raw + b' ' * extra), category='other'), 413)
        self.assertEqual(self.read(A)['items'], [])
        data = self.result(self.form(title='文' * 60, description='文' * 200, file=upload(raw), category='other'), 201)
        self.assertEqual(data['size_bytes'], pages.MAX_BYTES)
        self.assertEqual(self.read(A + '/1')['html'], raw.decode())

    def test_invalid_mutations_are_atomic(self):
        revision = self.result(self.visibility(self.create()['revision']))['revision']
        for raw in (None, '0', '1.5', '9' * 5000, '-2'):
            self.result(self.form(A + '/1', revision=raw), 400)
        for value in ('true', 1, 0, None, []):
            self.result(self.visibility(revision, value), 400)
        for value in ('2', True, 2.0, -1, 0, 2**63, None):
            self.result(self.visibility(value, False), 400)
            self.result(self.client.delete(A + '/1', headers=ADMIN, json={'revision': value}), 400)
        for body in ([], {}, {'revision': 2, 'published': False, 'extra': False}):
            self.result(self.client.post(A + '/1/visibility', headers=ADMIN, json=body), 400)
        for body in ('{"revision":2,"published":true,"published":false}', '{"revision":2', '[' * 2000):
            self.result(self.client.post(A + '/1/visibility', headers=ADMIN, data=body,
                                         content_type='application/json'), 400)
        self.result(self.client.delete(A + '/1', headers=ADMIN, data='{"revision":1,"revision":2}',
                                       content_type='application/json'), 400)
        self.result(self.client.delete(A + '/1', headers=ADMIN, data=' ' * 4097,
                                       content_type='application/json'), 413)
        self.result(self.form(A + '/1', revision=revision, file=upload(b'bad')), 400)
        self.assertEqual(self.read(A + '/1')['revision'], revision)
        self.assertEqual(self.read(U + '/1')['html'], HTML)

    def test_list_order_and_no_html_query(self):
        with patch.object(pages.time, 'time_ns', side_effect=[1000000000, 2000000000, 3000000000]):
            first = self.create()
            self.create()
            self.result(self.visibility(first['revision']))
        with self.app.test_request_context(A, headers=ADMIN):
            with database.get_db() as conn:
                def authorize(action, table, column, *_):
                    if action == sqlite3.SQLITE_READ and table == 'webpages' and column == 'html':
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                conn.set_authorizer(authorize)
            items = self.result(self.app.full_dispatch_request())['items']
        self.assertEqual([(item['id'], item['updated_at']) for item in items], [(1, 3), (2, 2)])

    def test_admin_login_revoked_during_upload(self):
        headers = {'X-Device-ID': 'owner-device'}
        with self.app.test_request_context(A, headers=headers):
            response = set_admin_login(Response(), 'owner-device', 'owner', offline=False)
        cookie = response.headers['Set-Cookie'].split(';')[0].split('=', 1)
        self.client.set_cookie(*cookie, path='/api/admin')
        self.result(self.client.get(A, headers=headers))
        read = pages._read_file

        def revoke(upload):
            with database.get_db() as conn:
                conn.execute("UPDATE users SET bind_time = '2' WHERE username = 'owner'")
            return read(upload)

        with patch.object(pages, '_read_file', side_effect=revoke):
            response = self.form(headers=headers, file=upload(), category='tool')
        self.result(response, 403)
        self.assertEqual(response.headers['X-Admin-Auth'], 'denied')
        self.assertEqual(self.read(A)['items'], [])

    def test_temporary_user_can_read_until_session_changes(self):
        self.result(self.visibility(self.create()['revision']))
        headers = {'X-Device-ID': 'temp-browser'}
        with database.get_db() as conn:
            conn.execute('INSERT INTO temporary_sessions (device_id, session_id, username, expires_at) '
                         'VALUES (?, ?, ?, ?)', ('temp-browser', 'a' * 32, 'temp-student', int(time.time()) + 300))
        self.assertEqual(len(self.result(self.client.get(U, headers=headers))['items']), 1)
        self.assertEqual(self.result(self.client.get(U + '/1', headers=headers))['html'], HTML)
        self.result(self.client.get(A + '/1', headers=headers), 403)
        read = pages.get_page

        def switch_session(user, page_id):
            with database.get_db() as conn:
                conn.execute("UPDATE temporary_sessions SET session_id = ? WHERE device_id = 'temp-browser'",
                             ('b' * 32,))
            return read(user, page_id)

        with patch.object(pages, 'get_page', side_effect=switch_session):
            response = self.client.get(U + '/1', headers=headers)
        self.result(response, 401)
        self.assertEqual(response.json['code'], 'AUTH_EXPIRED')

    def test_unavailable_database_never_echoes_html_or_server_details(self):
        with database.get_db() as conn:
            conn.execute("CREATE TRIGGER reject_upload BEFORE INSERT ON webpages "
                         "BEGIN SELECT RAISE(ABORT, 'private-database-detail'); END")
        with self.assertLogs(self.app.logger, level='WARNING') as logs:
            response = self.form(file=upload(), category='quiz')
        self.result(response, 503)
        self.assertNotIn('private-database-detail', response.text + str(logs.output))
        self.assertNotIn('window.demo', response.text + str(logs.output))
        self.assertEqual(self.read(A)['items'], [])

    def test_mysql_schema_supports_full_utf8_html(self):
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = []
        database._create_webpage_schema(conn, 'mysql')
        ddl = conn.execute.call_args_list[0].args[0]
        for fragment in ('BIGINT AUTO_INCREMENT PRIMARY KEY', 'html MEDIUMTEXT', 'ENGINE=InnoDB', 'utf8mb4'):
            self.assertIn(fragment, ddl)
        self.assertIn("category VARCHAR(16) NOT NULL DEFAULT 'other'", ddl)
        conn.execute.assert_any_call("ALTER TABLE webpages ADD COLUMN category VARCHAR(16) NOT NULL DEFAULT 'other'")
        conn.reset_mock()
        conn.execute.return_value.fetchall.return_value = [{'name': 'category'}]
        database._create_webpage_schema(conn, 'mysql')
        self.assertFalse(any(call.args[0].startswith('ALTER') for call in conn.execute.call_args_list))

    def test_legacy_schema_upgrade_and_import_default_to_other_without_modifying_content(self):
        legacy = {'database': {'type': 'sqlite', 'sqlite_path': str(self.root / 'legacy.db')}}
        fields = 'id, title, description, filename, size_bytes, published, revision, updated_at, html'
        page = (3, '旧网页', '说明', 'legacy.html', len(HTML.encode()), 1, 9, 1800000000000, HTML)
        with database.get_db(legacy) as source, database.get_db() as dest:
            source.execute('''CREATE TABLE webpages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title VARCHAR(60), description VARCHAR(200),
                filename VARCHAR(255), size_bytes INTEGER, published INTEGER, revision BIGINT,
                updated_at BIGINT, html TEXT)''')
            source.execute('INSERT INTO webpages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', page)
            database._migrate_webpages(source, dest, {})
            row = dest.execute(f'SELECT {fields}, category FROM webpages').fetchone()
            self.assertEqual(tuple(row), (*page, 'other'))
        self.assertEqual(self.read(U + '/3')['category'], 'other')
        for _ in range(2):
            database.init_db(legacy)
            with database.get_db(legacy) as source:
                row = source.execute(f'SELECT {fields}, category FROM webpages').fetchone()
                self.assertEqual(tuple(row), (*page, 'other'))

    def test_old_tab_cannot_publish_or_delete_reused_id_after_migration(self):
        old = self.create()
        self.result(self.client.delete(A + '/1', headers=ADMIN, json={'revision': old['revision']}))
        target = {'database': {'type': 'sqlite', 'sqlite_path': str(self.root / 'target.db')}}
        database.init_db(target)
        with database.get_db() as source, database.get_db(target) as dest:
            database._migrate_webpages(source, dest, {})
        with patch('database.get_config', return_value=target):
            self.assertEqual(self.create()['id'], old['id'])
            self.result(self.visibility(old['revision']), 409)
            self.result(self.client.delete(A + '/1', headers=ADMIN, json={'revision': old['revision']}), 409)
            self.assertIs(self.read(A + '/1')['published'], False)

    def test_schema_reinit_and_import_preserve_publish_status_without_overwriting(self):
        published = self.result(self.visibility(self.create()['revision']))
        database.init_db()
        self.assertEqual(self.read(U + '/1')['html'], HTML)
        target = {'database': {'type': 'sqlite', 'sqlite_path': str(self.root / 'target.db')}}
        database.init_db(target)
        # 走实际迁移入口，用第二个临时 SQLite 代替目标 MySQL。
        get_db = database.get_db
        config = database.get_database_config(target)

        def migrate():
            def config_for(override=None):
                return config if override is target else {'type': 'mysql'}

            with (patch.object(database, 'get_database_config', side_effect=config_for),
                  patch.object(database, 'get_db', side_effect=lambda _: get_db(target)),
                  patch.object(database, 'init_db')):
                return database.migrate_sqlite_to_current_database(str(self.root / 'webpages.db'))

        success, message, result = migrate()
        self.assertTrue(success, message)
        self.assertEqual(result['webpages'], 1)
        with database.get_db(target) as dest:
            row = dest.execute('SELECT id, published, revision, html, category FROM webpages').fetchone()
            self.assertEqual(tuple(row), (1, 1, published['revision'], HTML, 'scenery'))
            dest.execute('UPDATE webpages SET published = 0, id = 2')
        self.create()
        success, message, _ = migrate()
        self.assertFalse(success)
        self.assertIn('网页导入失败', message)
        with database.get_db(target) as dest:
            rows = dest.execute('SELECT id, published FROM webpages').fetchall()
            self.assertEqual([tuple(row) for row in rows], [(2, 0)])


if __name__ == '__main__':
    unittest.main()
