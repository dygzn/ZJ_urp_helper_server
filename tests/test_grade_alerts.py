"""出成绩邮件提醒后台全链路、模拟教务/邮件与并发权限回归测试。

全部在本地临时目录、内存邮件替身与模拟教务下执行，绝不访问真实教务或外发邮件。
"""
import json
import os
import re
import smtplib
import tempfile
import threading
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
from services import config_service, grade_alert_mail, grade_alert_scheduler, grade_alert_service, urp_service
from services.activity_service import BEIJING_TIME
from services.grade_alert_mail import MailPermanentError, MailTemporaryError
from services.grade_alert_service import (
    GradeAlertFetchError,
    GradeSnapshot,
    canonical_course_key,
    normalize_grade_items,
)
from services.temporary_session_service import save_temporary_session
from services.user_service import bind_user, unbind_user
from services.wechat_account_service import bind_account as bind_wechat_account, unbind_account as unbind_wechat_account


def _extract_code(message):
    body = message.get_content()
    match = re.search(r'验证码为：(\d{6})', body)
    assert match, f'无法从邮件正文提取验证码: {body}'
    return match.group(1)


def _extract_unsub_token(message):
    header = message.get('List-Unsubscribe', '')
    match = re.search(r'token=([^&>\s]+)', header)
    assert match, f'缺少 List-Unsubscribe token: {header}'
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


class GradeAlertBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.old_cwd = os.getcwd()
        os.chdir(self.root)
        (self.root / 'data').mkdir(exist_ok=True)
        (self.root / 'user_data').mkdir(exist_ok=True)

        self.fernet_key = Fernet.generate_key().decode('ascii')
        self.env_patch = patch.dict(os.environ, {
            'SECRET_KEY': 'test-secret-key-grade-alerts-0123456789',
            'URP_CREDENTIAL_KEY': self.fernet_key,
            'GRADE_ALERT_ENABLED': '1',
            'GRADE_ALERT_SMTP_HOST': 'smtp.local.test',
            'GRADE_ALERT_SMTP_PORT': '465',
            'GRADE_ALERT_SMTP_SECURITY': 'ssl',
            'GRADE_ALERT_SMTP_USER': 'alerts@local.test',
            'GRADE_ALERT_SMTP_PASSWORD': 'smtp-app-password-secret',
            'GRADE_ALERT_FROM_EMAIL': 'alerts@local.test',
            'GRADE_ALERT_FROM_NAME': 'URP 教务助手',
            'GRADE_ALERT_UNSUBSCRIBE_SECRET': 'unsub-secret-key-0123456789',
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
                'direct_urls': [{'url': 'http://192.168.16.207:9001/', 'enabled': True}],
            },
            'server_url': 'https://urp.local.test',
            'semester_start': '2026-09-01',
            'grades_require_member': False,  # 故意关闭全局查分会员限制，验证提醒独立会员校验
            'database': {'type': 'sqlite', 'sqlite_path': self.db_file},
        })
        database.init_db()

        self.app = Flask(__name__)
        self.app.secret_key = 'test-secret-key-grade-alerts-0123456789'
        database.init_database_connections(self.app)
        self.app.register_blueprint(grade_alert_bp)
        self.app.register_blueprint(data_bp)
        self.client = self.app.test_client()

        self.mailbox = _DummyMailbox()
        self.mail_patch = patch('services.grade_alert_service.send_email', side_effect=self._send_via_mailbox)
        self.mail_patch.start()

        self.mock_grades = {}  # username -> list[dict] or callable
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

    def _bind_member(self, device_id, username, *, password='pw-secret', days=30, member_type='basic'):
        bind_user(device_id, username, password)
        if days is not None:
            expire = (datetime.now(BEIJING_TIME) + timedelta(days=days)).replace(tzinfo=None).isoformat()
            with database.get_db() as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO memberships (username, member_type, expire_time, create_time) '
                    'VALUES (?, ?, ?, ?)',
                    (username, member_type, expire, datetime.now(BEIJING_TIME).replace(tzinfo=None).isoformat()),
                )

    def _write_schedule(self, username, courses):
        path = self.root / 'user_data' / username / 'schedule.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'1': courses}, ensure_ascii=False), encoding='utf-8')

    def _headers(self, device_id, **extra):
        hdrs = {'X-Device-ID': device_id, 'Content-Type': 'application/json'}
        hdrs.update(extra)
        return hdrs

    # ==================== 1. 契约、权限、会员独立限制与 CSRF ====================

    def test_contract_states_and_independent_membership_restriction(self):
        # 1) 未绑定 -> unbound
        res = self.client.get('/api/grade-alerts')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get('Cache-Control'), 'private, no-store')
        data = res.get_json()
        self.assertEqual(set(data.keys()), {'ok', 'state', 'masked_email', 'last_checked_at', 'include_scores', 'message'})
        self.assertTrue(data['ok'])
        self.assertEqual(data['state'], 'unbound')

        # 2) 临时登录 -> unbound 且禁止发码/开启
        save_temporary_session('dev-temp', '2415108001', {'JSESSIONID': 'abc'}, url='http://192.168.16.207:9001/')
        res = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-temp'})
        self.assertEqual(res.get_json()['state'], 'unbound')
        send_res = self.client.post(
            '/api/grade-alerts/send-code',
            headers=self._headers('dev-temp'),
            json={'email': 'temp@example.com'},
        )
        self.assertEqual(send_res.status_code, 403)
        self.assertFalse(send_res.get_json()['ok'])

        # 3) 持久绑定但非会员（即使 grades_require_member=False！）-> nonmember，独立会员限制生效
        self._bind_member('dev-nonmem', '2415108002', days=None)
        res = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-nonmem'})
        self.assertEqual(res.get_json()['state'], 'nonmember')
        send_res = self.client.post(
            '/api/grade-alerts/send-code',
            headers=self._headers('dev-nonmem'),
            json={'email': 'nonmem@example.com'},
        )
        self.assertEqual(send_res.status_code, 403)

        # 4) 有效会员未开启 -> off
        self._bind_member('dev-mem', '2415108003', days=30)
        res = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-mem'})
        self.assertEqual(res.get_json()['state'], 'off')

        # 5) 服务总开关关闭 -> unavailable
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            res = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-mem'})
            self.assertEqual(res.get_json()['state'], 'unavailable')
            send_res = self.client.post(
                '/api/grade-alerts/send-code',
                headers=self._headers('dev-mem'),
                json={'email': 'mem@example.com'},
            )
            self.assertEqual(send_res.status_code, 503)

    def test_csrf_and_content_type_guards(self):
        self._bind_member('dev-csrf', '2415108004', days=30)
        # 表单提交（非 JSON）拦截 415
        res = self.client.post(
            '/api/grade-alerts/send-code',
            headers={'X-Device-ID': 'dev-csrf'},
            data={'email': 'a@example.com'},
        )
        self.assertEqual(res.status_code, 415)

        # 跨站 Origin 拦截 403
        res = self.client.post(
            '/api/grade-alerts/send-code',
            headers=self._headers('dev-csrf', Origin='https://evil.example'),
            json={'email': 'a@example.com'},
        )
        self.assertEqual(res.status_code, 403)

        # Sec-Fetch-Site: cross-site 拦截 403
        res = self.client.post(
            '/api/grade-alerts/disable',
            headers=self._headers('dev-csrf', **{'Sec-Fetch-Site': 'cross-site'}),
            json={},
        )
        self.assertEqual(res.status_code, 403)

        # 同源 Origin 放行
        res = self.client.post(
            '/api/grade-alerts/disable',
            headers=self._headers('dev-csrf', Origin='http://localhost'),
            json={},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.get_json()['ok'])

    # ==================== 2. 验证码限流防重放、首开空基线、失败不启用、安全换绑 ====================

    def test_verification_code_security_rate_limit_and_replay_protection(self):
        self._bind_member('dev-v1', '2415108010', days=30)
        # 非法/头注入邮箱拒绝
        for bad in ('not-an-email', 'a@b.com\r\nBcc:evil@x.com', ''):
            res = self.client.post(
                '/api/grade-alerts/send-code',
                headers=self._headers('dev-v1'),
                json={'email': bad},
            )
            self.assertEqual(res.status_code, 400)

        # 正常发码
        res = self.client.post(
            '/api/grade-alerts/send-code',
            headers=self._headers('dev-v1'),
            json={'email': 'Student@Example.com'},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(self.mailbox.sent), 1)
        code = _extract_code(self.mailbox.sent[0])

        # 数据库不存明文验证码
        with database.get_db() as conn:
            row = conn.execute('SELECT code_hash, email FROM grade_alert_verification_codes').fetchone()
        self.assertNotEqual(row['code_hash'], code)
        self.assertNotIn(code, row['code_hash'])
        self.assertEqual(row['email'], 'student@example.com')

        # 60 秒冷却限流
        res2 = self.client.post(
            '/api/grade-alerts/send-code',
            headers=self._headers('dev-v1'),
            json={'email': 'student@example.com'},
        )
        self.assertEqual(res2.status_code, 429)
        self.assertIn('Retry-After', res2.headers)

        # 未勾选 consent 拒绝开启
        res = self.client.post(
            '/api/grade-alerts/enable',
            headers=self._headers('dev-v1'),
            json={'email': 'student@example.com', 'code': code, 'consent': False, 'include_scores': False},
        )
        self.assertEqual(res.status_code, 400)

        # 首开拉取基线失败 -> 绝不启用！
        self.mock_grades['2415108010'] = lambda u, p, c: (_ for _ in ()).throw(
            GradeAlertFetchError('transient', '上游超时')
        )
        with patch('services.grade_alert_service.fetch_trusted_grade_snapshot', side_effect=self._make_fetcher()):
            res = self.client.post(
                '/api/grade-alerts/enable',
                headers=self._headers('dev-v1'),
                json={'email': 'student@example.com', 'code': code, 'consent': True, 'include_scores': False},
            )
        self.assertEqual(res.status_code, 503)
        self.assertEqual(self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-v1'}).get_json()['state'], 'off')

        # 合法空成绩列表 [] -> 成功建立空基线并启用！
        self.mock_grades['2415108010'] = []
        with patch('services.grade_alert_service.fetch_trusted_grade_snapshot', side_effect=self._make_fetcher()):
            res = self.client.post(
                '/api/grade-alerts/enable',
                headers=self._headers('dev-v1'),
                json={'email': 'student@example.com', 'code': code, 'consent': True, 'include_scores': False},
            )
        self.assertEqual(res.status_code, 200)
        status = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-v1'}).get_json()
        self.assertEqual(status['state'], 'active')
        self.assertEqual(status['masked_email'], 'st***@example.com')
        self.assertFalse(status['include_scores'])

        # 同一验证码重放 -> 拒绝！
        res_replay = self.client.post(
            '/api/grade-alerts/enable',
            headers=self._headers('dev-v1'),
            json={'email': 'student@example.com', 'code': code, 'consent': True, 'include_scores': True},
        )
        self.assertEqual(res_replay.status_code, 400)

    def test_concurrent_code_replay_only_one_wins(self):
        self._bind_member('dev-conc', '2415108011', days=30)
        res = grade_alert_service.send_verification_code(
            {'username': '2415108011', 'device_id': 'dev-conc'},
            'conc@example.com',
            mail_transport=self.mailbox,
            now_ts=1700000000,
        )
        self.assertTrue(res['ok'])
        code = _extract_code(self.mailbox.sent[-1])
        self.mock_grades['2415108011'] = []

        def attempt():
            try:
                grade_alert_service.enable_grade_alert(
                    {'username': '2415108011', 'device_id': 'dev-conc'},
                    email='conc@example.com',
                    code=code,
                    consent=True,
                    include_scores=False,
                    urp_fetcher=self._make_fetcher(),
                    now_ts=1700000010,
                )
                return 'ok'
            except grade_alert_service.GradeAlertError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: attempt(), range(4)))
        self.assertEqual(outcomes.count('ok'), 1)

    def test_safe_rebind_preserves_old_email_on_failure_and_keeps_baseline_on_success(self):
        self._bind_member('dev-rb', '2415108012', days=30)
        self.mock_grades['2415108012'] = [
            {'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'credit': '4.0', 'score': '90'},
        ]
        # 首开绑定旧邮箱
        grade_alert_service.send_verification_code(
            {'username': '2415108012'}, 'old@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        old_code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108012'}, email='old@example.com', code=old_code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )

        # 向新邮箱发码，但提交错码 -> 旧邮箱与 active 状态必须原样保留
        grade_alert_service.send_verification_code(
            {'username': '2415108012'}, 'new@example.com', mail_transport=self.mailbox, now_ts=1100,
        )
        new_code = _extract_code(self.mailbox.sent[-1])
        wrong_code = '000000' if new_code != '000000' else '111111'
        with self.assertRaises(grade_alert_service.GradeAlertError):
            grade_alert_service.enable_grade_alert(
                {'username': '2415108012'}, email='new@example.com', code=wrong_code, consent=True,
                include_scores=True, urp_fetcher=self._make_fetcher(), now_ts=1110,
            )
        status = grade_alert_service.get_alert_status({'username': '2415108012'})
        self.assertEqual(status['state'], 'active')
        self.assertEqual(status['masked_email'], 'ol***@example.com')

        # 正确新码完成换绑 -> 切到新邮箱且不重复发旧成绩
        grade_alert_service.enable_grade_alert(
            {'username': '2415108012'}, email='new@example.com', code=new_code, consent=True,
            include_scores=True, urp_fetcher=self._make_fetcher(), now_ts=1120,
        )
        status = grade_alert_service.get_alert_status({'username': '2415108012'})
        self.assertEqual(status['state'], 'active')
        self.assertEqual(status['masked_email'], 'ne***@example.com')
        self.assertTrue(status['include_scores'])

        # 换绑后旧邮箱退订 token 不得退订新邮箱
        old_token = grade_alert_mail.generate_unsubscribe_token(
            '2415108012', grade_alert_mail.email_hash('old@example.com'),
        )
        ok, _ = grade_alert_service.unsubscribe_by_token(old_token)
        self.assertFalse(ok)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108012'})['state'], 'active')

    # ==================== 3. 合并去重、前导零保留、默认脱敏/自选分数、退信重试、退订 ====================

    def test_merge_dedup_leading_zeros_privacy_retry_bounce_and_unsubscribe(self):
        self.assertEqual(canonical_course_key('00123', '01', '线性代数', '3.0'), 'cno:00123|01')
        self.assertEqual(canonical_course_key('00123', '', '线性代数', '3.0'), 'cno:00123|')
        self.assertEqual(canonical_course_key('', '', '线性代数', '3.0'), 'name:线性代数|3.0')

        # 拒绝未加密明文 SMTP
        with patch.dict(os.environ, {'GRADE_ALERT_SMTP_SECURITY': 'none', 'GRADE_ALERT_SMTP_ALLOW_INSECURE': '0'}):
            self.assertFalse(grade_alert_mail.is_grade_alert_service_available())

        self._bind_member('dev-m1', '2415108020', days=30)
        self.mock_grades['2415108020'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108020'}, 'alice@example.com', mail_transport=self.mailbox, now_ts=2000,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108020'}, email='alice@example.com', code=code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=2010,
        )
        self.mailbox.sent.clear()

        # 一次新增两门课（含前导零）-> 合并为 1 封脱敏邮件，不含分数与学号
        self.mock_grades['2415108020'] = [
            {'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'credit': '4.0', 'score': '95'},
            {'course_no': '00205', 'course_seq': '02', 'course': '大学物理', 'credit': '3.5', 'score': '88'},
        ]
        # 模拟首次临时 451 错误 -> 进入 retry 队列；下次到期重试成功
        attempts = {'n': 0}
        def flaky(msg, cfg):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise smtplib.SMTPResponseException(451, b'Try again later')
            self.mailbox.sent.append(msg)
            return True
        self.mailbox.side_effect = flaky

        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            personal_ttl_seconds=300, sentinel_interval_seconds=300, min_request_interval=0.0,
        )
        r1 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=2500,
        )
        self.assertEqual(r1['detected_items'], 2)
        self.assertEqual(r1['deliveries']['retried'], 1)
        self.assertEqual(len(self.mailbox.sent), 0)

        # 5 分钟后重试发送成功，且只发 1 封合并邮件（无分数、无学号、带 List-Unsubscribe）
        r2 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=2900,
        )
        self.assertEqual(r2['deliveries']['sent'], 1)
        self.assertEqual(len(self.mailbox.sent), 1)
        alert_mail = self.mailbox.sent[0]
        body = alert_mail.get_content()
        self.assertIn('高等数学', body)
        self.assertIn('大学物理', body)
        self.assertNotIn('95', body)
        self.assertNotIn('88', body)
        self.assertNotIn('2415108020', body)
        self.assertEqual(alert_mail['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')

        # 同样成绩再次查分（即使换用 overview 学期格式 "2026-2027学年第一学期"）-> 0 重复发信！
        r3 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=3500,
        )
        self.assertEqual(r3['detected_items'], 0)
        self.assertEqual(len(self.mailbox.sent), 1)

        # 开启自选分数后，新增第 3 门课 -> 邮件包含具体分数
        self.mailbox.side_effect = None
        grade_alert_service.enable_grade_alert(
            {'username': '2415108020'}, email='alice@example.com', code='', consent=True,
            include_scores=True, now_ts=3600,
        )
        self.mock_grades['2415108020'].append(
            {'course_no': '00309', 'course_seq': '03', 'course': '程序设计', 'credit': '3.0', 'score': '97'}
        )
        r4 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=4000,
        )
        self.assertEqual(r4['deliveries']['sent'], 1)
        self.assertIn('97', self.mailbox.sent[-1].get_content())

        # 测试 GET 退订不直接退订（防扫描器），POST 才执行退订
        token = _extract_unsub_token(self.mailbox.sent[-1])
        get_res = self.client.get(f'/api/grade-alerts/unsubscribe?token={token}')
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108020'})['state'], 'active')

        post_res = self.client.post('/api/grade-alerts/unsubscribe', data={'token': token})
        self.assertEqual(post_res.status_code, 200)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108020'})['state'], 'off')

    def test_hard_bounce_pauses_subscription_immediately(self):
        self._bind_member('dev-b1', '2415108021', days=30)
        self.mock_grades['2415108021'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108021'}, 'bounce@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108021'}, email='bounce@example.com', code=code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )
        self.mock_grades['2415108021'] = [
            {'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'credit': '4.0', 'score': '82'},
        ]
        self.mailbox.side_effect = lambda msg, cfg: (_ for _ in ()).throw(
            smtplib.SMTPRecipientsRefused({'bounce@example.com': (550, b'User unknown')})
        )
        sched_cfg = grade_alert_scheduler.SchedulerConfig(personal_ttl_seconds=60, min_request_interval=0.0)
        res = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=1200,
        )
        self.assertEqual(res['deliveries']['bounced'], 1)
        st = grade_alert_service.get_alert_status({'username': '2415108021'})
        self.assertEqual(st['state'], 'paused')
        self.assertIn('硬退信', st['message'])

    # ==================== 4. 绑定/到期/凭据锁号熔断与发信前二次复核 ====================

    def test_unbind_expiry_and_credential_circuit_breakers(self):
        # A) 解绑停查停发；但若微信端仍绑定则保持 active
        self._bind_member('dev-u1', '2415108030', days=30)
        bind_wechat_account('wx-openid-1', '2415108030', 'pw-secret')
        self.mock_grades['2415108030'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108030'}, 'u1@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108030'}, email='u1@example.com', code=code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )
        unbind_user('dev-u1')
        # 微信仍绑定 -> 维持 active
        with database.get_db() as conn:
            self.assertEqual(
                conn.execute('SELECT state FROM grade_alert_subscriptions WHERE username=?', ('2415108030',)).fetchone()['state'],
                'active',
            )
        unbind_wechat_account('wx-openid-1')
        # 双端均解绑 -> 自动置为 unbound
        with database.get_db() as conn:
            self.assertEqual(
                conn.execute('SELECT state FROM grade_alert_subscriptions WHERE username=?', ('2415108030',)).fetchone()['state'],
                'unbound',
            )

        # B) 会员在发信前到期 -> 取消待发邮件并置为 expired，发信 0 封
        self._bind_member('dev-exp', '2415108031', days=30)
        self.mock_grades['2415108031'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108031'}, 'exp@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108031'}, email='exp@example.com', code=code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )
        self.mailbox.sent.clear()
        with database.get_db() as conn:
            snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00999', 'course_seq': '01', 'course': '测试课', 'score': '90'}], semester_key='2026-2027-1'),
                'current',
            )
            grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108031', snap, now_ts=1020)
            # 模拟发信前会员刚过期
            past = (datetime.now(BEIJING_TIME) - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
            conn.execute('UPDATE memberships SET expire_time = ? WHERE username = ?', (past, '2415108031'))

        dstats = grade_alert_service.deliver_pending_emails(mail_transport=self.mailbox, now_ts=1030)
        self.assertEqual(dstats['cancelled'], 1)
        self.assertEqual(len(self.mailbox.sent), 0)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108031'})['state'], 'expired')

        # C) 密码错误 / 锁定 -> 单次即熔断为 relogin，绝不重试
        self._bind_member('dev-lock', '2415108032', days=30)
        self.mock_grades['2415108032'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108032'}, 'lock@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108032'}, email='lock@example.com', code=code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )
        self.urp_calls.clear()
        self.mock_grades['2415108032'] = lambda u, p, c: (_ for _ in ()).throw(
            GradeAlertFetchError('credentials', '学号或密码不正确')
        )
        sched_cfg = grade_alert_scheduler.SchedulerConfig(personal_ttl_seconds=60, min_request_interval=0.0)
        grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=1200,
        )
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108032'})['state'], 'relogin')
        self.assertEqual(self.urp_calls.count('2415108032'), 1)
        # 下一轮不再查询已熔断账号
        grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=1500,
        )
        self.assertEqual(self.urp_calls.count('2415108032'), 1)

    # ==================== 5. 教学班轮换、定向确认、分批复查、个人保底、租约锁、前台复用与隔离 ====================

    def test_teaching_class_rotation_fanout_batch_followup_personal_ttl_and_lease(self):
        # 3 名同教学班学生（A、B、C）选了 (00101, 01)，另外 C 还选了孤立选修课 (09999, 01)
        # D 无课表但同前 7 位班号 2415108；E 为非标准学号 user_e（走个人保底）
        users = [
            ('dev-a', '2415108101', 'a@example.com', [{'course_no': '00101', 'course_seq': '01', '课程名': '高等数学'}]),
            ('dev-b', '2415108102', 'b@example.com', [{'course_no': '00101', 'course_seq': '01', '课程名': '高等数学'}]),
            ('dev-c', '2415108103', 'c@example.com', [
                {'course_no': '00101', 'course_seq': '01', '课程名': '高等数学'},
                {'course_no': '09999', 'course_seq': '01', '课程名': '冷门选修'},
            ]),
            ('dev-d', '2415108104', 'd@example.com', None),
            ('dev-e', 'custom_user_e', 'e@example.com', None),
        ]
        for dev, uname, email, sched in users:
            self._bind_member(dev, uname, days=30)
            if sched is not None:
                self._write_schedule(uname, sched)
            self.mock_grades[uname] = []
            grade_alert_service.send_verification_code(
                {'username': uname}, email, mail_transport=self.mailbox, now_ts=10000,
            )
            code = _extract_code(self.mailbox.sent[-1])
            grade_alert_service.enable_grade_alert(
                {'username': uname}, email=email, code=code, consent=True,
                include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=10010,
            )

        self.mailbox.sent.clear()
        self.urp_calls.clear()

        # 租约锁互斥测试：owner-1 持锁时 owner-2 无法执行
        self.assertTrue(grade_alert_scheduler.acquire_lease('grade_alert_scheduler', 'owner-1', lease_seconds=200, now_ts=11000))
        blocked = grade_alert_scheduler.run_scheduler_tick(
            owner_id='owner-2',
            scheduler_config=grade_alert_scheduler.SchedulerConfig(min_request_interval=0.0),
            urp_fetcher=self._make_fetcher(),
            mail_transport=self.mailbox,
            now_ts=11010,
        )
        self.assertFalse(blocked['acquired_lease'])
        grade_alert_scheduler.release_lease('grade_alert_scheduler', 'owner-1')

        # Tick 1 (t=11000, 距首开 990s >= sentinel_interval=900s, < personal_ttl=21600s)
        # 无人出分时：C 覆盖 2 个教学班，D 覆盖 prefix7:2415108；仅抽查极少数哨兵（<=2），远小于 5 人全查！
        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            sentinel_interval_seconds=900,
            personal_ttl_seconds=21600,
            max_checks_per_tick=12,
            min_request_interval=0.0,
            night_start_hour=0,
            night_end_hour=0,  # 关闭夜间倍增便于精确断言
        )
        t1 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=11000,
        )
        self.assertEqual(t1['sentinel_checks'], 2)
        self.assertEqual(t1['personal_checks'], 0)
        first_sentinels = list(self.urp_calls)
        self.assertIn('2415108103', first_sentinels)  # C 覆盖最多教学班被优先选中

        # Tick 2 (t=12000): 模拟老师开始给 (00101, 01) 录分：
        # A 和 C 已有分，B 尚未录完（分批录分），D 也有分！
        self.mock_grades['2415108101'] = [{'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'score': '91'}]
        self.mock_grades['2415108103'] = [{'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'score': '86'}]
        self.mock_grades['2415108104'] = [{'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'score': '88'}]
        self.urp_calls.clear()

        t2 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=12000,
        )
        # 哨兵轮换到未当过哨兵的 A/B 之一发现出分 -> 同轮触发定向逐人确认，A、C、D 收到各自提醒，B 未出分不误发！
        notified_recipients = {m['To'] for m in self.mailbox.sent}
        self.assertEqual(notified_recipients, {'a@example.com', 'c@example.com', 'd@example.com'})
        self.assertNotIn('b@example.com', notified_recipients)

        # 分批录分尾随复查：15 分钟后 B 录分完成 -> B 在尾随复查中收到提醒！
        self.mock_grades['2415108102'] = [{'course_no': '00101', 'course_seq': '01', 'course': '高等数学', 'score': '94'}]
        self.mailbox.sent.clear()
        t3 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=12950,
        )
        self.assertEqual(t3['fanout_checks'], 1)
        self.assertEqual({m['To'] for m in self.mailbox.sent}, {'b@example.com'})

        # 个人 TTL 硬保底：非标准学号 E（不在任何班组）6 小时后必被保底查分并收到新成绩提醒！
        self.mock_grades['custom_user_e'] = [{'course_no': '08888', 'course_seq': '01', 'course': '独立重修课', 'score': '79'}]
        self.mailbox.sent.clear()
        t4 = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=32000,
        )
        self.assertGreaterEqual(t4['personal_checks'], 1)
        self.assertIn('e@example.com', {m['To'] for m in self.mailbox.sent})

    def test_foreground_active_query_reuse_and_route_isolation(self):
        # 验证后台隔离上下文绝不调用 urp_routing_store.mark_route_unavailable
        with patch('services.urp_routing_store.mark_route_unavailable') as mock_quarantine:
            with urp_service.isolate_background_urp_traffic():
                urp_service.mark_urp_query_route_unavailable('http://192.168.16.207:9001/', 100.0)
            mock_quarantine.assert_not_called()

        # 验证订阅者在前台主动查分：本人不重复收邮件，但免费触发同教学班队友的定向复查！
        import time as _time
        base_ts = int(_time.time())
        self._bind_member('dev-fg1', '2415108201', days=30)
        self._bind_member('dev-fg2', '2415108202', days=30)
        for u in ('2415108201', '2415108202'):
            self._write_schedule(u, [{'course_no': '00555', 'course_seq': '01', '课程名': '数据结构'}])
            self.mock_grades[u] = []
            grade_alert_service.send_verification_code(
                {'username': u}, f'{u}@example.com', mail_transport=self.mailbox, now_ts=base_ts - 100,
            )
            code = _extract_code(self.mailbox.sent[-1])
            grade_alert_service.enable_grade_alert(
                {'username': u}, email=f'{u}@example.com', code=code, consent=True,
                include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=base_ts - 90,
            )
        self.mailbox.sent.clear()

        # 用户 1 在前台主动查询 /api/grades/current 看到了数据结构出分
        live_grades = [{'course_no': '00555', 'course_seq': '01', 'course': '数据结构', 'credit': '4.0', 'score': '93'}]
        with patch('auth.check_login_status', return_value=(True, {})), \
             patch('routes.data_routes.get_current_semester_grades', return_value=live_grades):
            resp = self.client.get('/api/grades/current', headers={'X-Device-ID': 'dev-fg1'})
        self.assertEqual(resp.status_code, 200)

        # 队友 2 已有成绩，下一轮调度应立即通过扇出通知队友 2，而不再打扰刚自己看过的用户 1！
        self.mock_grades['2415108201'] = live_grades
        self.mock_grades['2415108202'] = [{'course_no': '00555', 'course_seq': '01', 'course': '数据结构', 'credit': '4.0', 'score': '89'}]
        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            sentinel_interval_seconds=99999, personal_ttl_seconds=99999, min_request_interval=0.0,
        )
        res = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=base_ts + 20,
        )
        self.assertEqual(res['fanout_checks'], 1)
        self.assertEqual({m['To'] for m in self.mailbox.sent}, {'2415108202@example.com'})

    def test_mysql_schema_and_migration_table_definitions(self):
        # 校验 MySQL DDL 语法生成与 MIGRATION_TABLES 覆盖全部新建表
        executed = []
        class FakeMySQLConn:
            def execute(self, sql, params=None):
                executed.append(sql)
                return self
        database._create_grade_alert_schema(FakeMySQLConn(), 'mysql')
        self.assertEqual(len(executed), 8)
        for sql in executed:
            self.assertIn('ENGINE=InnoDB DEFAULT CHARSET=utf8mb4', sql)
            self.assertNotIn('AUTOINCREMENT', sql)
        for table in (
            'grade_alert_subscriptions', 'grade_alert_verification_codes',
            'grade_alert_baselines', 'grade_alert_courses',
            'grade_alert_deliveries', 'grade_alert_notified_items',
            'grade_alert_fanout_tasks', 'grade_alert_leases',
        ):
            self.assertIn(table, database.MIGRATION_TABLES)

    def test_soft_bounce_threshold_external_bounce_and_eval_access_denied(self):
        # 1) 外部硬退信通知立即暂停订阅
        self._bind_member('dev-extb', '2415108301', days=30)
        self.mock_grades['2415108301'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108301'}, 'extb@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        code = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108301'}, email='extb@example.com', code=code, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )
        affected = grade_alert_service.record_external_bounce('extb@example.com', bounce_type='hard', reason='550 mailbox unavailable')
        self.assertEqual(affected, 1)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108301'})['state'], 'paused')

        # 2) 未评教退避（保持 active 并设置 next_check_after），无权限自动暂停（paused）
        self._bind_member('dev-eval', '2415108302', days=30)
        self._bind_member('dev-deny', '2415108303', days=30)
        for dev, uname in (('dev-eval', '2415108302'), ('dev-deny', '2415108303')):
            self.mock_grades[uname] = []
            grade_alert_service.send_verification_code(
                {'username': uname}, f'{uname}@example.com', mail_transport=self.mailbox, now_ts=1000,
            )
            c = _extract_code(self.mailbox.sent[-1])
            grade_alert_service.enable_grade_alert(
                {'username': uname}, email=f'{uname}@example.com', code=c, consent=True,
                include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
            )
        self.mock_grades['2415108302'] = lambda u, p, c: (_ for _ in ()).throw(
            GradeAlertFetchError('evaluation_required', '未完成教学评估')
        )
        self.mock_grades['2415108303'] = lambda u, p, c: (_ for _ in ()).throw(
            GradeAlertFetchError('access_denied', '无成绩查询权限')
        )
        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            personal_ttl_seconds=60, min_request_interval=0.0, night_start_hour=0, night_end_hour=0,
        )
        grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=1200,
        )
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108302'})['state'], 'active')
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108303'})['state'], 'paused')

    def test_night_slowdown_transient_abort_concurrent_delivery_and_worker_cli(self):
        # 构造 4 名订阅者，全部触发 transient 错 -> 连续 3 次后中止本轮（不打第 4 个）
        for i in range(4):
            uname = f'241510840{i}'
            self._bind_member(f'dev-t{i}', uname, days=30)
            self.mock_grades[uname] = []
            grade_alert_service.send_verification_code(
                {'username': uname}, f'{uname}@example.com', mail_transport=self.mailbox, now_ts=1000,
            )
            c = _extract_code(self.mailbox.sent[-1])
            grade_alert_service.enable_grade_alert(
                {'username': uname}, email=f'{uname}@example.com', code=c, consent=True,
                include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
            )
            self.mock_grades[uname] = lambda u, p, cfg: (_ for _ in ()).throw(
                GradeAlertFetchError('transient', '网络超时')
            )

        self.urp_calls.clear()
        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            personal_ttl_seconds=60, max_checks_per_tick=10, max_consecutive_transient=3,
            min_request_interval=0.0, night_start_hour=0, night_end_hour=7, night_multiplier=3,
        )
        # 北京时间凌晨 02:00（UTC 18:00）-> 夜间降频命中，且 3 次临时错中止
        night_ts = int(datetime(2026, 9, 10, 2, 0, tzinfo=BEIJING_TIME).timestamp())
        res = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=night_ts,
        )
        self.assertTrue(res['night_mode'])
        self.assertTrue(res['aborted_transient'])
        self.assertEqual(len(self.urp_calls), 3)

        # 并发 deliver_pending_emails 仅发送一次
        self._bind_member('dev-cdel', '2415108499', days=30)
        self.mock_grades['2415108499'] = []
        grade_alert_service.send_verification_code(
            {'username': '2415108499'}, 'cdel@example.com', mail_transport=self.mailbox, now_ts=1000,
        )
        c = _extract_code(self.mailbox.sent[-1])
        grade_alert_service.enable_grade_alert(
            {'username': '2415108499'}, email='cdel@example.com', code=c, consent=True,
            include_scores=False, urp_fetcher=self._make_fetcher(), now_ts=1010,
        )
        self.mailbox.sent.clear()
        with database.get_db() as conn:
            snap = GradeSnapshot(
                '2026-2027-1', '2026-2027-1',
                normalize_grade_items([{'course_no': '00777', 'course_seq': '01', 'course': '并发测试课', 'score': '96'}], semester_key='2026-2027-1'),
                'current',
            )
            grade_alert_service.diff_snapshot_and_queue_delivery(conn, '2415108499', snap, now_ts=2000)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: grade_alert_service.deliver_pending_emails(mail_transport=self.mailbox, now_ts=2010),
                range(4),
            ))
        self.assertEqual(sum(r['sent'] for r in results), 1)
        self.assertEqual(len(self.mailbox.sent), 1)

        # worker CLI --once 冒烟检查（关闭开关时快速安全退出）
        from services import grade_alert_worker
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            rc = grade_alert_worker.main(['--once'])
        self.assertEqual(rc, 0)


if __name__ == '__main__':
    unittest.main()
