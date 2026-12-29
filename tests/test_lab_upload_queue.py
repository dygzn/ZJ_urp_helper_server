"""实验报告两阶段后台静默上传队列的离线单元与集成测试。"""
import io
import os
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from database import _create_lab_upload_tasks, _normalize_mysql_sql, get_db, init_db
from routes.lab_routes import lab_bp
from services import lab_service as lab
from services import lab_upload_queue as queue


class LabUploadQueueTests(unittest.TestCase):
    def setUp(self):
        queue.stop_lab_upload_worker()
        self.addCleanup(queue.stop_lab_upload_worker)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, 'urp_test.db')
        self.config = {
            'database': {
                'type': 'sqlite',
                'sqlite_path': self.db_path,
            }
        }
        self.staging_root = Path(self.tmpdir.name) / 'staging'
        self.cookie_root = Path(self.tmpdir.name) / 'cookies'

        self.enterContext(patch('database.get_config', return_value=self.config))
        self.enterContext(patch.object(queue, 'STAGING_ROOT', self.staging_root))
        self.enterContext(patch.object(lab, 'COOKIE_ROOT', self.cookie_root))
        self.enterContext(patch.dict(lab._states, {}, clear=True))
        init_db(self.config)

        # 默认预置两位有效基础会员
        future = (datetime.now() + timedelta(days=30)).isoformat()
        now = datetime.now().isoformat()
        with get_db(self.config) as conn:
            for student in ('2026001', '2026002'):
                conn.execute(
                    'INSERT OR REPLACE INTO memberships (username, member_type, expire_time, create_time) VALUES (?, ?, ?, ?)',
                    (student, 'basic', future, now),
                )

        self.app = Flask(__name__)
        self.app.register_blueprint(lab_bp)
        self.client = self.app.test_client()

    def _seed_memory_session(self, key, *, supports_attachment=True, task_key='tk-course-a'):
        username, device = key
        if not isinstance(device, tuple):
            now_iso = datetime.now().isoformat()
            with get_db(self.config) as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO user_account (username, password, registered_at, last_bind_time, archived_at) VALUES (?, ?, ?, ?, ?)',
                    (username, 'enc', now_iso, now_iso, now_iso),
                )
                conn.execute(
                    'INSERT OR REPLACE INTO users (device_id, username, password, bind_time) VALUES (?, ?, ?, ?)',
                    (device, username, '', now_iso),
                )
            cookie_path = lab._cookie_path(key)
            if cookie_path is not None:
                cookie_path.parent.mkdir(parents=True, exist_ok=True)
                cookie_path.write_text(
                    '{"list_url": "http://192.168.16.235/student/xkkebiaoForKC.aspx", "cookies": []}',
                    encoding='utf-8',
                )
        lab._states[key] = {
            'session': object(),
            'at': time.monotonic(),
            'list_url': lab.BASE + '/student/xkkebiaoForKC.aspx',
            'items': {'0': {'pre': 'gvUser$ctl02$lbyx', 'report': 'gvUser$ctl02$lbbg'}},
            'listing': {
                'semester': '2026-2027-1-1',
                'mode': '按课程',
                'course': '',
                'headers': ['编号', '课程'],
                'items': [{
                    'id': '0',
                    'task_key': task_key,
                    'cells': ['1', '物理实验'],
                    'pre': True,
                    'report': True,
                    'reports': {
                        'report': {
                            'status_read': True,
                            'supports_attachment': supports_attachment,
                        }
                    },
                }],
            },
        }

    def _post_upload(self, *, device='dev-a', username='2026001', temporary=False,
                     filename='../恶意路径/实验报告.pdf', pdf_bytes=b'%PDF-1.7\ncontent',
                     attachment=None, kind='report', task_key='tk-course-a',
                     semester='2026-2027-1-1', mode='按课程', course=None, task_title='物理实验'):
        data = {
            'item_id': '0',
            'kind': kind,
            'semester': semester,
            'task_key': task_key,
            'mode': mode,
            'task_title': task_title,
            'file': (io.BytesIO(pdf_bytes), filename),
        }
        if course is not None:
            data['course'] = course
        if attachment is not None:
            data['attachment'] = (io.BytesIO(attachment[1]), attachment[0])
        user = {'username': username, 'temporary': temporary}
        with patch('auth.get_user_by_device', return_value=user):
            return self.client.post('/api/lab/upload', data=data, headers={'X-Device-ID': device})

    def test_fast_accept_stages_privately_and_background_succeeds_with_cleanup(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        expected_report_status = {
            'status': 'submitted',
            'label': '待评阅',
            'site_status': '待评阅',
            'file_name': '实验报告.pdf',
            'attachment_name': 'raw.zip',
            'supports_attachment': True,
            'status_read': True,
        }
        upload_mock_result = {
            'confirmed': True,
            'status_refreshed': True,
            'message': '文件已发送并已刷新状态，请核对下方文件名与原站状态',
            'listing': {
                'semester': '2026-2027-1-1',
                'items': [{'task_key': 'tk-course-a', 'reports': {'report': expected_report_status}}],
            },
        }

        with patch.object(queue, 'start_lab_upload_worker') as start_worker, \
             patch.object(lab, 'upload', return_value=upload_mock_result) as upstream_upload:
            resp = self._post_upload(attachment=('../../raw.zip', b'PK\x03\x04zip'))
            # 快速受理：不阻塞等待上游上传
            self.assertEqual(resp.status_code, 202)
            body = resp.get_json()
            self.assertTrue(body['success'])
            self.assertTrue(body['accepted'])
            self.assertIn('现在可以离开页面', body['message'])
            upstream_upload.assert_not_called()
            start_worker.assert_called_once()

            task = body['data']['task']
            self.assertEqual(task['status'], 'queued')
            self.assertEqual(task['report_filename'], '实验报告.pdf')
            self.assertEqual(task['attachment_filename'], 'raw.zip')

            # 暂存文件在受控私有目录，无路径穿越，权限 0700/0600
            task_dir = self.staging_root / task['task_id']
            self.assertTrue(task_dir.is_dir())
            self.assertTrue((task_dir / 'report.pdf').is_file())
            self.assertTrue((task_dir / 'attachment.bin').is_file())
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(task_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((task_dir / 'report.pdf').stat().st_mode), 0o600)

            # 后台执行任务
            finished = queue.process_next_task()
            self.assertIsNotNone(finished)
            self.assertEqual(finished['status'], 'succeeded')
            self.assertEqual(finished['report_status'], expected_report_status)
            upstream_upload.assert_called_once()
            args, kwargs = upstream_upload.call_args
            self.assertEqual(args[0], key)
            self.assertEqual(args[3], '实验报告.pdf')
            self.assertEqual(args[4], b'%PDF-1.7\ncontent')
            self.assertEqual(kwargs['attachment'], ('raw.zip', b'PK\x03\x04zip'))
            self.assertTrue(kwargs['web'])

            # 终态立即清理暂存目录与数据库 staging_relpath
            self.assertFalse(task_dir.exists())
            with get_db(self.config) as conn:
                row = conn.execute(
                    'SELECT staging_relpath, active_slot FROM lab_upload_tasks WHERE task_id = ?',
                    (task['task_id'],),
                ).fetchone()
            self.assertEqual(row['staging_relpath'], '')
            self.assertIsNone(row['active_slot'])

    def test_web_submission_requires_evidence_for_this_upload_and_never_resends(self):
        from test_lab_service import COURSE_HTML

        def form(status, filename=''):
            link = f'<a href="/file.pdf">{filename}</a>' if filename else ''
            return SimpleNamespace(url=lab.BASE + '/student/sybgKc.aspx', text=f'''
                <form><table><tr><td>实验报告</td><td><input type="file" name="UpFile">{link}</td></tr>
                <tr><td>状态：{status}</td></tr></table><input type="submit" name="btnSubmit"></form>''')

        empty = form('未提交')
        previous = form('待评阅', '旧报告.pdf')
        renamed = form('待评阅', 'student-实验报告-1449590.pdf')
        success = '<script>alert("上传成功，等待教师评阅");</script>'
        instructions = '<p>系统显示“上传成功，等待教师评阅”才表示报告上传成功</p>'
        for before, after, response, expected in [
            (empty, empty, 'ok', 'unverified'),
            (empty, form('退回', '新文件.pdf'), success, 'unverified'),
            (empty, form('<span>已退回</span>', '新文件.pdf'), success, 'unverified'),
            (empty, form('<span>未提交</span>', '新文件.pdf'), 'ok', 'unverified'),
            (empty, form('待评阅</td><td>上传失败', '新文件.pdf'), 'ok', 'unverified'),
            (empty, SimpleNamespace(url=previous.url, text=renamed.text.replace('状态：待评阅', '提交状态：未提交')),
             'ok', 'unverified'),
            (empty, form('已上传附件', '新文件.pdf'), 'ok', 'unverified'),
            (empty, form('待评阅（上传失败）', '新文件.pdf'), 'ok', 'unverified'),
            (empty, form('无法识别'), 'ok', 'unverified'),
            (empty, form('无法识别', '新文件.pdf'), 'ok', 'unverified'),
            (form('无法识别'), form('待评阅'), 'ok', 'unverified'),
            (form('无法识别'), renamed, 'ok', 'succeeded'),
            (form('待评阅'), form('待评阅'), 'ok', 'unverified'),
            (previous, previous, instructions, 'unverified'),
            (previous, previous, '<script>alert("上传成功，附件上传失败")</script>', 'failed'),
            (previous, previous, '<script>alert("格式错误，上传失败")</script>', 'failed'),
            (previous, previous, success, 'succeeded'),
            (previous, previous, '<script>alert("上传成功！文件大小 5M")</script>', 'succeeded'),
            (previous, renamed, '<script>alert("上传成功！文件大小 5M")</script>', 'succeeded'),
            (empty, form('待评阅'), 'ok', 'succeeded'),
            (empty, renamed, 'ok', 'succeeded'),
            (previous, renamed, 'ok', 'succeeded'),
        ]:
            with self.subTest(before=before.text, after=after.text, response=response):
                key = ('2026001', 'dev-a')
                self._seed_memory_session(key)
                state = lab._states[key]
                listing = SimpleNamespace(url=state['list_url'], text=COURSE_HTML)
                state['page'] = listing
                item = lab.parse_list(state)['items'][0]
                with patch.object(queue, 'start_lab_upload_worker'):
                    task = self._post_upload(task_key=item['task_key']).get_json()['data']['task']
                # 预习报告总是已提交，不能用它证明本次实验报告上传成功。
                with patch.object(lab, '_postback', side_effect=[before, renamed, after]), \
                     patch.object(lab, '_request', side_effect=[SimpleNamespace(url=before.url, text=response), listing]) as network:
                    result = queue.process_next_task()
                    self.assertIsNone(queue.process_next_task())
                self.assertEqual(sum('files' in call.kwargs for call in network.call_args_list), 1)
                self.assertFalse((self.staging_root / task['task_id']).exists())
                self.assertEqual(result['status'], expected)
                if expected == 'failed':
                    self.assertIn('上传失败', result['error_detail'])
                elif expected == 'unverified':
                    self.assertIn('勿重复提交', result['message'])
                    self.assertTrue(result['report_status']['status_read'])

    def test_old_success_with_conflicting_snapshot_is_not_displayed_as_success(self):
        self._seed_memory_session(('2026001', 'dev-a'))
        with patch.object(queue, 'start_lab_upload_worker'):
            task = self._post_upload().get_json()['data']['task']
        for snapshot in ('{"status":"returned","status_read":true}',
                         '{"status":"submitted","site_status":"待评阅（上传失败）","status_read":true}'):
            with get_db(self.config) as conn:
                conn.execute("UPDATE lab_upload_tasks SET status='succeeded', message=?, result_json=? WHERE task_id=?",
                             ('已提交至教务并刷新状态', snapshot, task['task_id']))
            result = queue.get_user_task('2026001', task['task_id'])
            self.assertEqual(result['status'], 'unverified')
            self.assertNotIn('已提交至教务', result['message'])

    def test_duplicate_in_progress_blocked_and_retry_allowed_after_failure(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            first = self._post_upload()
            self.assertEqual(first.status_code, 202)
            first_id = first.get_json()['data']['task']['task_id']

            # 同用户同实验同类型重复提交被原子拒绝，且不遗留多余暂存目录
            dup = self._post_upload()
            self.assertEqual(dup.status_code, 409)
            dup_body = dup.get_json()
            self.assertEqual(dup_body['code'], 'LAB_UPLOAD_IN_PROGRESS')
            self.assertEqual(dup_body['data']['task']['task_id'], first_id)
            self.assertEqual(len(list(self.staging_root.iterdir())), 1)

            # 同一实验的预习报告（不同 kind）允许并行入队
            pre_resp = self._post_upload(kind='pre')
            self.assertEqual(pre_resp.status_code, 202)

            # 模拟实验报告教务拒收失败 -> 清理暂存 + 释放 active_slot
            with patch.object(lab, 'upload', side_effect=lab.LabError('实验站拒绝上传：不支持的格式')):
                failed = queue.process_next_task(task_id=first_id)
            self.assertEqual(failed['status'], 'failed')
            self.assertIn('不支持的格式', failed['error_detail'])
            self.assertFalse((self.staging_root / first_id).exists())

            # 失败后允许重新提交
            retry = self._post_upload()
            self.assertEqual(retry.status_code, 202)
            self.assertNotEqual(retry.get_json()['data']['task']['task_id'], first_id)

    def test_unverified_and_session_expired_outcomes_clean_staging(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            r1 = self._post_upload(kind='report')
            t1 = r1.get_json()['data']['task']['task_id']
            with patch.object(lab, 'upload', side_effect=lab.LabUploadUnverified(lab.UNVERIFIED_UPLOAD)):
                res1 = queue.process_next_task(task_id=t1)
            self.assertEqual(res1['status'], 'unverified')
            self.assertEqual(res1['error_code'], 'LAB_UPLOAD_UNVERIFIED')
            self.assertFalse((self.staging_root / t1).exists())

            r2 = self._post_upload(kind='pre')
            t2 = r2.get_json()['data']['task']['task_id']
            with patch.object(lab, 'upload', side_effect=lab.LabSessionExpired('实验站登录已过期，请重新登录查询')):
                res2 = queue.process_next_task(task_id=t2)
            self.assertEqual(res2['status'], 'failed')
            self.assertEqual(res2['error_code'], 'LAB_SESSION_EXPIRED')
            self.assertFalse((self.staging_root / t2).exists())

    def test_cross_account_isolation_and_dismiss_guards(self):
        key_a = ('2026001', 'dev-a')
        self._seed_memory_session(key_a)
        with patch.object(queue, 'start_lab_upload_worker'):
            task_id = self._post_upload(username='2026001', device='dev-a').get_json()['data']['task']['task_id']

        # 学生 B 无法看到、查看或删除学生 A 的任务
        with patch('auth.get_user_by_device', return_value={'username': '2026002'}):
            list_b = self.client.get('/api/lab/upload-tasks', headers={'X-Device-ID': 'dev-b'})
            self.assertEqual(list_b.status_code, 200)
            self.assertEqual(list_b.get_json()['data']['tasks'], [])
            self.assertEqual(self.client.get(f'/api/lab/upload-tasks/{task_id}', headers={'X-Device-ID': 'dev-b'}).status_code, 404)
            self.assertEqual(self.client.delete(f'/api/lab/upload-tasks/{task_id}', headers={'X-Device-ID': 'dev-b'}).status_code, 404)

        # 学生 A 不能删除进行中任务，也不能用非法 ID 探测
        with patch('auth.get_user_by_device', return_value={'username': '2026001'}):
            self.assertEqual(self.client.get('/api/lab/upload-tasks/..%2Fetc', headers={'X-Device-ID': 'dev-a'}).status_code, 404)
            self.assertEqual(self.client.delete(f'/api/lab/upload-tasks/{task_id}', headers={'X-Device-ID': 'dev-a'}).status_code, 409)

        # 终态后学生 A 可以关闭提示
        with patch.object(lab, 'upload', side_effect=lab.LabError('教务超时')):
            queue.process_next_task(task_id=task_id)
        with patch('auth.get_user_by_device', return_value={'username': '2026001'}):
            deleted = self.client.delete(f'/api/lab/upload-tasks/{task_id}', headers={'X-Device-ID': 'dev-a'})
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(self.client.get(f'/api/lab/upload-tasks/{task_id}', headers={'X-Device-ID': 'dev-a'}).status_code, 404)

    def test_temporary_login_boundary_never_reuses_saved_credentials_and_handles_expiry(self):
        dev = 'temp-dev-1'
        temp_key = ('2026001', ('temporary', dev))
        session_id = 'a' * 32
        future = int(time.time()) + 600
        with get_db(self.config) as conn:
            conn.execute(
                'INSERT INTO temporary_sessions (device_id, session_id, username, expires_at) VALUES (?, ?, ?, ?)',
                (dev, session_id, '2026001', future),
            )
        # 没有内存实验站会话时直接拒绝受理
        with patch.object(queue, 'start_lab_upload_worker'):
            rejected = self._post_upload(device=dev, username='2026001', temporary=True)
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(rejected.get_json()['code'], 'LAB_SESSION_EXPIRED')

        # 存在内存实验站会话时正常受理
        self._seed_memory_session(temp_key)
        with patch.object(queue, 'start_lab_upload_worker'):
            accepted = self._post_upload(device=dev, username='2026001', temporary=True)
            self.assertEqual(accepted.status_code, 202)
            task_id = accepted.get_json()['data']['task']['task_id']

        # 模拟在后台上传开始前，临时会话过期了
        with get_db(self.config) as conn:
            conn.execute('UPDATE temporary_sessions SET expires_at = 0 WHERE device_id = ?', (dev,))

        with patch.object(lab, 'upload') as upstream_upload, \
             patch.object(lab, 'read_credential') as read_cred:
            result = queue.process_next_task(task_id=task_id)

        upstream_upload.assert_not_called()
        read_cred.assert_not_called()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error_code'], 'TEMP_SESSION_EXPIRED')
        self.assertIn('临时登录', result['error_detail'])
        self.assertFalse((self.staging_root / task_id).exists())

    def test_claim_skips_expired_uploads_and_cleanup_releases_slot_at_ttl_boundary(self):
        self._seed_memory_session(('2026001', 'dev-a'))
        with patch.object(queue, 'start_lab_upload_worker'):
            old = self._post_upload().get_json()['data']['task']
            fresh = self._post_upload(kind='pre').get_json()['data']['task']
        now = int(time.time()) + 1
        cutoff = (now - queue.QUEUED_TTL_SECONDS) * 1000
        with get_db(self.config) as conn:
            conn.execute('UPDATE lab_upload_tasks SET created_at = ? WHERE task_id = ?', (cutoff, old['task_id']))
            conn.execute('UPDATE lab_upload_tasks SET created_at = ? WHERE task_id = ?', (cutoff + 1, fresh['task_id']))
        with patch.object(lab, 'upload', side_effect=lab.LabUploadUnverified('待核实')) as upstream:
            self.assertIsNone(queue.process_next_task(task_id=old['task_id'], now=now))
            self.assertEqual(queue.process_next_task(now=now)['task_id'], fresh['task_id'])
            self.assertIsNone(queue.process_next_task(now=now))
            upstream.assert_called_once()
            self.assertEqual(upstream.call_args.args[2], 'pre')
        queue.cleanup_stale_tasks_and_staging(now=now)
        self.assertEqual(queue.get_user_task('2026001', old['task_id'])['error_code'], 'TASK_EXPIRED')
        self.assertFalse((self.staging_root / old['task_id']).exists())

    def test_atomic_claim_rechecks_ttl_after_candidate_selection(self):
        self._seed_memory_session(('2026001', 'dev-a'))
        with patch.object(queue, 'start_lab_upload_worker'):
            task = self._post_upload().get_json()['data']['task']
        created = task['created_at'] / 1000
        deadline = created + queue.QUEUED_TTL_SECONDS
        timestamps = iter([deadline - 1])
        with patch.object(queue.time, 'time', side_effect=lambda: next(timestamps, deadline + 1)):
            self.assertIsNone(queue.claim_next_task(task_id=task['task_id']))
        self.assertEqual(queue.get_user_task('2026001', task['task_id'])['status'], 'queued')

    def test_sqlite_write_lock_crossing_deadline_releases_slot_without_upload(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager

        self._seed_memory_session(('2026001', 'dev-a'))
        with patch.object(queue, 'start_lab_upload_worker'):
            task = self._post_upload().get_json()['data']['task']
        deadline = task['created_at'] + queue.QUEUED_TTL_SECONDS * 1000
        updating = threading.Event()

        @contextmanager
        def trace_db():
            with get_db(self.config) as conn:
                conn.set_trace_callback(lambda sql: updating.set() if sql.startswith('UPDATE lab_upload_tasks') else None)
                yield conn

        with patch.object(queue, 'get_db', trace_db), patch.object(queue, '_now_ms', return_value=deadline - 1) as now, \
             patch.object(lab, 'upload', side_effect=lab.LabUploadUnverified('待核实')) as upload, \
             ThreadPoolExecutor(max_workers=1) as executor:
            with get_db(self.config) as blocker:
                blocker.execute('BEGIN IMMEDIATE')
                future = executor.submit(queue.process_next_task, task_id=task['task_id'])
                self.assertTrue(updating.wait(timeout=3))
                now.return_value = deadline
            self.assertIsNone(future.result(timeout=3))
            upload.assert_not_called()
        with get_db(self.config) as conn:
            row = conn.execute('SELECT * FROM lab_upload_tasks WHERE task_id=?', (task['task_id'],)).fetchone()
        self.assertEqual((row['status'], row['error_code']), ('failed', 'TASK_EXPIRED'))
        self.assertIsNone(row['active_slot'])
        self.assertIsNone(row['lease_until'])
        self.assertFalse((self.staging_root / task['task_id']).exists())

    def test_busy_worker_cleans_at_startup_and_between_tasks_without_waiting_for_empty_queue(self):
        stop = threading.Event()
        events = []

        def process():
            events.append('task')
            if events.count('task') == 3:
                stop.set()
            return {}

        with patch.object(queue, 'process_next_task', side_effect=process), \
             patch.object(queue, 'cleanup_stale_tasks_and_staging', side_effect=lambda: events.append('cleanup')), \
             patch.object(queue.time, 'monotonic', side_effect=[0, 1, queue.CLEANUP_INTERVAL_SECONDS]), \
             patch.object(queue._wake_event, 'wait'):
            queue._worker_loop(stop)
        self.assertEqual(events, ['cleanup', 'task', 'task', 'cleanup', 'task'])

    def test_multi_worker_claim_atomicity_and_stale_recovery_and_orphan_cleanup(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            task_id = self._post_upload().get_json()['data']['task']['task_id']

        # 多线程模拟多 worker 并发抢占同一任务：只能有一方成功
        claimed_results = []
        barrier = threading.Barrier(4)

        def racer():
            barrier.wait()
            claimed_results.append(queue.claim_next_task(task_id=task_id))

        threads = [threading.Thread(target=racer) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [item for item in claimed_results if item is not None]
        self.assertEqual(len(winners), 1)

        # 模拟原 worker 崩溃导致 uploading 租约过期，外加一个孤儿暂存目录
        orphan_dir = self.staging_root / ('f' * 32)
        orphan_dir.mkdir(parents=True, exist_ok=True)
        (orphan_dir / 'report.pdf').write_bytes(b'%PDF-1.7\n')
        old_mtime = time.time() - 120
        os.utime(orphan_dir, (old_mtime, old_mtime))

        future_now = int(time.time()) + queue.TASK_LEASE_SECONDS + 10
        stats = queue.cleanup_stale_tasks_and_staging(now=future_now)
        self.assertEqual(stats['recovered_tasks'], 1)
        self.assertEqual(stats['removed_staging_entries'], 1)
        self.assertFalse((self.staging_root / task_id).exists())
        self.assertFalse(orphan_dir.exists())

        task = queue.get_user_task('2026001', task_id)
        self.assertEqual(task['status'], 'unverified')
        self.assertEqual(task['error_code'], 'LAB_UPLOAD_INTERRUPTED')

    def test_unbind_cancels_queued_tasks_and_cleans_staging(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            task_id = self._post_upload().get_json()['data']['task']['task_id']
        self.assertTrue((self.staging_root / task_id).is_dir())
        lab.remove_credential('2026001')
        self.assertFalse((self.staging_root / task_id).exists())
        task = queue.get_user_task('2026001', task_id)
        self.assertEqual(task['status'], 'failed')
        self.assertEqual(task['error_code'], 'LAB_CREDENTIAL_UNBOUND')

    def test_cleanup_rollback_keeps_staged_report_and_deletion_sees_committed_state(self):
        from contextlib import contextmanager
        self._seed_memory_session(('2026001', 'dev-a'))
        with patch.object(queue, 'start_lab_upload_worker'):
            task = self._post_upload().get_json()['data']['task']['task_id']
        report = self.staging_root / task / 'report.pdf'
        future = int(time.time()) + queue.QUEUED_TTL_SECONDS + 10

        @contextmanager
        def failing_db():
            with get_db() as conn:
                yield conn
                raise RuntimeError('commit failed')

        with patch.object(queue, 'get_db', failing_db), self.assertRaisesRegex(RuntimeError, 'commit failed'):
            queue.cleanup_stale_tasks_and_staging(now=future)
        self.assertTrue(report.is_file())
        self.assertEqual(queue.get_user_task('2026001', task)['status'], 'queued')
        remove = queue._cleanup_staging_dir

        def verify_and_remove(relpath):
            self.assertEqual(queue.get_user_task('2026001', task)['status'], 'failed')
            remove(relpath)

        with patch.object(queue, '_cleanup_staging_dir', side_effect=verify_and_remove) as deleted:
            queue.cleanup_stale_tasks_and_staging(now=future)
            deleted.assert_called_once_with(task)
        self.assertFalse(report.exists())

    def test_mysql_schema_and_sql_normalization_compatibility(self):
        executed = []

        class FakeMySQLConn:
            def execute(self, sql, params=None):
                executed.append(_normalize_mysql_sql(sql))
                return None

        _create_lab_upload_tasks(FakeMySQLConn(), 'mysql')
        create_stmt = executed[0]
        self.assertIn('ENGINE=InnoDB DEFAULT CHARSET=utf8mb4', create_stmt)
        self.assertIn('TINYINT NOT NULL DEFAULT 0', create_stmt)
        # MySQL strict mode forbids DEFAULT on TEXT columns
        self.assertNotRegex(create_stmt, r'TEXT\s+NOT\s+NULL\s+DEFAULT')
        self.assertTrue(any('idx_lab_upload_tasks_active_slot' in stmt for stmt in executed[1:]))

    def test_real_background_worker_thread_completes_async_upload(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        done = threading.Event()

        def slow_upstream(*args, **kwargs):
            time.sleep(0.05)
            done.set()
            return {
                'confirmed': True,
                'status_refreshed': True,
                'message': '文件已发送并已刷新状态，请核对下方文件名与原站状态',
                'listing': {
                    'semester': '2026-2027-1-1',
                    'items': [{'task_key': 'tk-course-a', 'reports': {
                        'report': {'status': 'submitted', 'label': '待评阅', 'file_name': '实验报告.pdf', 'status_read': True}
                    }}],
                },
            }

        with patch.object(lab, 'upload', side_effect=slow_upstream):
            resp = self._post_upload()
            self.assertEqual(resp.status_code, 202)
            task_id = resp.get_json()['data']['task']['task_id']
            self.assertTrue(done.wait(timeout=5.0))
            deadline = time.time() + 3.0
            final_task = None
            while time.time() < deadline:
                final_task = queue.get_user_task('2026001', task_id)
                if final_task['status'] == 'succeeded':
                    break
                time.sleep(0.02)
            self.assertEqual(final_task['status'], 'succeeded')
            self.assertEqual(final_task['report_status']['label'], '待评阅')
            self.assertFalse((self.staging_root / task_id).exists())

    def test_p1_1_sibling_worker_keeps_live_temp_task_and_reaps_dead_pid(self):
        dev = 'temp-dev-multi'
        temp_key = ('2026001', ('temporary', dev))
        session_id = 'b' * 32
        future = int(time.time()) + 600
        with get_db(self.config) as conn:
            conn.execute(
                'INSERT INTO temporary_sessions (device_id, session_id, username, expires_at) VALUES (?, ?, ?, ?)',
                (dev, session_id, '2026001', future),
            )
        self._seed_memory_session(temp_key)
        with patch.object(queue, 'start_lab_upload_worker'):
            resp = self._post_upload(device=dev, username='2026001', temporary=True)
            self.assertEqual(resp.status_code, 202)
            task_id = resp.get_json()['data']['task']['task_id']

        worker_a_pid = os.getpid()
        sibling_pid = worker_a_pid + 1000
        aged_now = int(time.time()) + queue.TEMP_ORPHAN_SECONDS + 15

        # 兄弟存活进程跑清理：不能误杀仍存活的 Worker A 的临时排队任务
        with patch.object(queue.os, 'getpid', return_value=sibling_pid):
            stats = queue.cleanup_stale_tasks_and_staging(now=aged_now)
            self.assertEqual(stats['recovered_tasks'], 0)
            still_queued = queue.get_user_task('2026001', task_id)
            self.assertEqual(still_queued['status'], 'queued')
            self.assertTrue((self.staging_root / task_id).is_dir())

            # 重试命中兄弟进程触发 _recover_stale_active_slot：同样不能误杀，返回 409
            dup = self._post_upload(device=dev, username='2026001', temporary=True)
            self.assertEqual(dup.status_code, 409)
            self.assertEqual(queue.get_user_task('2026001', task_id)['status'], 'queued')

        # 异机任务（worker_host 不同）：本机也不能按 30 秒误杀
        with get_db(self.config) as conn:
            conn.execute("UPDATE lab_upload_tasks SET worker_host = 'other-host' WHERE task_id = ?", (task_id,))
        with patch.object(queue.os, 'getpid', return_value=sibling_pid):
            stats_remote = queue.cleanup_stale_tasks_and_staging(now=aged_now)
            self.assertEqual(stats_remote['recovered_tasks'], 0)
            self.assertEqual(queue.get_user_task('2026001', task_id)['status'], 'queued')

        # 本机原进程已死亡（os.kill 报 ProcessLookupError）：应正确回收并清理暂存
        with get_db(self.config) as conn:
            conn.execute('UPDATE lab_upload_tasks SET worker_host = ? WHERE task_id = ?', (queue._HOST_ID, task_id))
        with patch.object(queue.os, 'getpid', return_value=sibling_pid), \
             patch.object(queue.os, 'kill', side_effect=ProcessLookupError()):
            stats_dead = queue.cleanup_stale_tasks_and_staging(now=aged_now)
            self.assertEqual(stats_dead['recovered_tasks'], 1)
            dead_task = queue.get_user_task('2026001', task_id)
            self.assertEqual(dead_task['status'], 'failed')
            self.assertEqual(dead_task['error_code'], 'TEMP_SESSION_EXPIRED')
            self.assertFalse((self.staging_root / task_id).exists())

    def test_p1_2_unbind_rebind_member_revoke_and_cross_worker_cred_removal(self):
        from cryptography.fernet import Fernet
        from services.user_service import bind_user, unbind_user
        from services.temporary_session_service import save_temporary_session
        from routes.admin_routes import admin_bp

        key = ('2026001', 'dev-a')
        now_iso = datetime.now().isoformat()
        cookie_path = lab._cookie_path(key)
        self._seed_memory_session(key)

        # 场景 A1：queued 状态被 unbind_user 解绑，立刻取消并删暂存
        with patch.object(queue, 'start_lab_upload_worker'):
            t_unbind = self._post_upload().get_json()['data']['task']['task_id']
        self.assertTrue(unbind_user('dev-a'))
        self.assertEqual(queue.get_user_task('2026001', t_unbind)['status'], 'failed')
        self.assertEqual(queue.get_user_task('2026001', t_unbind)['error_code'], 'ACCOUNT_UNBOUND')
        self.assertFalse((self.staging_root / t_unbind).exists())

        # 场景 A1b：bind_user 同设备换绑不同学号，取消旧学号 queued 任务
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            t_rebind = self._post_upload().get_json()['data']['task']['task_id']
        with patch.dict(os.environ, {'URP_CREDENTIAL_KEY': Fernet.generate_key().decode()}), \
             patch('services.urp_service.invalidate_login_cache'):
            bind_user('dev-a', '2026002', 'pw-2')
        self.assertEqual(queue.get_user_task('2026001', t_rebind)['status'], 'failed')
        self.assertEqual(queue.get_user_task('2026001', t_rebind)['error_code'], 'ACCOUNT_UNBOUND')
        self.assertFalse((self.staging_root / t_rebind).exists())

        # 场景 A1c：save_temporary_session 覆盖旧持久绑定，取消旧 queued 任务
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            t_to_temp = self._post_upload().get_json()['data']['task']['task_id']
        with patch('services.temporary_session_service.TEMPORARY_DATA_ROOT', os.path.join(self.tmpdir.name, 'temp_sessions')):
            save_temporary_session('dev-a', '2026002', {'JSESSIONID': 'tmp'}, url='http://urp.example/')
        self.assertEqual(queue.get_user_task('2026001', t_to_temp)['status'], 'failed')
        self.assertEqual(queue.get_user_task('2026001', t_to_temp)['error_code'], 'ACCOUNT_UNBOUND')
        self.assertFalse((self.staging_root / t_to_temp).exists())
        with get_db(self.config) as conn:
            conn.execute('DELETE FROM temporary_sessions WHERE device_id = ?', ('dev-a',))

        # 场景 A2：已抢占进入 uploading 后设备被解绑，execute_claimed_task 复核拒绝上传
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            t_claimed_unbind = self._post_upload().get_json()['data']['task']['task_id']
        claimed = queue.claim_next_task(task_id=t_claimed_unbind)
        self.assertIsNotNone(claimed)
        with get_db(self.config) as conn:
            conn.execute('DELETE FROM users WHERE device_id = ?', ('dev-a',))
        with patch.object(lab, 'upload') as upstream:
            res = queue.execute_claimed_task(claimed)
        upstream.assert_not_called()
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(res['error_code'], 'ACCOUNT_UNBOUND')
        self.assertFalse((self.staging_root / t_claimed_unbind).exists())

        # 场景 B：管理员撤销会员后取消 queued 任务，且已抢占任务在执行前复核拒绝上传
        with get_db(self.config) as conn:
            conn.execute(
                'INSERT OR REPLACE INTO users (device_id, username, password, bind_time) VALUES (?, ?, ?, ?)',
                ('dev-a', '2026001', '', now_iso),
            )
        with patch.object(queue, 'start_lab_upload_worker'):
            t_rev_q = self._post_upload(kind='pre').get_json()['data']['task']['task_id']
            t_rev_u = self._post_upload(kind='report').get_json()['data']['task']['task_id']
        claimed_u = queue.claim_next_task(task_id=t_rev_u)
        admin_app = Flask(__name__)
        admin_app.register_blueprint(admin_bp)
        with patch('auth.get_admin_key', return_value='secret-admin'):
            revoke_resp = admin_app.test_client().post(
                '/api/admin/members/revoke',
                json={'username': '2026001'},
                headers={'X-Admin-Key': 'secret-admin'},
            )
        self.assertEqual(revoke_resp.status_code, 200)
        self.assertEqual(queue.get_user_task('2026001', t_rev_q)['status'], 'failed')
        self.assertEqual(queue.get_user_task('2026001', t_rev_q)['error_code'], 'MEMBER_REQUIRED')
        self.assertFalse((self.staging_root / t_rev_q).exists())
        with patch.object(lab, 'upload') as upstream:
            res_u = queue.execute_claimed_task(claimed_u)
        upstream.assert_not_called()
        self.assertEqual(res_u['status'], 'failed')
        self.assertEqual(res_u['error_code'], 'MEMBER_REQUIRED')
        self.assertFalse((self.staging_root / t_rev_u).exists())

        # 场景 C：多 worker 下 Worker B 解除实验站密码绑定删了凭证与磁盘 Cookie，Worker A 内存仍有 _states 也不得继续上传
        future = (datetime.now() + timedelta(days=30)).isoformat()
        with get_db(self.config) as conn:
            conn.execute(
                'INSERT OR REPLACE INTO memberships (username, member_type, expire_time, create_time) VALUES (?, ?, ?, ?)',
                ('2026001', 'basic', future, now_iso),
            )
        with patch.object(queue, 'start_lab_upload_worker'):
            t_cred = self._post_upload().get_json()['data']['task']['task_id']
        claimed_c = queue.claim_next_task(task_id=t_cred)
        # 模拟 Worker B 清除磁盘 Cookie 与 lab_credentials，但 Worker A 进程内 _states 尚未清空
        cookie_path.unlink(missing_ok=True)
        with patch.object(lab, 'upload') as upstream:
            res_c = queue.execute_claimed_task(claimed_c)
        upstream.assert_not_called()
        self.assertEqual(res_c['status'], 'failed')
        self.assertEqual(res_c['error_code'], 'LAB_SESSION_EXPIRED')
        self.assertNotIn(key, lab._states)
        self.assertFalse((self.staging_root / t_cred).exists())

    def test_p2_3_unique_violation_reads_active_task_in_fresh_transaction(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            first_id = self._post_upload().get_json()['data']['task']['task_id']

        # 模拟 MySQL REPEATABLE READ：当前事务看不到并发新插入行但 INSERT 触发唯一冲突，需在新事务读出
        real_get_db = queue.get_db
        call_index = {'count': 0}

        class StaleSnapshotConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                if 'SELECT * FROM lab_upload_tasks WHERE active_slot = ?' in sql:
                    return type('C', (), {'fetchone': lambda self: None})()
                return self._inner.execute(sql, params)

        from contextlib import contextmanager

        @contextmanager
        def patched_get_db(*args, **kwargs):
            call_index['count'] += 1
            idx = call_index['count']
            with real_get_db(*args, **kwargs) as conn:
                yield StaleSnapshotConn(conn) if idx == 1 else conn

        with patch.object(queue, 'get_db', side_effect=patched_get_db), \
             patch.object(queue, 'start_lab_upload_worker'):
            dup = self._post_upload()
        self.assertEqual(dup.status_code, 409)
        body = dup.get_json()
        self.assertEqual(body['code'], 'LAB_UPLOAD_IN_PROGRESS')
        self.assertIsNotNone(body['data']['task'])
        self.assertEqual(body['data']['task']['task_id'], first_id)

    def test_p2_4_lease_renewal_and_interrupted_detail_and_optimistic_finish(self):
        key = ('2026001', 'dev-a')
        self._seed_memory_session(key)
        with patch.object(queue, 'start_lab_upload_worker'):
            t1 = self._post_upload(kind='report').get_json()['data']['task']['task_id']
        claimed = queue.claim_next_task(task_id=t1)
        initial_lease = claimed['lease_until']

        def slow_upload(*args, **kwargs):
            time.sleep(0.08)
            return {
                'confirmed': True,
                'status_refreshed': True,
                'message': 'ok',
                'listing': {'semester': '2026-2027-1-1', 'items': [
                    {'task_key': 'tk-course-a', 'reports': {'report': {'status': 'submitted', 'label': '待评阅', 'status_read': True}}}
                ]},
            }

        seen_leases = []
        real_renew = getattr(queue, '_renew_task_lease', None)

        def spy_renew(task_id, now_sec=None):
            res = real_renew(task_id, now_sec=now_sec)
            with get_db(self.config) as conn:
                row = conn.execute('SELECT lease_until FROM lab_upload_tasks WHERE task_id = ?', (task_id,)).fetchone()
                if row and row['lease_until']:
                    seen_leases.append(row['lease_until'])
            return res

        self.assertIsNotNone(real_renew, 'expected _renew_task_lease helper for lease heartbeat')
        with patch.object(queue, 'LEASE_RENEW_INTERVAL_SECONDS', 0.02), \
             patch.object(queue, '_renew_task_lease', side_effect=spy_renew), \
             patch.object(lab, 'upload', side_effect=slow_upload):
            queue.execute_claimed_task(claimed)
        self.assertTrue(any(lease >= initial_lease for lease in seen_leases))

        # 租约过期回收后：error_detail 必须包含完整操作引导，且迟到的 _finish_task 不能覆盖终态
        with patch.object(queue, 'start_lab_upload_worker'):
            t2 = self._post_upload(kind='pre').get_json()['data']['task']['task_id']
        queue.claim_next_task(task_id=t2)
        queue.cleanup_stale_tasks_and_staging(now=int(time.time()) + queue.TASK_LEASE_SECONDS + 10)
        interrupted = queue.get_user_task('2026001', t2)
        self.assertEqual(interrupted['status'], 'unverified')
        self.assertIn('请刷新任务或到实验站核对后再决定是否重新提交', interrupted['error_detail'])
        after_late_finish = queue._finish_task(t2, status='succeeded', message='late overwrite')
        self.assertEqual(after_late_finish['status'], 'unverified')

    def test_uwsgi_postfork_registration_and_pid_guard(self):
        import builtins
        import runpy
        import sys
        import types

        root = Path(__file__).resolve().parents[1]
        env = {
            'FLASK_DEBUG': '0',
            'SECRET_KEY': 'synthetic-session-key',
            'ADMIN_KEY': 'synthetic-admin-key',
            'MERCHANT_NUM': 'synthetic-merchant',
            'PAY_SECRET_KEY': 'synthetic-payment-key',
        }
        with patch.dict(os.environ, env), \
             patch('database.init_db'), \
             patch('services.urp_routing_store.initialize_routing_store'), \
             patch('constants.MERCHANT_NUM', env['MERCHANT_NUM']), \
             patch('constants.PAY_SECRET_KEY', env['PAY_SECRET_KEY']):
            loaded = runpy.run_path(str(root / 'app.py'), run_name='offline_uwsgi_test')

        register_postfork = loaded['_register_uwsgi_postfork']
        # _register_uwsgi_postfork looks up start_background_workers in its own globals dict
        fn_globals = register_postfork.__globals__

        # 1. 无 uwsgi 模块时静默忽略
        real_import = builtins.__import__

        def block_uwsgi(name, *args, **kwargs):
            if name in ('uwsgidecorators', 'uwsgi'):
                raise ImportError(f'blocked {name}')
            return real_import(name, *args, **kwargs)

        with patch.dict(sys.modules, {'uwsgidecorators': None, 'uwsgi': None}), \
             patch.object(builtins, '__import__', side_effect=block_uwsgi):
            self.assertFalse(register_postfork())

        # 2. 有 uwsgidecorators.postfork 时注册并可触发 start_background_workers
        registered = []
        fake_decorators = types.ModuleType('uwsgidecorators')
        fake_decorators.postfork = lambda fn: registered.append(fn)
        called = []
        with patch.dict(sys.modules, {'uwsgidecorators': fake_decorators}), \
             patch.dict(fn_globals, {'start_background_workers': lambda: called.append('bg')}):
            self.assertTrue(register_postfork())
            self.assertEqual(len(registered), 1)
            registered[0]()
            self.assertEqual(called, ['bg'])

        # 3. 仅有 uwsgi 模块时链式挂载 uwsgi.post_fork_hook
        hook_order = []
        fake_uwsgi = types.ModuleType('uwsgi')
        fake_uwsgi.post_fork_hook = lambda: hook_order.append('prev')
        with patch.dict(sys.modules, {'uwsgidecorators': None, 'uwsgi': fake_uwsgi}), \
             patch.dict(fn_globals, {'start_background_workers': lambda: hook_order.append('bg')}):
            self.assertTrue(register_postfork())
            fake_uwsgi.post_fork_hook()
            self.assertEqual(hook_order, ['prev', 'bg'])

        # 4. 模拟 prefork 后子进程 PID 变化：start_lab_upload_worker 应为新 PID 启动线程
        started = []

        class DummyThread:
            def __init__(self, target=None, args=(), name=None, daemon=None):
                self._alive = False
                self.name = name
                self.daemon = daemon

            def start(self):
                self._alive = True
                started.append(os.getpid())

            def is_alive(self):
                return self._alive

            def join(self, timeout=None):
                self._alive = False

        queue.stop_lab_upload_worker()
        try:
            with patch.object(queue.threading, 'Thread', DummyThread), \
                 patch.object(queue.os, 'getpid', return_value=1001):
                queue.start_lab_upload_worker()
                queue.start_lab_upload_worker()
                self.assertEqual(len(started), 1)
            with patch.object(queue.threading, 'Thread', DummyThread), \
                 patch.object(queue.os, 'getpid', return_value=1002):
                queue.start_lab_upload_worker()
                self.assertEqual(len(started), 2)
        finally:
            queue.stop_lab_upload_worker()


if __name__ == '__main__':
    unittest.main()
