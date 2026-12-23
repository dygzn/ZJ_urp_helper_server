"""12 项审计缺陷先验失败用例与加固回归测试（全离线，不连教务、不外发）。"""
import base64
import json
import os
import re
import smtplib
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from flask import Flask

import database
from routes.data_routes import data_bp
from routes.grade_alert_routes import grade_alert_bp
from services import config_service, grade_alert_mail, grade_alert_scheduler, grade_alert_service
from services.activity_service import BEIJING_TIME
from services.grade_alert_service import (
    GradeAlertError,
    GradeAlertFetchError,
    GradeSnapshot,
    normalize_grade_items,
)
from services.temporary_session_service import save_temporary_session
from services.user_service import bind_user, unbind_user
from services.wechat_account_service import bind_account as bind_wechat_account, unbind_account as unbind_wechat_account
from urp.login import UpstreamUnavailableMessage


def _extract_code(message):
    match = re.search(r'验证码为：(\d{6})', message.get_content())
    assert match, message.get_content()
    return match.group(1)


def _extract_unsub_url(message):
    header = message.get('List-Unsubscribe', '')
    match = re.search(r'<([^>]+)>', header)
    assert match, header
    return match.group(1)


class _DummyMailbox:
    def __init__(self):
        self.sent = []
        self.side_effect = None
        self._lock = threading.Lock()

    def __call__(self, message, config):
        with self._lock:
            if callable(self.side_effect):
                return self.side_effect(message, config)
            self.sent.append(message)
            return True


class GradeAlertHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.old_cwd = os.getcwd()
        os.chdir(self.root)
        (self.root / 'data').mkdir(exist_ok=True)
        (self.root / 'user_data').mkdir(exist_ok=True)

        self.fernet_key = Fernet.generate_key().decode('ascii')
        self.env_patch = patch.dict(os.environ, {
            'SECRET_KEY': 'hardening-secret-key-0123456789abcdef',
            'URP_CREDENTIAL_KEY': self.fernet_key,
            'GRADE_ALERT_ENABLED': '1',
            'GRADE_ALERT_SMTP_HOST': 'smtp.local.test',
            'GRADE_ALERT_SMTP_PORT': '465',
            'GRADE_ALERT_SMTP_SECURITY': 'ssl',
            'GRADE_ALERT_SMTP_USER': 'alerts@local.test',
            'GRADE_ALERT_SMTP_PASSWORD': 'smtp-app-password-secret',
            'GRADE_ALERT_FROM_EMAIL': 'alerts@local.test',
            'GRADE_ALERT_FROM_NAME': 'URP 教务助手',
            'GRADE_ALERT_UNSUBSCRIBE_SECRET': 'hardening-unsub-secret-0123456789',
        }, clear=False)
        self.env_patch.start()

        self.config_file = str(self.root / 'data' / 'config.json')
        self.db_file = str(self.root / 'data' / 'urp_helper.db')
        self.cfg_patch = patch.object(config_service, 'CONFIG_FILE', self.config_file)
        self.db_patch = patch.object(database, 'DB_FILE', self.db_file)
        self.cfg_patch.start()
        self.db_patch.start()

        config_service.save_config({
            'urp_routing': {
                'transport': 'zerotier',
                'direct_urls': [
                    {'url': 'http://192.168.16.207:9001/', 'enabled': True},
                    {'url': 'http://192.168.16.207:9002/', 'enabled': True},
                ],
            },
            'server_url': 'https://urp.example.edu.cn',
            'semester_start': '2026-09-01',
            'grades_require_member': False,
            'database': {'type': 'sqlite', 'sqlite_path': self.db_file},
        })
        database.init_db()

        self.app = Flask(__name__)
        self.app.secret_key = 'hardening-secret-key-0123456789abcdef'
        database.init_database_connections(self.app)
        self.app.register_blueprint(grade_alert_bp)
        self.app.register_blueprint(data_bp)
        self.client = self.app.test_client()

        self.mailbox = _DummyMailbox()
        self.mail_patch = patch('services.grade_alert_service.send_email', side_effect=self._send_via_mailbox)
        self.mail_patch.start()

        self.mock_grades = {}
        self.urp_calls = []

    def _send_via_mailbox(self, message, *, config=None, transport=None):
        return grade_alert_mail.send_email(message, config=config, transport=transport or self.mailbox)

    def tearDown(self):
        self.mail_patch.stop()
        self.db_patch.stop()
        self.cfg_patch.stop()
        self.env_patch.stop()
        os.chdir(self.old_cwd)
        self.tmpdir.cleanup()

    def _make_fetcher(self):
        def fetcher(username, stored_password, config=None, urp_fetcher=None):
            self.urp_calls.append(username)
            source = self.mock_grades.get(username, [])
            if callable(source):
                return source(username, stored_password, config)
            sem_key = '2026-2027-1'
            items = normalize_grade_items(source, semester_key=sem_key, source='current')
            return GradeSnapshot(semester_key=sem_key, semester_label='2026-2027学年第一学期', items=items, source='current')
        return fetcher

    def _bind_member(self, device_id, username, *, password='pw-secret', days=30):
        bind_user(device_id, username, password)
        if days is not None:
            expire = (datetime.now(BEIJING_TIME) + timedelta(days=days)).replace(tzinfo=None).isoformat()
            with database.get_db() as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO memberships (username, member_type, expire_time, create_time) '
                    'VALUES (?, ?, ?, ?)',
                    (username, 'basic', expire, datetime.now(BEIJING_TIME).replace(tzinfo=None).isoformat()),
                )

    def _enable_user(self, dev, uname, email, *, now_ts=10000, include_scores=False, grades=None):
        self.mock_grades[uname] = [] if grades is None else grades
        grade_alert_service.send_verification_code(
            {'username': uname, 'device_id': dev}, email, mail_transport=self.mailbox, now_ts=now_ts,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': uname, 'device_id': dev},
            email=email,
            code=code,
            consent=True,
            include_scores=include_scores,
            urp_fetcher=self._make_fetcher(),
            now_ts=now_ts + 10,
        )
        return code

    def _write_schedule(self, username, courses):
        path = self.root / 'user_data' / username / 'schedule.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'1': courses}, ensure_ascii=False), encoding='utf-8')

    # ==================== Item 1 ====================
    def test_01_wrong_code_persists_attempts_and_locks_after_max_tries_and_rechecks_expiry_on_consume(self):
        self._bind_member('dev-1', '2415108001')
        grade_alert_service.send_verification_code(
            {'username': '2415108001', 'device_id': 'dev-1'}, 'u1@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        real_code = _extract_code(self.mailbox.sent[-1])
        wrong_code = '000000' if real_code != '000000' else '111111'

        # 连续 5 次错码必须持久扣次，不能回滚成 0；第 6 次连正确码也应被锁拒
        for i in range(5):
            with self.assertRaises(GradeAlertError):
                grade_alert_service.enable_grade_alert(
                    {'username': '2415108001', 'device_id': 'dev-1'},
                    email='u1@example.com', code=wrong_code, consent=True, include_scores=False,
                    urp_fetcher=self._make_fetcher(), now_ts=1010 + i,
                )
        with database.get_db() as conn:
            row = conn.execute('SELECT attempts, used_at FROM grade_alert_verification_codes').fetchone()
        self.assertEqual(row['attempts'], 5)
        self.assertIsNotNone(row['used_at'])

        with self.assertRaises(GradeAlertError):
            grade_alert_service.enable_grade_alert(
                {'username': '2415108001', 'device_id': 'dev-1'},
                email='u1@example.com', code=real_code, consent=True, include_scores=False,
                urp_fetcher=self._make_fetcher(), now_ts=1020,
            )

        # 消费阶段时钟越过 expires_at 时必须拒绝消费
        grade_alert_service.send_verification_code(
            {'username': '2415108001', 'device_id': 'dev-1'}, 'u1@example.com', mail_transport=self.mailbox, now_ts=2000,
        )
        code2 = _extract_code(self.mailbox.sent[-1])
        clock = {'t': 2590}

        def slow_fetch(u, p, c):
            clock['t'] = 2700  # 超过 2000+600=2600 过期时间
            return GradeSnapshot('2026-2027-1', '2026-2027-1', (), 'current')

        with self.assertRaises(GradeAlertError):
            grade_alert_service.enable_grade_alert(
                {'username': '2415108001', 'device_id': 'dev-1'},
                email='u1@example.com', code=code2, consent=True, include_scores=False,
                urp_fetcher=slow_fetch, now_ts=lambda: clock['t'],
            )
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108001'})['state'], 'off')

    # ==================== Item 2 ====================
    def test_02_slow_enable_cannot_overwrite_concurrent_disable_or_unbind_origin_device(self):
        # 2a) 首次授权慢查期间被并发关闭 -> 慢查返回后绝不能覆盖为 active
        self._bind_member('dev-2a', '2415108002')
        grade_alert_service.send_verification_code(
            {'username': '2415108002', 'device_id': 'dev-2a'}, 'u2@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code = _extract_code(self.mailbox.sent[-1])

        def slow_then_disabled(u, p, c):
            grade_alert_service.disable_grade_alert({'username': '2415108002', 'device_id': 'dev-2a'}, now_ts=1015)
            return GradeSnapshot('2026-2027-1', '2026-2027-1', (), 'current')

        with self.assertRaises(GradeAlertError):
            grade_alert_service.enable_grade_alert(
                {'username': '2415108002', 'device_id': 'dev-2a'},
                email='u2@example.com', code=code, consent=True, include_scores=False,
                urp_fetcher=slow_then_disabled, now_ts=1010,
            )
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108002'})['state'], 'off')

        # 2b) 慢查期间原发起设备解绑（即使另有微信绑定）-> 原设备终写必须被拒！
        self._bind_member('dev-2b', '2415108003')
        bind_wechat_account('wx-2b', '2415108003', 'pw-secret')
        grade_alert_service.send_verification_code(
            {'username': '2415108003', 'device_id': 'dev-2b'}, 'u3@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code3 = _extract_code(self.mailbox.sent[-1])

        def slow_then_unbind_dev(u, p, c):
            unbind_user('dev-2b')
            return GradeSnapshot('2026-2027-1', '2026-2027-1', (), 'current')

        with self.assertRaises(GradeAlertError):
            grade_alert_service.enable_grade_alert(
                {'username': '2415108003', 'device_id': 'dev-2b'},
                email='u3@example.com', code=code3, consent=True, include_scores=False,
                urp_fetcher=slow_then_unbind_dev, now_ts=1010,
            )
        with database.get_db() as conn:
            row = conn.execute('SELECT state FROM grade_alert_subscriptions WHERE username=?', ('2415108003',)).fetchone()
        self.assertTrue(row is None or row['state'] != 'active')

        # 2c) 调度慢查期间订阅被禁用 -> 旧查询结果绝不可入队发信或篡改状态
        self._bind_member('dev-2c', '2415108004')
        self._enable_user('dev-2c', '2415108004', 'u4@example.com', now_ts=1000, grades=[])
        self.mailbox.sent.clear()

        def slow_sched_fetch(u, p, c):
            grade_alert_service.disable_grade_alert({'username': '2415108004', 'device_id': 'dev-2c'}, now_ts=2010)
            return GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'score': '90'}], semester_key='2026-2027-1'),
                'current',
            )

        sched_cfg = grade_alert_scheduler.SchedulerConfig(personal_ttl_seconds=60, min_request_interval=0.0, night_start_hour=0, night_end_hour=0)
        grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=slow_sched_fetch, mail_transport=self.mailbox, now_ts=2000,
        )
        self.assertEqual(len(self.mailbox.sent), 0)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108004'})['state'], 'off')

    # ==================== Item 3 ====================
    def test_03_web_switch_account_to_temp_and_concurrent_last_unbind_revoke_atomically(self):
        # 3a) Web 同设备换绑到新学号 -> 旧学号无剩余绑定，必须原子撤权！
        self._bind_member('dev-switch', '2415108010')
        self._enable_user('dev-switch', '2415108010', 'old10@example.com', now_ts=1000)
        bind_user('dev-switch', '2415108011', 'pw-new')
        with database.get_db() as conn:
            st = conn.execute('SELECT state FROM grade_alert_subscriptions WHERE username=?', ('2415108010',)).fetchone()['state']
        self.assertEqual(st, 'unbound')

        # 3b) Web 持久绑定转为临时会话 -> 旧学号无剩余绑定，必须原子撤权！
        self._bind_member('dev-totemp', '2415108012')
        self._enable_user('dev-totemp', '2415108012', 'temp12@example.com', now_ts=1000)
        save_temporary_session('dev-totemp', '2415108012', {'JSESSIONID': 't1'}, url='http://192.168.16.207:9001/')
        with database.get_db() as conn:
            st = conn.execute('SELECT state FROM grade_alert_subscriptions WHERE username=?', ('2415108012',)).fetchone()['state']
        self.assertEqual(st, 'unbound')

        # 3c) Web + 微信并发最后解绑 -> 必须撤权且无异常丢失
        self._bind_member('dev-conc-u', '2415108013')
        bind_wechat_account('wx-conc-u', '2415108013', 'pw-secret')
        self._enable_user('dev-conc-u', '2415108013', 'conc13@example.com', now_ts=1000)

        barrier = threading.Barrier(2)
        def unbind_w():
            barrier.wait()
            unbind_user('dev-conc-u')
        def unbind_x():
            barrier.wait()
            unbind_wechat_account('wx-conc-u')

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1, f2 = pool.submit(unbind_w), pool.submit(unbind_x)
            f1.result()
            f2.result()

        with database.get_db() as conn:
            st = conn.execute('SELECT state FROM grade_alert_subscriptions WHERE username=?', ('2415108013',)).fetchone()['state']
        self.assertEqual(st, 'unbound')

    # ==================== Item 4 ====================
    def test_04_stale_bounce_callback_after_rebind_cannot_pause_new_subscription(self):
        self._bind_member('dev-4', '2415108020')
        self._enable_user('dev-4', '2415108020', 'old20@example.com', now_ts=1000)
        self.mailbox.sent.clear()

        # 先准备好换绑新邮箱的验证码
        grade_alert_service.send_verification_code(
            {'username': '2415108020', 'device_id': 'dev-4'}, 'new20@example.com', mail_transport=self.mailbox, now_ts=1100,
        )
        new_code = _extract_code(self.mailbox.sent[-1])
        self.mailbox.sent.clear()

        # 入队一封发往旧邮箱的通知
        with database.get_db() as conn:
            snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'score': '88'}], semester_key='2026-2027-1'),
                'current',
            )
            grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108020', snap, now_ts=1110)

        # 交接事务内不能同步嵌套另一笔写事务。改用真实的异步 DSN 到达顺序：
        # SMTP 已接收，用户完成换绑，原投递的硬退信回执才到达。
        result = grade_alert_service.deliver_pending_emails(mail_transport=self.mailbox, now_ts=1115)
        self.assertEqual(result['sent'], 1)
        uid = self.mailbox.sent[-1]['X-Grade-Alert-Delivery-ID']
        grade_alert_service.enable_grade_alert(
            {'username': '2415108020', 'device_id': 'dev-4'},
            email='new20@example.com', code=new_code, consent=True, include_scores=False, now_ts=1120,
        )
        self.assertEqual(grade_alert_service.record_external_bounce(
            'old20@example.com', delivery_uid=uid, bounce_type='hard', now_ts=1130), 0)

        st = grade_alert_service.get_alert_status({'username': '2415108020'})
        self.assertEqual(st['state'], 'active')
        self.assertEqual(st['masked_email'], 'ne***@example.com')

    # ==================== Item 5 ====================
    def test_05_score_normalization_placeholder_filter_and_source_switch_strict_semester(self):
        # 85 与 85.0 规范化后应产生一致指纹；空占位应被过滤不触发通知
        i1 = normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'credit': '4.0', 'score': '85'}], semester_key='2026-2027-1')
        i2 = normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'credit': '4', 'score': '85.0'}], semester_key='2026-2027-1')
        self.assertEqual(i1[0].score_hash, i2[0].score_hash)
        self.assertEqual(i1[0].course_key, i2[0].course_key)

        # 空占位过滤：'--', '暂未公布', '' 都不应触发新成绩提醒
        self._bind_member('dev-5', '2415108030')
        self._enable_user('dev-5', '2415108030', 'u30@example.com', now_ts=1000, grades=[])
        self.mailbox.sent.clear()
        with database.get_db() as conn:
            placeholder_snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([
                    {'course_no': '00101', 'course_seq': '01', 'course': '高数', 'score': ''},
                    {'course_no': '00102', 'course_seq': '01', 'course': '英语', 'score': '--'},
                    {'course_no': '00103', 'course_seq': '01', 'course': '体育', 'score': '暂未公布'},
                ], semester_key='2026-2027-1'),
                'current',
            )
            detected, did = grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108030', placeholder_snap, now_ts=1100)
        self.assertEqual(detected, [])
        self.assertIsNone(did)

        # 切源回退到 gradeLnAllAction.do 时：若只有旧学期 2025-2026-2 及旧学期不及格，绝不能拼进当前 2026-2027-1！
        class FakeQuery:
            def __init__(self, url, account):
                self.x = self
            def close(self):
                pass
            def score_current_semester(self):
                raise RuntimeError('本学期成绩查询未打开')
            def get_semesters(self):
                return ['2025-2026学年第二学期']
            def score_by_semester(self, sem):
                return [{'course_no': '99901', 'course_seq': '01', '课程名': '旧学期课', '学分': '3', '成绩': '88'}]
            def score_failed(self):
                return {'current': [{'course_no': '99902', 'course_seq': '01', '课程名': '旧挂科', '学分': '2', '成绩': '45', '考试时间': '20260115'}], 'past': []}

        with patch('services.grade_alert_service._ensure_background_urp_login', return_value='http://192.168.16.207:9001/'), \
             patch('services.grade_alert_service.URP_query', FakeQuery):
            snap = grade_alert_service.fetch_trusted_grade_snapshot('2415108030', 'pw')
        self.assertEqual(snap.semester_key, '2026-2027-1')
        self.assertEqual(snap.items, ())
        self.assertEqual(snap.source, 'unconfirmed')

    # ==================== Item 6 ====================
    def test_06_sentinel_fair_rotation_and_fanout_discovers_other_course(self):
        # A 选 X，B 选 Y，C 同时选 X+Y -> 绝不可连续 4 轮都只选 C，必须轮换到 A 和 B！
        self._bind_member('dev-6a', '2415108041')
        self._bind_member('dev-6b', '2415108042')
        self._bind_member('dev-6c', '2415108043')
        self._write_schedule('2415108041', [{'course_no': '0000X', 'course_seq': '01', '课程名': '课程X'}])
        self._write_schedule('2415108042', [{'course_no': '0000Y', 'course_seq': '01', '课程名': '课程Y'}])
        self._write_schedule('2415108043', [
            {'course_no': '0000X', 'course_seq': '01', '课程名': '课程X'},
            {'course_no': '0000Y', 'course_seq': '01', '课程名': '课程Y'},
        ])
        for dev, u in (('dev-6a', '2415108041'), ('dev-6b', '2415108042'), ('dev-6c', '2415108043')):
            self._enable_user(dev, u, f'{u}@example.com', now_ts=10000)

        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            sentinel_interval_seconds=900, personal_ttl_seconds=999999,
            min_request_interval=0.0, night_start_hour=0, night_end_hour=0,
        )
        rounds = []
        for idx in range(4):
            self.urp_calls.clear()
            grade_alert_scheduler.run_scheduler_tick(
                scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox,
                now_ts=11000 + idx * 1000,
            )
            rounds.append(tuple(self.urp_calls))
        # 不能 4 轮全是 C
        self.assertFalse(all(r == ('2415108043',) for r in rounds), f'轮换饥饿: {rounds}')
        flat = {u for r in rounds for u in r}
        self.assertEqual(flat, {'2415108041', '2415108042', '2415108043'})

        # 定向复查 A（因 X 触发）时，A 同时查出新课 Z -> 也应给选了 Z 的 B 触发定向复查！
        self._write_schedule('2415108041', [
            {'course_no': '0000X', 'course_seq': '01', '课程名': '课程X'},
            {'course_no': '0000Z', 'course_seq': '01', '课程名': '课程Z'},
        ])
        self._write_schedule('2415108042', [
            {'course_no': '0000Y', 'course_seq': '01', '课程名': '课程Y'},
            {'course_no': '0000Z', 'course_seq': '01', '课程名': '课程Z'},
        ])
        # 更新课表文件 mtime，调度器应自动刷新索引！
        self.mailbox.sent.clear()
        with database.get_db() as conn:
            conn.execute(
                '''INSERT OR REPLACE INTO grade_alert_fanout_tasks
                   (username, semester_key, trigger_group_key, trigger_course_key, status, attempt, max_attempts, due_at, created_at, updated_at)
                   VALUES ('2415108041', '2026-2027-1', 'tc:2026-2027-1:0000X:01', 'cno:0000X|01', 'pending', 0, 3, 20000, 20000, 20000)'''
            )
        self.mock_grades['2415108041'] = [
            {'course_no': '0000X', 'course_seq': '01', 'course': '课程X', 'score': '91'},
            {'course_no': '0000Z', 'course_seq': '01', 'course': '课程Z', 'score': '87'},
        ]
        self.mock_grades['2415108042'] = [
            {'course_no': '0000Z', 'course_seq': '01', 'course': '课程Z', 'score': '92'},
        ]
        grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=20000,
        )
        # B 因 Z 被联动触发定向复查并收到提醒
        self.assertIn('2415108042@example.com', {m['To'] for m in self.mailbox.sent})

    # ==================== Item 7 ====================
    def test_07_lost_lease_during_slow_query_refuses_write_and_stops_sending_and_reserves_personal_budget(self):
        self._bind_member('dev-7a', '2415108051')
        self._enable_user('dev-7a', '2415108051', 'u51@example.com', now_ts=1000)
        self.mailbox.sent.clear()

        clock = {'t': 2000}
        def slow_query_loses_lease(u, p, c):
            # 模拟慢查询超过 240s，且另一个 worker 抢走了租约！
            clock['t'] = 2300
            assert grade_alert_scheduler.acquire_lease('grade_alert_scheduler', 'other-worker', lease_seconds=240, now_ts=2300)
            return GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'score': '95'}], semester_key='2026-2027-1'),
                'current',
            )

        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            lease_seconds=240, personal_ttl_seconds=60, min_request_interval=0.0, night_start_hour=0, night_end_hour=0,
        )
        res = grade_alert_scheduler.run_scheduler_tick(
            owner_id='worker-1',
            scheduler_config=sched_cfg,
            urp_fetcher=slow_query_loses_lease,
            mail_transport=self.mailbox,
            now_ts=lambda: clock['t'],
        )
        self.assertTrue(res.get('lease_lost'))
        # 丢租后绝不可写入新基线或发送邮件！
        self.assertEqual(len(self.mailbox.sent), 0)
        with database.get_db() as conn:
            cnt = conn.execute('SELECT COUNT(*) AS n FROM grade_alert_deliveries').fetchone()['n']
        self.assertEqual(cnt, 0)

    # ==================== Item 8 ====================
    def test_08_sending_crash_recovery_distinguishes_unhanded_vs_unknown_smtp_outcome(self):
        self._bind_member('dev-8', '2415108060')
        self._enable_user('dev-8', '2415108060', 'u60@example.com', now_ts=1000)
        self.mailbox.sent.clear()

        # 构造两条租期已过期的 sending 记录：1 条未交接 (claimed)，1 条已交接 SMTP 结果未知 (smtp_dispatched)
        with database.get_db() as conn:
            snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00801', 'course_seq': '01', 'course': '课A', 'score': '90'}], semester_key='2026-2027-1'),
                'current',
            )
            _, d1 = grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108060', snap, now_ts=1100)
            snap2 = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([
                    {'course_no': '00801', 'course_seq': '01', 'course': '课A', 'score': '90'},
                    {'course_no': '00802', 'course_seq': '01', 'course': '课B', 'score': '91'},
                ], semester_key='2026-2027-1'),
                'current',
            )
            _, d2 = grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108060', snap2, now_ts=1105)
            conn.execute(
                "UPDATE grade_alert_deliveries SET status='sending', handoff_stage='claimed', sending_lease_until=1150 WHERE id=?",
                (d1,),
            )
            conn.execute(
                "UPDATE grade_alert_deliveries SET status='sending', handoff_stage='smtp_dispatched', sending_lease_until=1150 WHERE id=?",
                (d2,),
            )

        stats = grade_alert_service.deliver_pending_emails(mail_transport=self.mailbox, now_ts=1200)
        # 未交接的 d1 被恢复并成功发送；SMTP 结果未知的 d2 转为 unknown_outcome，绝不盲目重发！
        self.assertEqual(stats['sent'], 1)
        self.assertEqual(len(self.mailbox.sent), 1)
        self.assertIn('课A', self.mailbox.sent[0].get_content())
        with database.get_db() as conn:
            r2 = conn.execute('SELECT status FROM grade_alert_deliveries WHERE id=?', (d2,)).fetchone()
        self.assertEqual(r2['status'], 'unknown_outcome')

    # ==================== Item 9 ====================
    def test_09_uncertain_probe_keeps_cookie_and_respects_retry_other_route_false(self):
        self._bind_member('dev-9', '2415108070')
        from urp import session_store
        url1 = 'http://192.168.16.207:9001/'
        session_store.save_user_cookies('2415108070', url1, {'JSESSIONID': 'keep-me'})

        # 9a) 探活不确定（login_check_uncertain=True）-> 绝不可删除磁盘 Cookie！
        class UncertainProbeLogin:
            def __init__(self, url, account, password, **kw):
                self.login_check_uncertain = True
                self.x = self
            def close(self):
                pass
            def is_logined(self):
                return False

        with patch('services.grade_alert_service.URP_login', UncertainProbeLogin):
            with self.assertRaises(GradeAlertFetchError) as ctx:
                grade_alert_service._ensure_background_urp_login('2415108070', 'pw-secret')
        self.assertEqual(ctx.exception.kind, 'transient')
        self.assertTrue(session_store.user_cookie_exists('2415108070', url1))

        # 9b) 登录提交后失败返回 retry_other_route=False -> 绝不可换第二条线路重放登录表单！
        session_store.delete_user_cookies('2415108070', url1)
        login_urls = []
        class SubmitTimeoutLogin:
            def __init__(self, url, account, password, **kw):
                self.url = url
                self.login_check_uncertain = False
                self.x = self
            def close(self):
                pass
            def is_logined(self):
                return False
            def login(self):
                login_urls.append(self.url)
                return False, UpstreamUnavailableMessage('超时', reason='timeout', retry_other_route=False), None

        with patch('services.grade_alert_service.URP_login', SubmitTimeoutLogin):
            with self.assertRaises(GradeAlertFetchError):
                grade_alert_service._ensure_background_urp_login('2415108070', 'pw-secret')
        self.assertEqual(len(login_urls), 1)

    # ==================== Item 10 ====================
    def test_10_opaque_unsubscribe_token_https_required_and_no_plaintext_score_when_hidden(self):
        # 10a) 非 HTTPS server_url 必须拒绝发信
        cfg = config_service.get_config()
        cfg['server_url'] = 'http://urp.example.edu.cn'
        config_service.save_config(cfg)
        with self.assertRaises(grade_alert_mail.MailConfigError):
            grade_alert_mail.validate_public_https_url('http://urp.example.edu.cn')
        cfg['server_url'] = 'https://urp.example.edu.cn'
        config_service.save_config(cfg)

        # 10b) 隐藏分数模式下：退订链接使用不透明随机 token（不能解码出学号），且 DB 中不留存明文分数！
        self._bind_member('dev-10', '2415108080')
        self._enable_user('dev-10', '2415108080', 'u80@example.com', now_ts=1000, include_scores=False, grades=[])
        self.mailbox.sent.clear()
        with database.get_db() as conn:
            snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'credit': '4.0', 'score': '93'}], semester_key='2026-2027-1'),
                'current',
            )
            grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108080', snap, now_ts=1100)
        grade_alert_service.deliver_pending_emails(mail_transport=self.mailbox, now_ts=1110)

        unsub_url = _extract_unsub_url(self.mailbox.sent[0])
        self.assertTrue(unsub_url.startswith('https://urp.example.edu.cn/api/grade-alerts/unsubscribe?token='))
        token = unsub_url.split('token=', 1)[1]
        self.assertNotIn('2415108080', token)
        # 检查 token 中即使做 base64 尝试也绝不包含学号
        decoded = base64.urlsafe_b64decode((token + '=' * (-len(token) % 4)).encode('ascii'))
        self.assertEqual(len(decoded), 32)
        self.assertNotIn(b'2415108080', decoded)

        # 隐藏分数时，deliveries.payload_json 与 baselines.score 均不得留存明文分数 '93'
        with database.get_db() as conn:
            del_row = conn.execute('SELECT payload_json FROM grade_alert_deliveries WHERE username=?', ('2415108080',)).fetchone()
            base_row = conn.execute('SELECT score FROM grade_alert_baselines WHERE username=?', ('2415108080',)).fetchone()
        self.assertNotIn('93', del_row['payload_json'])
        self.assertEqual(base_row['score'], '')

    # ==================== Item 11 ====================
    def test_11_migration_skips_ephemeral_tables_and_uses_insert_ignore_for_grade_alerts(self):
        self.assertNotIn('grade_alert_leases', database.MIGRATION_TABLES)
        self.assertNotIn('grade_alert_verification_codes', database.MIGRATION_TABLES)
        self.assertNotIn('grade_alert_unsubscribe_tokens', database.MIGRATION_TABLES)
        self.assertEqual(database._migration_operation('grade_alert_subscriptions'), 'INSERT OR IGNORE')
        self.assertEqual(database._migration_operation('grade_alert_notified_items'), 'INSERT OR IGNORE')
        self.assertEqual(database._migration_operation('grade_alert_deliveries'), 'INSERT OR IGNORE')

    # ==================== Item 12 ====================
    def test_12_smtp_system_error_does_not_count_as_recipient_bounce_and_retries_3_times(self):
        self._bind_member('dev-12', '2415108090')
        self._enable_user('dev-12', '2415108090', 'u90@example.com', now_ts=1000, grades=[])
        self.mailbox.sent.clear()
        with database.get_db() as conn:
            snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00101', 'course_seq': '01', 'course': '高数', 'score': '88'}], semester_key='2026-2027-1'),
                'current',
            )
            _, did = grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108090', snap, now_ts=1100)

        # SMTP 535 认证异常属于系统故障：初发 1 次 + 重试 3 次（5m/15m/45m）= 共 4 次尝试，且不计入用户退信、不暂停订阅！
        attempts = {'n': 0}
        def auth_fail(msg, cfg):
            attempts['n'] += 1
            raise smtplib.SMTPResponseException(535, b'Authentication failed')
        self.mailbox.side_effect = auth_fail

        for ts in (1100, 1405, 2310, 5020):
            grade_alert_service.deliver_pending_emails(mail_transport=self.mailbox, now_ts=ts)

        self.assertEqual(attempts['n'], 4)  # 1 initial + 3 retries!
        with database.get_db() as conn:
            sub = conn.execute('SELECT state, bounce_count FROM grade_alert_subscriptions WHERE username=?', ('2415108090',)).fetchone()
            dlv = conn.execute('SELECT status, bounce_type FROM grade_alert_deliveries WHERE id=?', (did,)).fetchone()
        self.assertEqual(sub['state'], 'active')
        self.assertEqual(sub['bounce_count'], 0)
        self.assertEqual(dlv['status'], 'failed')
        self.assertEqual(dlv['bounce_type'], 'system')


if __name__ == '__main__':
    unittest.main()
