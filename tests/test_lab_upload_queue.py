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
            'confirmed': False,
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
                'confirmed': False,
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


if __name__ == '__main__':
    unittest.main()
