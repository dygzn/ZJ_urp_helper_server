"""本机临时目录与模拟转换套接字。无需访问学校、会员数据库或 LibreOffice。"""
from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import socket
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from flask import Flask

from routes.lab_routes import lab_bp
from services import lab_word_queue as queue, lab_word_worker as worker


DOCX = b'PK\x03\x04document'
DOC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1document'
PDF = b'%PDF-1.7\n%offline\n%%EOF\n'
API = '/api/lab/word-conversions'
A = {'X-Device-ID': 'phone'}
B = {'X-Device-ID': 'desktop'}


@unittest.skipUnless(os.name == 'posix', '生产转换队列使用 Unix 文件锁及套接字')
class WordQueueTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(queue, 'ROOT', root))
        self.enterContext(patch.object(queue, 'SOCKET_PATH', root / 'converter'))
        self.listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        self.listener.settimeout(3)
        self.listener.bind(str(queue.SOCKET_PATH))
        self.listener.listen()
        self.enterContext(worker.worker_lock())
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(lab_bp)
        self.client = app.test_client()
        self.user = {'username': 'student', 'bind_time': 'first'}
        self.enterContext(patch('auth.get_user_by_device', side_effect=lambda device: self.user if device else None))
        self.membership = self.enterContext(patch('auth._check_member_access', return_value=(True, None)))
        self.upload = self.enterContext(patch('routes.lab_routes.upload_queue.enqueue_upload_task'))

    def post(self, data=DOCX, filename='物理实验报告.DOCX', headers=A):
        return self.client.post(API, data={'file': (io.BytesIO(data), filename)}, headers=headers)

    def create(self, *args, **kwargs):
        result = self.post(*args, **kwargs)
        self.assertEqual(result.status_code, 202, result.json)
        self.assertEqual(result.json['status'], 'queued')
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        return API + '/' + result.json['task_id']

    def respond(self, expected, reply):
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(worker.process_one)
            conn, _ = self.listener.accept()
            with conn:
                conn.settimeout(3)
                with conn.makefile('rb') as stream:
                    self.assertEqual(stream.read(), expected)
                conn.sendall(reply)
            self.assertTrue(task.result(timeout=3))

    def job_files(self):
        return [p for p in queue.ROOT.iterdir() if queue.JOB_NAME.fullmatch(p.name)]

    def test_doc_docx_preview_and_retry_without_submitting(self):
        for data, name, header in ((DOC, '原件.Doc', b'doc '), (DOCX, '报告.docx', b'docx')):
            url = self.create(data, name)
            self.assertEqual(self.client.get(url, headers=A).json['status'], 'queued')
            path, = self.job_files()
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn(name, path.name)
            self.assertNotIn('student', path.name)
            self.respond(header + data, PDF)
            self.assertEqual(path.read_bytes(), PDF)
            for _ in range(2):
                with self.client.get(url, headers=A) as result:
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.mimetype, 'application/pdf')
                    self.assertEqual(result.headers['Cache-Control'], 'no-store')
                    self.assertEqual(result.data, PDF)
            self.assertTrue(self.client.delete(url, headers=A).json['success'])
            self.assertEqual(self.job_files(), [])
        self.upload.assert_not_called()

    def test_membership_device_binding_and_temporary_session_isolation(self):
        self.assertEqual(self.post(headers={}).status_code, 403)
        self.assertEqual(self.post(headers={'X-Device-ID': 'wechat-lab:private'}).status_code, 400)
        url = self.create()
        self.membership.assert_called_with('student', 'basic')
        self.membership.return_value = (False, {'success': False, 'message': '会员已过期'})
        self.assertEqual(self.client.get(url, headers=A).status_code, 403)
        self.assertEqual(self.client.delete(url, headers=A).status_code, 403)
        self.membership.return_value = (True, None)
        for method in (self.client.get, self.client.delete):
            self.assertEqual(method(url, headers=B).status_code, 404)
            with patch.dict(self.user, username='other'):
                self.assertEqual(method(url, headers=A).status_code, 404)
            with patch.dict(self.user, bind_time='second'):
                self.assertEqual(method(url, headers=A).status_code, 404)
        with patch.dict(self.user, temporary=True), patch('routes.lab_routes.current_temporary_session') as session:
            session.return_value = {'session_id': 'one'}
            self.assertEqual(self.client.get(url, headers=A).status_code, 404)
            self.assertEqual(self.post().status_code, 409)
        self.assertEqual(self.client.delete(url, headers=A).status_code, 200)
        with patch.dict(self.user, temporary=True), patch('routes.lab_routes.current_temporary_session') as session:
            session.return_value = {'session_id': 'one'}
            url = self.create()
            session.return_value = {'session_id': 'two'}
            self.assertEqual(self.client.get(url, headers=A).status_code, 404)
        self.assertEqual(self.client.get(url, headers=A).status_code, 404)

    def test_reject_bad_uploads_before_queueing(self):
        for data, name in ((b'', 'empty.doc'), (DOC, 'wrong.docx'), (DOCX, 'wrong.doc'),
                           (DOCX, 'macro.docm'), (PDF, 'fake.docx'), (DOC, 'report.pdf')):
            self.assertEqual(self.post(data, name).status_code, 400)
        pair = [(io.BytesIO(DOC), 'one.doc'), (io.BytesIO(DOCX), 'two.docx')]
        self.assertEqual(self.client.post(API, data={'file': pair}, headers=A).status_code, 400)
        with patch.object(queue, 'MAX_BYTES', len(DOCX)):
            self.assertEqual(self.post(DOCX + b'x').status_code, 413)
            over_request_limit = self.post(DOCX + b'x' * (1024 * 1024 + 1))
            self.assertEqual(over_request_limit.status_code, 413)
            self.assertIn('20 MB', over_request_limit.json['message'])
            self.assertEqual(self.job_files(), [])
            self.create()

    def test_cancel_while_converting_then_replace(self):
        old = self.create()

        def during_conversion(_payload):
            self.assertEqual(self.client.get(old, headers=A).json['status'], 'converting')
            self.assertEqual(self.job_files()[0].read_bytes(), queue.BUSY)
            self.assertEqual(self.post(headers=B).status_code, 409)
            self.assertEqual(self.client.delete(old, headers=A).status_code, 200)
            self.assertEqual(self.client.get(old, headers=A).status_code, 404)
            self.new = self.create()
            return PDF

        with patch.object(worker, 'convert', side_effect=during_conversion):
            self.assertTrue(worker.process_one())
        self.assertEqual(len(self.job_files()), 1)
        self.assertEqual(self.client.get(old, headers=A).status_code, 404)
        self.assertEqual(self.client.get(self.new, headers=A).json['status'], 'queued')

    def test_concurrent_admission_by_account_and_globally(self):
        def submit(owner):
            try:
                queue.enqueue(owner, 'report.docx', io.BytesIO(DOCX))
                return 202
            except queue.ConversionError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=10) as pool:
            same = list(pool.map(submit, [('alice', str(i)) for i in range(10)]))
            others = list(pool.map(submit, [(str(i), 'device') for i in range(10)]))
        self.assertCountEqual(same, [202] + [409] * 9)
        self.assertCountEqual(others, [202] * 5 + [429] * 5)
        self.assertEqual(len(self.job_files()), 6)
        with self.assertRaises(BlockingIOError), worker.worker_lock():
            self.fail('不应启动第二个转换进程')

    def test_reject_incomplete_or_oversize_pdf_and_map_errors(self):
        for reply, status in ((b'!invalid', 422), (b'!timeout', 504), (b'!large', 422),
                              (b'!unavailable', 503), (b'private traceback', 503),
                              (b'%PDF-1.7\ntruncated', 503), (b'', 503), (PDF + b'X' * 80, 422)):
            url = self.create()
            with patch.object(queue, 'MAX_BYTES', 80):
                self.respond(b'docx' + DOCX, reply)
            result = self.client.get(url, headers=A)
            self.assertEqual(result.status_code, status)
            self.assertFalse(result.json['success'])
            self.assertNotIn('traceback', result.json['message'])
            if reply == b'!invalid':
                self.assertIn('外链图片', result.json['message'])
            self.client.delete(url, headers=A)

    def test_cleanup_on_expiry_stale_worker_and_partial_writes(self):
        url = self.create()
        path, = self.job_files()
        old = time.time() - queue.QUEUE_TTL - 1
        os.utime(path, (old, old))
        partial = queue.ROOT / '.part'
        partial.write_bytes(b'unfinished')
        self.assertFalse(worker.process_one())
        self.assertFalse(partial.exists())
        self.assertEqual(self.client.get(url, headers=A).status_code, 504)
        os.utime(path, (old, old))
        self.assertEqual(self.client.get(url, headers=A).status_code, 404)
        self.assertFalse(path.exists())
        url = self.create()
        self.respond(b'docx' + DOCX, PDF)
        path, = self.job_files()
        os.utime(path, (old, old))
        self.assertEqual(self.client.get(url, headers=A).status_code, 404)
        os.utime(queue.ROOT / '.worker', (old, old))
        self.assertEqual(self.post().status_code, 503)
        with patch.object(queue, 'ROOT', queue.ROOT / 'not-installed'):
            self.assertEqual(self.post().status_code, 503)
        self.assertEqual(self.job_files(), [])


if __name__ == '__main__':
    unittest.main()
