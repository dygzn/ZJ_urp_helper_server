"""用隔离的两人账号、真实 PDF 和临时 SQLite 验证试卷共享，不请求教务系统。"""

import hashlib
import io
import logging
import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pikepdf
from flask import Flask

import database
from routes.paper_routes import paper_bp
from services import paper_pdf, paper_service
from services.chat_access_log import _WerkzeugChatAccessFilter


ADMIN = {'X-Admin-Key': 'synthetic-paper-admin'}
FIRST = {'X-Device-ID': 'one'}
SAME = {'X-Device-ID': 'another'}
OTHER = {'X-Device-ID': 'two'}
FIELDS = {'title': '微积分期末试题', 'course': '微积分', 'year': '2025'}
PUBLIC_KEYS = {'id', 'title', 'course', 'year', 'size', 'published_at', 'download_name'}


def pdf_bytes(seed=0, *, pages=1, change=None, **options):
    output = io.BytesIO()
    with pikepdf.new() as pdf:
        for _ in range(pages):
            pdf.add_blank_page(page_size=(500 + seed, 800))
        pdf.docinfo['/Author'] = 'private-author'
        if change:
            change(pdf)
        pdf.save(output, **options)
    return output.getvalue()


class PaperRoutesTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.config = {'database': {'type': 'sqlite', 'sqlite_path': str(self.root / 'papers.db')}}
        stack.enter_context(patch('database.get_config', return_value=self.config))
        stack.enter_context(patch.dict(os.environ, URP_PAPER_STORAGE_MB='5120'))
        stack.enter_context(patch('auth.get_admin_key', return_value=ADMIN['X-Admin-Key']))
        stack.enter_context(patch('auth.check_login_status', side_effect=AssertionError('unexpected URP login')))
        database.init_db()
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY='synthetic-test')
        database.init_database_connections(self.app)
        self.app.register_blueprint(paper_bp)
        self.client = self.app.test_client()
        with database.get_db() as conn:
            for device, name in (('one', 'student1'), ('another', 'student1'), ('two', 'student2')):
                conn.execute('INSERT OR IGNORE INTO user_account VALUES (?, ?, ?, ?, ?)',
                             (name, '', '2026', '2026', '2026'))
                conn.execute('INSERT INTO users (device_id, username, password, bind_time) VALUES (?, ?, ?, ?)',
                             (device, name, '', '2026'))

    def upload(self, seed=0, *, raw=None, name='private-full-name.pdf', headers=FIRST, client=None, **extra):
        body = {**FIELDS, 'confirmed': '1', **extra}
        body['file'] = (io.BytesIO(raw if raw is not None else pdf_bytes(seed)), name)
        response = (client or self.client).post('/api/papers', headers=headers, data=body)
        response.request.input_stream.close()
        return response

    def submit(self, *args, **kwargs):
        res = self.upload(*args, **kwargs)
        self.assertEqual(res.status_code, 201, res.json)
        self.assertEqual(res.json['data']['status'], 'pending')
        return res.json['data']['id']

    def listing(self, path='/api/papers', headers=OTHER, **params):
        res = self.client.get(path, headers=headers, query_string=params)
        self.assertEqual(res.status_code, 200, res.json)
        self.assertEqual(res.headers['Cache-Control'], 'private, no-store')
        return res.json['data']

    def admin(self, status='pending', **params):
        return self.listing('/api/admin/papers', ADMIN, status=status, **params)

    def review(self, ident, action='publish', version=1, client=None, **changes):
        data = {'action': action, 'version': version, **changes}
        if action in ('publish', 'edit'):
            data = {**FIELDS, **data}
        return (client or self.client).post(f'/api/admin/papers/{ident}/review', headers=ADMIN, json=data)

    def download(self, ident, headers=OTHER):
        base = '/api/admin/papers' if headers == ADMIN else '/api/papers'
        return self.client.get(f'{base}/{ident}/download', headers=headers)

    def storage(self):
        with database.get_db() as conn:
            size = conn.execute('SELECT used_bytes FROM exam_paper_storage WHERE id = 1').fetchone()['used_bytes']
            actual = conn.execute('SELECT COALESCE(SUM(LENGTH(payload)),0) AS n FROM exam_paper_chunks').fetchone()['n']
            self.assertEqual(size, actual)
            return size

    def test_unauthenticated_requests_and_forged_identity_are_denied(self):
        for method, url in (('GET', '/api/papers'), ('GET', '/api/papers/mine'), ('POST', '/api/papers'),
                            ('GET', '/api/papers/1/download'), ('POST', '/api/papers/1/withdraw'),
                            ('POST', '/api/papers/1/report')):
            res = self.client.open(url, method=method, headers=ADMIN)
            self.assertEqual(res.status_code, 401, url)
            self.assertEqual(res.json['code'], 'AUTH_EXPIRED')
            self.assertIn('no-store', res.headers['Cache-Control'])
        for method, url in (('GET', '/api/admin/papers'), ('POST', '/api/admin/papers/1/review'),
                            ('GET', '/api/admin/papers/1/download')):
            res = self.client.open(url, method=method, headers=FIRST, query_string={'admin_key': ADMIN['X-Admin-Key']})
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.headers.get('X-Admin-Auth'), 'denied')
        self.assertEqual(self.upload(headers={**FIRST, 'X-Paper-Account': 'student2'}).status_code, 401)
        self.assertEqual(self.admin()['total'], 0)

    def test_embedded_wsgi_uses_python_from_the_active_environment(self):
        # 嵌入式 uWSGI 的 sys.executable 有时是主程序本身，不能把它当 Python 解释器。
        with patch.object(paper_pdf.sys, 'executable', str(self.root / 'uwsgi')):
            self.submit()

    def test_download_works_when_wsgi_sendfile_requires_a_real_file_descriptor(self):
        def sendfile(stream, block_size):
            stream.fileno()
            raise AssertionError('应使用普通的内存文件迭代器')

        ident = self.submit()
        self.assertEqual(self.review(ident).status_code, 200)
        for prefix, headers in (('/api/admin/papers', ADMIN), ('/api/papers', OTHER)):
            response = self.client.get(f'{prefix}/{ident}/download', headers=headers,
                                       environ_overrides={'wsgi.file_wrapper': sendfile})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(b'%PDF-'))
            self.assertIn('微积分期末试题.pdf', unquote(response.headers['Content-Disposition']))
            self.assertEqual(response.content_length, len(response.data))
            response.close()

    def test_publish_renames_in_one_step_and_hides_all_nonpublic_fields(self):
        ident = self.submit(status='published', username='student2', name=r'C:\fakepath\private-full-name.PDF')
        self.assertEqual(self.listing(status='pending')['total'], 0)
        self.assertEqual(self.listing('/api/papers/mine', username='student1')['total'], 0)
        owner = self.listing('/api/papers/mine', SAME)['items'][0]
        self.assertEqual(owner['original_name'], 'private-full-name.PDF')
        self.assertNotIn('username', owner)
        self.assertEqual(self.admin()['items'][0]['username'], 'student1')
        for header in (FIRST, OTHER):
            self.assertEqual(self.download(ident, header).status_code, 404)
        verified = self.download(ident, ADMIN)
        self.assertEqual(verified.status_code, 200)
        self.assertNotIn(b'private-author', verified.data)
        self.assertNotIn('private-full-name', str(verified.headers))
        self.assertEqual(self.storage(), len(verified.data))
        self.assertEqual(self.admin()['used_bytes'], len(verified.data))
        self.assertNotIn('used_bytes', self.listing())
        published = self.review(ident, title=' 高等数学期末 A 卷.PDF ', course='高等数学', year=2024)
        self.assertEqual(published.json['data']['status'], 'published')
        self.assertEqual(self.admin()['pending_count'], 0)
        public = self.listing(q='高等 2024')['items'][0]
        self.assertEqual(set(public), PUBLIC_KEYS)
        self.assertEqual(public['title'], '高等数学期末 A 卷')
        self.assertEqual(public['download_name'], public['title'] + '.pdf')
        self.assertEqual(public['year'], 2024)
        self.assertTrue(public['published_at'].endswith('+08:00'))
        for q in ('student1', 'private-full-name', '微积分'):
            self.assertEqual(self.listing(q=q)['total'], 0)
        res = self.download(ident)
        self.assertEqual(res.data, verified.data)
        self.assertEqual(res.headers['Content-Type'], 'application/pdf')
        self.assertEqual(res.headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn('no-store', res.headers['Cache-Control'])
        self.assertIn('attachment;', res.headers['Content-Disposition'])
        self.assertIn(public['download_name'], unquote(res.headers['Content-Disposition']))
        self.assertEqual(int(res.headers['Content-Length']), len(res.data))
        self.assertEqual(self.review(ident, 'edit', 1, title='过期修改').status_code, 409)
        self.assertEqual(self.review(ident, 'edit', 2, title='A/卷：第一套.pdf', year=None).status_code, 200)
        edited = self.listing()['items'][0]
        self.assertEqual(edited['download_name'], 'A_卷：第一套.pdf')
        self.assertEqual(edited['published_at'], public['published_at'])
        self.assertIsNone(edited['year'])
        self.assertEqual(self.download(ident).data, verified.data)
        for item in (verified, res):
            item.close()

    def test_withdraw_or_reject_clears_file_and_allows_resubmitting(self):
        ident = self.submit()
        withdraw = f'/api/papers/{ident}/withdraw'
        self.assertEqual(self.client.post(withdraw, headers=OTHER, json={}).status_code, 404)
        self.assertEqual(self.review(ident, 'remove', reason='错误操作').status_code, 409)
        self.assertEqual(self.review(ident, 'reject', reason='  ').status_code, 400)
        self.assertEqual(self.review(ident, 'reject', reason='姓名未遮挡').status_code, 200)
        self.assertEqual(self.storage(), 0)
        self.assertEqual(self.download(ident, ADMIN).status_code, 404)
        self.assertEqual(self.review(ident, version=2).status_code, 409)
        self.assertEqual(self.listing('/api/papers/mine', SAME)['items'][0]['reason'], '姓名未遮挡')
        second = self.submit()
        self.assertNotEqual(ident, second)
        self.assertEqual(self.client.post(f'/api/papers/{second}/withdraw', headers=SAME, json={}).status_code, 200)
        self.assertEqual(self.review(second).status_code, 409)
        self.assertEqual(self.storage(), 0)
        third = self.submit()
        self.assertEqual(self.review(third).status_code, 200)
        self.assertEqual(self.client.post(f'/api/papers/{third}/withdraw', headers=FIRST, json={}).status_code, 200)
        self.assertEqual(self.listing()['items'], [])
        self.assertEqual(self.download(third).status_code, 404)
        self.assertEqual(self.storage(), 0)

    def test_report_batches_only_resolve_reviewed_items_and_remove_revokes_access(self):
        ident = self.submit()
        url = f'/api/papers/{ident}/report'

        def report(header, reason):
            return self.client.post(url, headers=header, json={'reason': reason})

        self.assertEqual(report(OTHER, '待审不可举报').status_code, 404)
        self.assertEqual(self.review(ident).status_code, 200)
        self.assertEqual(report(OTHER, 'x' * 301).status_code, 400)
        self.assertEqual(report(OTHER, '不完整').status_code, 200)
        self.assertEqual(report(OTHER, '补充').status_code, 409)
        self.assertEqual(self.review(ident, 'dismiss_reports', 2).status_code, 409)
        for n in range(5):
            device = f'temp{n}'
            with database.get_db() as conn:
                conn.execute('INSERT INTO temporary_sessions VALUES (?, ?, ?, ?)',
                             (device, str(n) * 32, f'account{n}', int(time.time()) + 600))
            self.assertEqual(report({'X-Device-ID': device}, f'第{n}条').status_code, 200)
        queue = self.admin('reported')
        self.assertEqual(queue['reported_count'], 1)
        row = queue['items'][0]
        self.assertEqual(row['report_count'], 6)
        self.assertEqual(len(row['reports']), 5)
        self.assertNotIn('username', row['reports'][0])
        self.assertNotIn('reports', self.listing('/api/papers/mine', FIRST)['items'][0])
        result = self.review(ident, 'dismiss_reports', row['version']).json['data']
        self.assertEqual(result['report_count'], 1)
        self.assertEqual(result['reports'][0]['reason'], '不完整')
        self.assertEqual(self.review(ident, 'remove', result['version'], reason='内容缺失').status_code, 200)
        self.assertEqual(self.storage(), 0)
        self.assertEqual(self.admin('reported')['reported_count'], 0)
        self.assertEqual(self.admin('removed')['items'][0]['reason'], '内容缺失')
        self.assertEqual(self.listing()['total'], 0)
        self.assertEqual(report(OTHER, '再次提交').status_code, 404)
        for headers in (ADMIN, FIRST, OTHER):
            self.assertEqual(self.download(ident, headers).status_code, 404)

    def test_rejects_fake_corrupt_encrypted_active_and_excessive_documents(self):
        def attach(pdf):
            pdf.attachments['notes.txt'] = b'not part of the paper'

        def scripted(pdf):
            pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS='')

        cases = (
            dict(raw=b''), dict(raw=b'<html>not a pdf</html>'),
            dict(raw=b'%PDF-1.7\nnot a document\n%%EOF'), dict(name='paper.pdf.exe'),
            dict(raw=pdf_bytes(pages=0)), dict(raw=pdf_bytes(pages=201)),
            dict(raw=pdf_bytes(encryption=pikepdf.Encryption(owner='owner', user='reader'))),
            dict(raw=pdf_bytes(change=scripted, object_stream_mode=pikepdf.ObjectStreamMode.generate)),
            dict(raw=pdf_bytes(change=attach)),
        )
        for index, values in enumerate(cases):
            with self.subTest(index=index):
                result = self.upload(**values)
                self.assertEqual(result.status_code, 400, result.json)
                self.assertEqual(result.json['code'], 'INVALID_FILE')
        with patch.object(paper_pdf, 'MAX_BYTES', 1024):
            for size in (1025, 80000):
                result = self.upload(raw=b'X' * size)
                self.assertEqual(result.status_code, 413)
                self.assertEqual(result.json['code'], 'TOO_LARGE')
        many = self.client.post('/api/papers', headers=FIRST, data={
            **FIELDS, 'confirmed': '1', 'file': [(io.BytesIO(pdf_bytes()), '1.pdf'), (io.BytesIO(b''), '2.pdf')],
        })
        self.assertEqual(many.status_code, 400)
        self.assertEqual(self.storage(), 0)
        self.assertEqual(self.admin('all')['total'], 0)

    def test_invalid_metadata_and_untrusted_status_never_change_a_record(self):
        for fields in ({'title': ''}, {'title': 'a' * 101}, {'title': '误导\u202epdf'},
                       {'course': ' '}, {'course': 'a' * 61}, {'year': '2500'}, {'year': '2.3'},
                       {'year': '1888'}, {'confirmed': '0'}, {'title': 'bad\r\nname'}):
            with self.subTest(fields=fields):
                self.assertEqual(self.upload(**fields).status_code, 400)
        for url in ('/api/papers?page=-1', '/api/papers?page_size=51', '/api/papers?q=' + 'a' * 81,
                    '/api/papers?page=3e10', '/api/papers?page_size=0'):
            self.assertEqual(self.client.get(url, headers=FIRST).status_code, 400)
        self.assertEqual(self.client.get('/api/admin/papers?status=bogus', headers=ADMIN).status_code, 400)
        ident = self.submit(year='', title='中' * 100)
        for body in ([], {'action': 'publish'}, {'action': 'reject', 'version': 1, 'reason': ' '},
                     {'action': 'publish', 'version': True, **FIELDS}, {'action': 'all', 'version': 1},
                     {'action': 'publish', 'version': 1, **FIELDS, 'title': ['invalid']}):
            res = self.client.post(f'/api/admin/papers/{ident}/review', headers=ADMIN, json=body)
            self.assertEqual(res.status_code, 400)
        record = self.admin()['items'][0]
        self.assertEqual(record['version'], 1)
        self.assertIsNone(record['year'])
        self.assertLessEqual(len(record['download_name'].encode()), 255)
        self.assertEqual(self.download(2**63).status_code, 404)

    def test_search_treats_wildcards_as_text_and_paginates_by_publication(self):
        first = self.submit()
        second = self.submit(1)
        self.assertEqual([item['id'] for item in self.admin()['items']], [first, second])
        self.assertEqual(self.review(second, title='微积分 100%_!').status_code, 200)
        with patch.object(paper_service, '_now', return_value=int(time.time() * 1000) + 100):
            self.assertEqual(self.review(first).status_code, 200)
        self.assertEqual(self.listing(page_size=1)['items'][0]['id'], first)
        self.assertEqual(self.listing(page=2, page_size=1)['items'][0]['id'], second)
        self.assertEqual(self.listing(page=3, page_size=1)['items'], [])
        for q in ('%', '_', '!', '100%_!'):
            self.assertEqual(self.listing(q=q)['total'], 1)
        self.assertEqual(self.admin('published', q='student1 微积分')['total'], 2)
        self.assertEqual(self.admin('published', q='student2')['total'], 0)

    def test_changing_binding_during_processing_aborts_upload(self):
        original = paper_pdf.prepare_pdf

        def change_account(stream):
            with database.get_db() as conn:
                conn.execute("UPDATE users SET username = 'student2', bind_time = '2027' WHERE device_id = 'one'")
            return original(stream)

        with patch.object(paper_pdf, 'prepare_pdf', side_effect=change_account):
            self.assertEqual(self.upload().status_code, 401)
        self.assertEqual(self.admin('all')['total'], 0)
        self.assertEqual(self.storage(), 0)

    def test_cookie_admin_who_switches_accounts_while_review_is_in_flight_cannot_publish(self):
        from services.admin_session_service import set_admin_login
        from routes import paper_routes

        ident = self.submit()
        self.app.config['ADMIN_USERNAME'] = 'student2'
        with self.app.test_request_context('/api/admin/auth', headers=OTHER):
            signed = set_admin_login(self.app.response_class(), 'two', 'student2', offline=False)
            cookie = signed.headers['Set-Cookie'].split(';', 1)[0].split('=', 1)
        self.client.set_cookie(*cookie, path='/api/admin')
        self.assertEqual(self.client.get('/api/admin/papers', headers=OTHER).status_code, 200)
        self.assertEqual(self.client.get(f'/api/admin/papers/{ident}/download', headers=OTHER).status_code, 200)

        def switch_account():
            with database.get_db() as conn:
                conn.execute("UPDATE users SET username = 'student1', bind_time = '2027' WHERE device_id = 'two'")
            return {**FIELDS, 'action': 'publish', 'version': 1}

        with patch.object(paper_routes, '_body', side_effect=switch_account):
            result = self.client.post(f'/api/admin/papers/{ident}/review', headers=OTHER, json={})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.headers.get('X-Admin-Auth'), 'denied')
        self.assertEqual(self.admin()['total'], 1)

    def test_pdf_rewrite_clears_annotation_author_but_preserves_notes(self):
        def annotate(pdf):
            note = pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Text,
                                      Rect=[0, 0, 100, 100], T='private-author', Contents='answer')
            pdf.pages[0].Annots = pikepdf.Array([pdf.make_indirect(note)])

        ident = self.submit(raw=pdf_bytes(change=annotate))
        data = self.download(ident, ADMIN).data
        with pikepdf.open(io.BytesIO(data)) as pdf:
            note = pdf.pages[0].Annots[0]
            self.assertNotIn('/T', note)
            self.assertEqual(note.Contents, 'answer')

    def test_temporary_login_uses_same_owner_and_must_not_expire_during_upload(self):
        temp = {'X-Device-ID': 'temp-client'}
        with database.get_db() as conn:
            conn.execute('INSERT INTO temporary_sessions VALUES (?, ?, ?, ?)',
                         ('temp-client', 'f' * 32, 'student1', int(time.time()) + 600))
        ident = self.submit(headers=temp)
        self.assertEqual(self.listing('/api/papers/mine', FIRST)['items'][0]['id'], ident)

        def replace_session(_stream):
            with database.get_db() as conn:
                conn.execute("UPDATE temporary_sessions SET session_id = ? WHERE device_id = 'temp-client'",
                             ('c' * 32,))
            return pdf_bytes(3)

        with patch.object(paper_pdf, 'prepare_pdf', side_effect=replace_session):
            self.assertEqual(self.upload(3, headers=temp).status_code, 401)
        self.assertEqual(self.admin('all')['total'], 1)

    def test_quota_includes_other_devices_and_withdrawals_still_count_towards_daily_limit(self):
        with patch.dict(os.environ, URP_PAPER_STORAGE_MB='0'):
            self.assertEqual(self.upload().status_code, 503)
            self.assertEqual(self.admin()['limit_bytes'], 0)
            self.assertTrue(self.listing()['upload_paused'])
        self.assertFalse(self.listing()['upload_paused'])
        with patch.dict(os.environ, URP_PAPER_STORAGE_MB='1'):
            self.assertEqual(self.admin()['limit_bytes'], 1024 * 1024)
            with patch.object(paper_pdf, 'prepare_pdf', return_value=b'x' * (1024 * 1024 + 1)):
                self.assertEqual(self.upload().status_code, 507)
        self.assertEqual(self.storage(), 0)
        with patch.object(paper_service, 'MAX_PENDING', 1), patch.object(paper_service, 'MAX_DAILY', 2):
            ident = self.submit()
            self.assertEqual(self.upload(1, headers=SAME).json['code'], 'PENDING_LIMIT')
            self.assertEqual(self.client.post(f'/api/papers/{ident}/withdraw', headers=FIRST).status_code, 200)
            second = self.submit(headers=SAME)
            self.assertEqual(self.review(second, 'reject', reason='试卷不完整').status_code, 200)
            self.assertEqual(self.upload(2).json['code'], 'DAILY_LIMIT')
            self.assertEqual(self.upload(2, headers=OTHER).status_code, 201)

    def concurrent(self, call):
        start = Barrier(2, timeout=5)

        def work(n):
            client = self.app.test_client()
            start.wait()
            return call(client, n).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            return sorted(pool.map(work, (0, 1)))

    def test_concurrent_identical_uploads_and_conflicting_reviews(self):
        raw = pdf_bytes()
        statuses = self.concurrent(lambda client, i: self.upload(raw=raw, client=client, headers=(FIRST, OTHER)[i]))
        self.assertEqual(statuses, [201, 409])
        only = self.admin()['items'][0]
        self.assertEqual(self.storage(), only['size'])
        statuses = self.concurrent(lambda client, i: self.review(only['id'], ('publish', 'reject')[i],
                                                                  client=client, reason='重复'))
        self.assertEqual(statuses, [200, 409])
        final = self.admin('all')['items'][0]
        self.assertEqual(final['version'], 2)
        self.assertEqual(self.storage(), only['size'] if final['status'] == 'published' else 0)

    def test_concurrent_distinct_uploads_respect_one_remaining_slot(self):
        with patch.object(paper_service, 'MAX_PENDING', 1):
            statuses = self.concurrent(lambda client, i: self.upload(i, client=client, headers=(FIRST, SAME)[i]))
        self.assertEqual(statuses, [201, 429])
        self.assertEqual(self.admin('all')['total'], 1)

    def test_blob_write_failure_and_failed_removal_rollback_all_changes(self):
        with database.get_db() as conn:
            conn.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON exam_paper_chunks
                            BEGIN SELECT RAISE(ABORT, 'sensitive fixture'); END""")
        result = self.upload()
        self.assertEqual(result.status_code, 503)
        self.assertNotIn(b'sensitive fixture', result.data)
        self.assertEqual(self.admin()['total'], 0)
        self.assertEqual(self.storage(), 0)
        with database.get_db() as conn:
            conn.execute('DROP TRIGGER fail_insert')
        ident = self.submit()
        self.assertEqual(self.review(ident).status_code, 200)
        with database.get_db() as conn:
            conn.execute("""CREATE TRIGGER fail_remove BEFORE DELETE ON exam_paper_chunks
                            BEGIN SELECT RAISE(ABORT, 'sensitive fixture'); END""")
        result = self.review(ident, 'remove', 2, reason='内容不全')
        self.assertEqual(result.status_code, 503)
        self.assertEqual(self.listing()['total'], 1)
        self.assertGreater(self.storage(), 0)
        self.assertEqual(self.download(ident).status_code, 200)

    def test_large_file_is_chunked_and_an_incomplete_file_cannot_be_published_or_downloaded(self):
        def add_image(pdf):
            pdf.pages[0].Resources.XObject = pikepdf.Dictionary(Photo=pdf.make_stream(os.urandom(1200000)))

        ident = self.submit(raw=pdf_bytes(change=add_image))
        self.assertGreater(self.storage(), 1000000)
        with self.download(ident, ADMIN) as response:
            self.assertEqual(response.status_code, 200)
        with database.get_db() as conn:
            conn.execute('DELETE FROM exam_paper_chunks WHERE paper_id = ? AND chunk_no = 1', (ident,))
        self.assertEqual(self.review(ident).status_code, 503)
        self.assertEqual(self.download(ident, ADMIN).status_code, 503)
        self.assertEqual(self.admin()['total'], 1)

    def test_large_download_owns_file_after_transaction_and_closes_on_abort_or_head(self):
        data = b'X' * (paper_service.CHUNK_SIZE * 5 + 3)
        with patch.object(paper_pdf, 'prepare_pdf', return_value=data):
            ident = self.submit()
        with patch('tempfile.TemporaryFile', side_effect=AssertionError('审核不应生成文件')), \
                patch('services.paper_service.io', autospec=True) as memory:
            memory.BytesIO.side_effect = AssertionError('审核不应拼接正文')
            self.assertEqual(self.review(ident).status_code, 200)
        path = f'/api/papers/{ident}/download'
        for method in ('GET', 'HEAD'):
            with self.subTest(method=method), tempfile.TemporaryFile() as output, \
                    patch('tempfile.TemporaryFile', return_value=output) as create:
                with self.client.open(path, method=method, headers=OTHER) as response:
                    create.assert_called_once()
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content_length, len(data))
                    self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
                    self.assertEqual(response.headers['Content-Security-Policy'], "sandbox; default-src 'none'")
                    if method == 'GET':
                        self.assertFalse(output.closed)
                        self.assertLess(len(next(iter(response.response))), len(data))
                self.assertTrue(output.closed)
        with self.download(ident) as response:
            # 在客户端读完之前撤回，当前快照仍完整，后续下载被拒。
            with database.get_db() as conn:
                conn.execute('PRAGMA busy_timeout=100')
                conn.execute('BEGIN EXCLUSIVE')
            withdrawal = self.client.post(f'/api/papers/{ident}/withdraw', headers=FIRST, json={})
            self.assertEqual(withdrawal.status_code, 200)
            digest = hashlib.sha256()
            for block in response.response:
                digest.update(block)
            self.assertEqual(digest.digest(), hashlib.sha256(data).digest())
        self.assertEqual(self.download(ident).status_code, 404)

    def test_cleanup_error_does_not_hide_failed_seek_or_response(self):
        data = b'x' * (paper_service.CHUNK_SIZE * 3 + 1)
        with patch.object(paper_pdf, 'prepare_pdf', return_value=data):
            ident = self.submit()
        output = MagicMock()
        output.write.side_effect = len
        output.seek.side_effect = OSError('seek failed')
        output.close.side_effect = OSError('close failed')
        with patch('tempfile.TemporaryFile', return_value=output):
            response = self.download(ident, ADMIN)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json['code'], 'FILE_UNAVAILABLE')
            self.assertNotIn(b'failed', response.data)
            output.seek.assert_called_once_with(0)
            output.close.assert_called_once()
        output.seek.side_effect = None
        output.close.reset_mock()
        with patch('tempfile.TemporaryFile', return_value=output), \
                patch('routes.paper_routes.send_file', side_effect=ValueError('send failed')):
            with self.assertRaisesRegex(ValueError, 'send failed'):
                self.download(ident, ADMIN)
            output.close.assert_called_once()

    def test_large_download_cleanup_on_write_response_and_integrity_failures(self):
        with patch.object(paper_pdf, 'prepare_pdf', return_value=b'x' * (paper_service.CHUNK_SIZE * 5)):
            ident = self.submit()

        @contextmanager
        def failed_commit():
            with database.get_db() as conn:
                yield conn
                raise sqlite3.OperationalError('commit failed')

        with tempfile.TemporaryFile() as output, patch('tempfile.TemporaryFile', return_value=output), \
                patch.object(paper_service, 'get_db', failed_commit):
            self.assertEqual(self.download(ident, ADMIN).json['code'], 'DATABASE_UNAVAILABLE')
            self.assertTrue(output.closed)
        output = MagicMock()
        output.write.side_effect = OSError('sensitive path')
        with patch('tempfile.TemporaryFile', return_value=output):
            response = self.download(ident, ADMIN)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(b'sensitive path', response.data)
            output.close.assert_called_once()
        with tempfile.TemporaryFile() as output, patch('tempfile.TemporaryFile', return_value=output), \
                patch('routes.paper_routes.send_file', side_effect=ValueError('send failed')):
            with self.assertRaisesRegex(ValueError, 'send failed'):
                self.download(ident, ADMIN)
            self.assertTrue(output.closed)
        with database.get_db() as conn:
            conn.execute('UPDATE exam_paper_chunks SET payload = ? WHERE chunk_no = 1 AND paper_id = ?',
                         (b'y' * paper_service.CHUNK_SIZE, ident))
        with tempfile.TemporaryFile() as output, patch('tempfile.TemporaryFile', return_value=output):
            self.assertEqual(self.download(ident, ADMIN).json['code'], 'FILE_UNAVAILABLE')
            self.assertTrue(output.closed)
        self.assertEqual(self.review(ident).json['code'], 'FILE_UNAVAILABLE')
        self.assertEqual(self.admin()['items'][0]['version'], 1)

    def test_mysql_stream_uses_unbuffered_cursor_and_closes_on_error_before_next_query(self):
        import pymysql
        from pymysql.cursors import SSDictCursor

        raw = pymysql.connect(defer_connect=True)
        conn = database.MySQLConnectionAdapter(raw, pooled=True)
        with patch.object(SSDictCursor, 'execute', autospec=True) as execute, \
                self.assertRaisesRegex(OSError, 'disk full'):
            with conn.stream('SELECT payload FROM exam_paper_chunks WHERE paper_id = ?', (3,)) as rows:
                self.assertIs(rows.connection, raw)
                raise OSError('disk full')
        execute.assert_called_once_with(rows, 'SELECT payload FROM exam_paper_chunks WHERE paper_id = %s', (3,))
        self.assertIsNone(rows.connection)
        conn.detach()
        with self.assertRaises(RuntimeError):
            with conn.stream('SELECT 1'):
                self.fail('不能借用旧连接')

    def test_mysql_stream_disconnect_preserves_driver_error_and_releases_pool_slot(self):
        for pool_size in (1, 0):
            for on_close in (True, False):
                with self.subTest(pool_size=pool_size, on_close=on_close):
                    self._check_stream_disconnect(pool_size, on_close)

    def _check_stream_disconnect(self, pool_size, on_close):
        import pymysql
        from pymysql.connections import MySQLResult
        from pymysql.cursors import SSDictCursor
        from services import mysql_pool

        config = {'database': {'type': 'mysql', 'mysql': {
            'host': 'fixture.invalid', 'database': 'test', 'user': 'synthetic'}}}
        raw = pymysql.connect(defer_connect=True)
        raw._sock = MagicMock()
        raw._rfile = reader = MagicMock()
        reader.read.return_value = b''
        result = MySQLResult(raw)

        def execute(rows, sql, params):
            raw._result = rows._result = result
            result.unbuffered_active = True
            rows._executed = sql

        pool = mysql_pool.MySQLPool(pool_size)
        self.addCleanup(pool.drain)
        expected = OSError if on_close else pymysql.err.OperationalError
        with patch.object(mysql_pool, 'pool', pool), patch.object(database, 'get_config', return_value=config), \
                patch.object(database, '_connect_mysql', return_value=database.MySQLConnectionAdapter(raw)), \
                patch.object(SSDictCursor, 'execute', execute), self.assertRaises(expected) as error:
            with database.get_db() as conn, conn.stream('SELECT 1') as rows:
                if on_close:
                    raise OSError('disk full')
                next(rows)
        self.assertEqual(error.exception.args[0], 'disk full' if on_close else 2013)
        self.assertEqual(pool._total, 0)
        self.assertFalse(raw.open)
        self.assertIsNone(rows.connection)
        self.assertFalse(result.unbuffered_active)
        self.assertIsNone(result.connection)
        reader.read.assert_called_once()

    def test_migration_preserves_review_and_file_without_overwriting_a_target(self):
        ident = self.submit()
        self.assertEqual(self.review(ident).status_code, 200)
        self.client.post(f'/api/papers/{ident}/report', headers=OTHER, json={'reason': '空白试卷'})
        before = self.download(ident).data
        database.init_db()
        target = {'database': {'sqlite_path': str(self.root / 'target.db')}}
        database.init_db(target)
        with database.get_db() as source, database.get_db(target) as dest:
            result = {}
            database._migrate_paper_tables(source, dest, result)
            self.assertEqual(result, {'exam_papers': 1, 'exam_paper_chunks': 1, 'exam_paper_reports': 1})
        with database.get_db() as source, database.get_db(target) as dest:
            with self.assertRaisesRegex(ValueError, '目标数据库已有试卷'):
                database._migrate_paper_tables(source, dest, {})
        with patch('database.get_config', return_value=target):
            self.assertEqual(self.admin('reported')['items'][0]['id'], ident)
            self.assertEqual(self.storage(), len(before))
            self.assertEqual(self.download(ident, ADMIN).data, before)

    def test_logging_redacts_sensitive_queries(self):
        for path in ('/api/admin/papers', '/api/papers', '/api/papers/mine'):
            record = logging.LogRecord('werkzeug', logging.INFO, '', 0,
                                       f'"GET {path}?q=student1 HTTP/1.1" 200 -', (), None)
            self.assertTrue(_WerkzeugChatAccessFilter().filter(record))
            self.assertNotIn('student1', record.getMessage())

    def test_migration_refuses_a_truncated_file_or_mismatched_hash(self):
        ident = self.submit()
        target = {'database': {'sqlite_path': str(self.root / 'target.db')}}
        database.init_db(target)
        with database.get_db() as source, database.get_db(target) as dest:
            for payload in (b'bad', b'a' * self.storage()):
                source.execute('UPDATE exam_paper_chunks SET payload = ? WHERE paper_id = ?', (payload, ident))
                with self.assertRaisesRegex(ValueError, '试卷数据导入失败'):
                    database._migrate_paper_tables(source, dest, {})
                self.assertFalse(dest.execute('SELECT 1 FROM exam_papers').fetchone())
