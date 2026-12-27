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
        self.assertEqual(set(data.keys()), {'ok', 'state', 'masked_email', 'can_disable', 'last_checked_at', 'include_scores', 'message'})
        self.assertTrue(data['ok'])
        self.assertEqual(data['state'], 'unbound')
        self.assertIs(data['can_disable'], False)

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
            self.assertIs(res.get_json()['can_disable'], False)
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

    def test_code_mail_failure_reports_invalidation(self):
        self._bind_member('dev-mail', '2415108010')
        with patch.object(grade_alert_service, 'send_email', side_effect=MailTemporaryError('timeout')):
            response = self.client.post('/api/grade-alerts/send-code', headers=self._headers('dev-mail'),
                                        json={'email': 'student@example.com'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()['code'], 'MAIL_SEND_FAILED')
        self.assertIn('已失效', response.get_json()['message'])

    def test_code_resend_rejects_old_and_accepts_fullwidth_leading_zero(self):
        username = '2415108010'
        self._bind_member('dev-code', username)
        user = {'username': username, 'device_id': 'dev-code'}
        email = 'student@example.com'
        now = grade_alert_service._now_epoch(None)
        with patch.object(grade_alert_service.secrets, 'randbelow', side_effect=[123456, 12345]):
            for ts in (now - grade_alert_service.CODE_COOLDOWN_SECONDS, now):
                grade_alert_service.send_verification_code(user, email, now_ts=ts)
        old, new = map(_extract_code, self.mailbox.sent)
        self.assertEqual(new, '012345')

        def submit(code):
            return self.client.post('/api/grade-alerts/enable', headers=self._headers('dev-code'),
                                    json={'email': email, 'code': code, 'consent': True})

        with patch.object(grade_alert_service, 'fetch_trusted_grade_snapshot', side_effect=self._make_fetcher()):
            self.assertIn('最后一次申请', submit(old).get_json()['message'])
            self.assertIn('6 位数字', submit('①12345').get_json()['message'])
            self.assertEqual(submit(' ０１2３４５ ').status_code, 200)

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
        self.assertEqual(res.get_json()['code'], 'BASELINE_UNAVAILABLE')
        self.assertIn('上游超时', res.get_json()['message'])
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

        with database.get_db() as conn:
            sub = conn.execute('SELECT * FROM grade_alert_subscriptions').fetchone()
            old_token = grade_alert_service.issue_unsubscribe_token(conn, sub['username'], sub['email_hash'], sub['version'])
            conn.execute("UPDATE grade_alert_subscriptions SET bounce_count=2,last_bounce_at='before'")
        self.assertIsNotNone(grade_alert_service.lookup_unsubscribe_token(old_token))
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
        self.assertEqual(self._row(name='2415108012')['bounce_count'], 0)
        self.assertIsNone(self._row(name='2415108012')['last_bounce_at'])
        ok, _ = grade_alert_service.unsubscribe_by_token(old_token)
        self.assertFalse(ok)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108012'})['state'], 'active')

    # ==================== 3. 合并去重、前导零保留、默认脱敏/自选分数、退信重试、退订 ====================

    def test_merge_dedup_leading_zeros_privacy_retry_bounce_and_unsubscribe(self):
        self.assertEqual(canonical_course_key('00123', '01', '线性代数', '3.0'), 'cno:00123|01')
        self.assertEqual(canonical_course_key('00123', '', '线性代数', '3.0'), 'cno:00123|')
        self.assertEqual(canonical_course_key('', '', '线性代数', '3.0'), 'name:线性代数|3')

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
        # 随机退订令牌可能碰巧包含两位数字，正文隐私断言只排除该令牌。
        body = alert_mail.get_content().replace(_extract_unsub_token(alert_mail), '')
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
        with patch('services.grade_alert_service.time.time', return_value=4001):
            get_res = self.client.get(f'/api/grade-alerts/unsubscribe?token={token}')
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(grade_alert_service.get_alert_status({'username': '2415108020'})['state'], 'active')

        with patch('services.grade_alert_service.time.time', return_value=4002):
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

        # 前台主动查分时，本人提醒入队，同时触发同教学班同学的定向复查。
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
        self.assertTrue(resp.get_json()['success'])
        self.assertEqual(self._pending_recipients(), ['2415108201'])
        self.assertEqual(self.mailbox.sent, [])

        # 下一轮调度复查同学 2，两人各收到一封提醒。
        self.mock_grades['2415108201'] = live_grades
        self.mock_grades['2415108202'] = [{'course_no': '00555', 'course_seq': '01', 'course': '数据结构', 'credit': '4.0', 'score': '89'}]
        sched_cfg = grade_alert_scheduler.SchedulerConfig(
            sentinel_interval_seconds=99999, personal_ttl_seconds=99999, min_request_interval=0.0,
        )
        res = grade_alert_scheduler.run_scheduler_tick(
            scheduler_config=sched_cfg, urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox, now_ts=base_ts + 20,
        )
        self.assertEqual(res['fanout_checks'], 1)
        self.assertCountEqual([m['To'] for m in self.mailbox.sent], ['2415108201@example.com', '2415108202@example.com'])

    def test_mysql_schema_and_migration_table_definitions(self):
        # 校验 MySQL DDL 语法生成与 MIGRATION_TABLES 覆盖全部新建表
        executed = []
        class FakeMySQLConn:
            def execute(self, sql, params=None):
                executed.append(sql)
                return self
        database._create_grade_alert_schema(FakeMySQLConn(), 'mysql')
        self.assertEqual(len(executed), 11)
        for sql in executed:
            self.assertIn('ENGINE=InnoDB DEFAULT CHARSET=utf8mb4', sql)
            self.assertNotIn('AUTOINCREMENT', sql)
        for table in (
            'grade_alert_subscriptions',
            'grade_alert_baselines', 'grade_alert_courses',
            'grade_alert_deliveries', 'grade_alert_notified_items',
            'grade_alert_fanout_tasks',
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
        affected = grade_alert_service.block_bounced_email('extb@example.com', reason='550 mailbox unavailable')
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


    def _activate(self, name='alice', courses=(), scores=False):
        self._bind_member(name, name)
        if courses:
            self._write_schedule(name, [{'course_no': no, 'course_seq': '01', '课程名': no} for no in courses])
        user = {'username': name, 'device_id': name}
        address = name + '@example.com'
        grade_alert_service.send_verification_code(user, address, now_ts=1000)
        grade_alert_service.enable_grade_alert(user, email=address, consent=True, include_scores=scores,
            code=_extract_code(self.mailbox.sent[-1]), urp_fetcher=self._make_fetcher(), now_ts=1010)
        self.mailbox.sent.clear()
        self.urp_calls.clear()
        return user

    def _row(self, table='subscriptions', name='alice'):
        with database.get_db() as conn:
            return dict(conn.execute(f'SELECT * FROM grade_alert_{table} WHERE username=?', (name,)).fetchone())

    def _pending_recipients(self):
        with database.get_db() as conn:
            rows = conn.execute("SELECT username FROM grade_alert_deliveries WHERE status='pending'").fetchall()
            return [row['username'] for row in rows]

    def _queue(self, name='alice', course='X'):
        self.mock_grades[name] = [{'course': course, 'course_no': course, 'course_seq': '01', 'score': '85'}]
        with database.get_db() as conn:
            return grade_alert_service.diff_snapshot_and_queue_delivery(
                conn, name, self._make_fetcher()(name, ''), now_ts=1100)[1]

    def _tick(self, now=2000, **opts):
        cfg = grade_alert_scheduler.SchedulerConfig(min_request_interval=0, night_end_hour=0, **opts)
        return grade_alert_scheduler.run_scheduler_tick(scheduler_config=cfg, now_ts=now,
            urp_fetcher=self._make_fetcher(), mail_transport=self.mailbox)

    def test_penalties_survive_errors_on_enable_and_rebind(self):
        for name in ('alice', 'bob'):
            if name == 'bob':
                self._activate(name)
            else:
                self._bind_member(name, name)
            user = {'username': name}
            address = name + 'new@example.com'
            grade_alert_service.send_verification_code(user, address, now_ts=1200)
            code = _extract_code(self.mailbox.sent[-1])
            for attempt in range(7):
                with self.assertRaises(grade_alert_service.GradeAlertError):
                    grade_alert_service.enable_grade_alert(user, email=address, consent=True,
                        code=f'{(int(code)+1)%1000000:06}', urp_fetcher=self._make_fetcher(), now_ts=1210)
            with database.get_db() as conn:
                row = conn.execute('SELECT attempts, used_at FROM grade_alert_verification_codes ORDER BY id DESC').fetchone()
                self.assertEqual(row['attempts'], 5)
                self.assertIsNotNone(row['used_at'])
            with self.assertRaises(grade_alert_service.GradeAlertError):
                grade_alert_service.enable_grade_alert(user, email=address, consent=True,
                    code=code, urp_fetcher=self._make_fetcher(), now_ts=1211)

    def test_slow_activation_rechecks_original_device_clock_and_close(self):
        for name in ('close', 'device', 'expiry', 'member'):
            user = {'username': name, 'device_id': name}
            self._bind_member(name, name)
            self._bind_member(name+'2', name)
            address = name + '@example.com'
            grade_alert_service.send_verification_code(user, address, now_ts=1000)
            clock = [1100]
            def slow(*args):
                if name == 'close':
                    grade_alert_service.disable_grade_alert(user)
                elif name == 'device':
                    unbind_user(name)
                elif name == 'expiry':
                    clock[0] = 1601
                else:
                    with database.get_db() as conn:
                        conn.execute('DELETE FROM memberships WHERE username=?', (name,))
                return self._make_fetcher()(name, '')
            with self.assertRaises(grade_alert_service.GradeAlertError):
                grade_alert_service.enable_grade_alert(user, email=address, consent=True,
                    code=_extract_code(self.mailbox.sent[-1]), urp_fetcher=slow, now_ts=lambda: clock[0])
            self.assertNotEqual(self._row(name=name)['state'], 'active')

    def test_scheduler_discards_changed_version_and_stale_failure(self):
        user = self._activate()
        def changed(*args):
            grade_alert_service.enable_grade_alert(user, email='alice@example.com', consent=True, include_scores=True)
            raise GradeAlertFetchError('credentials', 'obsolete')
        self.mock_grades['alice'] = changed
        self._tick(personal_ttl_seconds=10)
        self.assertEqual(self._row()['state'], 'active')
        def changed_again(*args):
            grade_alert_service.enable_grade_alert(user, email='alice@example.com', consent=True)
            return GradeSnapshot('2026-2027-1', '', normalize_grade_items(
                [{'course':'X','score':85}], semester_key='2026-2027-1'), 'current')
        self.mock_grades['alice'] = changed_again
        self._tick(3000, personal_ttl_seconds=10)
        self.assertEqual(len(self.mailbox.sent), 0)

    def test_account_switch_temporary_concurrent_last_unbind_and_rollback(self):
        for name in ('switch', 'temp', 'last', 'rollback'):
            self._activate(name)
            self._queue(name)
            if name == 'switch':
                bind_user(name, 'other', 'pw')
            elif name == 'temp':
                save_temporary_session(name, name, {'JSESSIONID':'abc'})
            elif name == 'last':
                bind_wechat_account('wx', name, 'pw')
                with ThreadPoolExecutor(2) as pool:
                    futures = [pool.submit(unbind_user, name), pool.submit(unbind_wechat_account, 'wx')]
                    for future in futures:
                        future.result()
            else:
                with patch.object(grade_alert_service, 'handle_account_unbound', side_effect=RuntimeError):
                    with self.assertRaises(RuntimeError):
                        unbind_user(name)
                with database.get_db() as conn:
                    self.assertIsNotNone(conn.execute('SELECT 1 FROM users WHERE device_id=?', (name,)).fetchone())
                continue
            self.assertEqual(self._row(name=name)['state'], 'unbound')
            self.assertEqual(self._row('deliveries', name)['status'], 'cancelled')

    def test_revocation_during_mail_build_prevents_handoff(self):
        user = self._activate(scores=True)
        self._queue()
        build = grade_alert_service.build_grade_alert_email
        def revoke(*args, **kwargs):
            grade_alert_service.disable_grade_alert(user)
            return build(*args, **kwargs)
        with patch.object(grade_alert_service, 'build_grade_alert_email', side_effect=revoke):
            grade_alert_service.deliver_pending_emails(now_ts=1200)
        self.assertEqual(self.mailbox.sent, [])
        self.assertEqual(self._row('deliveries')['status'], 'cancelled')
        self.assertNotIn('"score"', self._row('deliveries')['payload_json'])

    def test_handoff_serializes_with_concurrent_revoke(self):
        user = self._activate()
        self._queue()
        entered, release, started = threading.Event(), threading.Event(), threading.Event()
        def transport(*args):
            entered.set()
            release.wait(3)
        def revoke():
            started.set()
            grade_alert_service.disable_grade_alert(user)
        with ThreadPoolExecutor(2) as pool:
            sending = pool.submit(grade_alert_service.deliver_pending_emails, mail_transport=transport)
            self.assertTrue(entered.wait(2))
            closing = pool.submit(revoke)
            self.assertTrue(started.wait(1))
            try:
                closing.result(timeout=1)
                self.assertFalse(sending.done())
                self.assertEqual(self._row('deliveries')['handoff_stage'],'smtp_dispatched')
            finally:
                release.set()
            sending.result()
            closing.result()
        self.assertEqual(self._row()['state'], 'off')

    def test_switch_source_and_placeholder_normalization(self):
        self.mock_grades['alice'] = [{'course':'Math','credit':'3.0','score':'85'}, {'course':'Blank','score':'--'}]
        self._activate()
        sem = '2026-2027-1'
        with database.get_db() as conn:
            items = normalize_grade_items([{'课程名':'Math','学分':3,'成绩':'85.0','course_no':'001'},
                {'课程名':'Old','成绩':'76'}, {'课程名':'Blank','成绩':'待公布'}], semester_key=sem, source='passed')
            result = grade_alert_service.diff_snapshot_and_queue_delivery(conn,'alice', GradeSnapshot(sem,sem,items,'overview'))
            self.assertEqual(result, ([],None))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM grade_alert_baselines').fetchone()[0], 2)
        self.assertFalse(grade_alert_service.record_active_grade_observation('alice', [{'课程名':'Old','成绩':'76'}],
            semester='2025-2026-2', source='passed')['observed'])
        self.assertFalse(grade_alert_service.record_active_grade_observation('alice', [], source='overview')['observed'])

    def test_overlap_rotation_and_schedule_refresh(self):
        self._activate('alice','XY')
        self._activate('bob','X')
        self._activate('carol','Y')
        rounds = []
        for now in (2000,3000,4000,5000):
            self.urp_calls.clear()
            self._tick(now)
            rounds.append(set(self.urp_calls))
        self.assertEqual(rounds, [{'alice'}, {'bob','carol'}]*2)
        self._write_schedule('bob', [{'course_no':'Z','course_seq':'01','课程名':'Z'}])
        self._tick(6000)
        self.assertEqual(self._row('courses','bob')['course_no'],'Z')
        self._write_schedule('bob', [])
        self._tick(7000)
        with database.get_db() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM grade_alert_courses WHERE username='bob'").fetchone())

    def test_fanout_can_detect_other_course_and_personal_has_budget(self):
        self._activate('alice','X')
        self._activate('bob','XY')
        self._activate('carol','Y')
        self._activate('solo')
        with database.get_db() as conn:
            conn.execute("UPDATE grade_alert_subscriptions SET last_checked_at=NULL WHERE username='solo'")
        grade_alert_service.record_active_grade_observation('alice',
            [{'course':'X','course_no':'X','course_seq':'01','score':'80'}], now_ts=1120)
        self.mock_grades['bob'] = [{'course':'Y','course_no':'Y','course_seq':'01','score':'83'}]
        self._tick(1200, max_checks_per_tick=1)
        self.assertEqual(self.urp_calls,['solo'])
        self._tick(1300)
        self.assertEqual(self.urp_calls,['solo','bob','carol'])
        self.assertEqual(self._row('fanout_tasks','carol')['attempt'],1)

    def test_lost_lease_stops_writes_next_fetch_and_delivery(self):
        self._activate()
        self._activate('bob')
        self._queue('bob')
        self.urp_calls.clear()
        def stolen(*args):
            with database.get_db() as conn:
                conn.execute("UPDATE grade_alert_leases SET owner_id='other'")
            return GradeSnapshot('2026-2027-1','',normalize_grade_items(
                [{'course':'X','score':'90'}],semester_key='2026-2027-1'),'current')
        self.mock_grades['alice'] = stolen
        self._tick(2000, personal_ttl_seconds=10)
        self.assertEqual(self.urp_calls,['alice'])
        self.assertEqual(self.mailbox.sent,[])
        self.assertEqual(self._row('deliveries','bob')['status'],'pending')
        self.assertEqual(self._row()['last_checked_at'],grade_alert_service._now_iso(1010))
        self.assertFalse(grade_alert_scheduler.renew_lease('grade_alert_scheduler','other',now_ts=3000))

    def test_recover_sending_and_reconcile(self):
        self._activate()
        did = self._queue()
        with database.get_db() as conn:
            conn.execute("UPDATE grade_alert_deliveries SET status='sending',handoff_stage='claimed',sending_lease_until=1200")
        self.assertEqual(grade_alert_service.recover_stale_sending_deliveries(now_ts=1201)['reclaimed'],1)
        with database.get_db() as conn:
            conn.execute("UPDATE grade_alert_deliveries SET status='sending',handoff_stage='smtp_dispatched',sending_lease_until=1300")
        grade_alert_service.deliver_pending_emails(now_ts=1400)
        self.assertEqual(self.mailbox.sent,[])
        self.assertEqual(self._row('deliveries')['status'],'unknown_outcome')
        self.assertTrue(grade_alert_service.reconcile_unknown_delivery(did,outcome='confirmed_unsent',now_ts=1500))
        grade_alert_service.deliver_pending_emails(now_ts=1600)
        self.assertEqual(self.mailbox.sent[-1]['X-Grade-Alert-Delivery-ID'],self._row('deliveries')['delivery_uid'])

    def test_login_uncertain_and_no_route_replay(self):
        s = grade_alert_service
        self._bind_member('alice','alice')
        with database.get_db() as conn:
            password = s.has_persistent_binding(conn,'alice')[1]
        with patch.object(s,'urp_login_candidates',return_value=(['https://a.test/','https://b.test/'],None)), \
             patch.object(s,'URP_login') as login, patch.object(s,'delete_user_cookies') as delete, \
             patch.object(s,'user_cookie_exists',return_value=True) as cookie:
            helper = login.return_value
            helper.is_logined.return_value = False
            helper.login_check_uncertain = True
            helper.login.return_value = False,s.UpstreamUnavailableMessage('busy',retry_other_route=False),None
            with self.assertRaises(GradeAlertFetchError):
                s._ensure_background_urp_login('alice', password)
            delete.assert_not_called()
            helper.login.assert_not_called()
            cookie.return_value = False
            with self.assertRaises(GradeAlertFetchError):
                s._ensure_background_urp_login('alice', password)
            self.assertEqual(helper.login.call_count,1)
            helper.login.return_value = False,s._LOGIN_FAILURE_MESSAGES['locked'],None
            for _ in range(3):
                with self.assertRaises(GradeAlertFetchError):
                    s._ensure_background_urp_login('alice', password)
            self.assertEqual(helper.login.call_count,2)

    def test_opaque_token_expiry_and_hidden_payload(self):
        user = self._activate()
        self._queue()
        self.assertEqual(self._row('baselines')['score'],'')
        self.assertNotIn('"score"',self._row('deliveries')['payload_json'])
        grade_alert_service.deliver_pending_emails(now_ts=1200)
        token = _extract_unsub_token(self.mailbox.sent[-1])
        self.assertRegex(token,r'^[A-Za-z0-9_-]{43}$')
        self.assertIsNone(grade_alert_service.lookup_unsubscribe_token(token,now_ts=1200+91*86400))
        grade_alert_service.enable_grade_alert(user,email='alice@example.com',consent=True,include_scores=True)
        self.assertFalse(grade_alert_service.unsubscribe_by_token(token,now_ts=1300)[0])
        for url in ('http://example.com','https://localhost','https://127.0.0.1','https://-bad.test','https://a.test:0'):
            with self.assertRaises(grade_alert_mail.MailConfigError):
                grade_alert_mail.validate_public_https_url(url)

    def test_migration_preserves_target_and_omits_sensitive_transients(self):
        for table in ('grade_alert_subscriptions','grade_alert_deliveries','grade_alert_notified_items'):
            self.assertEqual(database._migration_operation(table),'INSERT OR IGNORE')
        for table in ('grade_alert_verification_codes','grade_alert_leases'):
            self.assertNotIn(table,database.MIGRATION_TABLES)

    def test_smtp_system_failure_exact_backoffs_and_no_bounce(self):
        self._activate()
        self._queue()
        ids = []
        def fail(msg,cfg):
            ids.append(msg['Message-ID'])
            raise smtplib.SMTPDataError(554,b'policy')
        for ts in (1200,1500,2400,5100):
            grade_alert_service.deliver_pending_emails(now_ts=ts,mail_transport=fail)
        self.assertEqual(len(ids),4)
        self.assertEqual(len(set(ids)),1)
        self.assertEqual(self._row()['bounce_count'],0)
        self.assertEqual(self._row()['state'],'active')
        self.assertEqual(self._row('deliveries')['status'],'failed')


    def test_background_login_breaker_stops_first_rejected_password(self):
        s = grade_alert_service
        self._bind_member('baduser','baduser')
        with database.get_db() as conn:
            password = s.has_persistent_binding(conn,'baduser')[1]
        with patch.object(s,'URP_login') as login, patch.object(s,'user_cookie_exists',return_value=False):
            login.return_value.login.return_value = False,s._LOGIN_FAILURE_MESSAGES['credentials'],None
            for _ in range(3):
                with self.assertRaises(GradeAlertFetchError) as failure:
                    s._ensure_background_urp_login('baduser',password)
                self.assertEqual(failure.exception.kind,'credentials')
            self.assertEqual(login.return_value.login.call_count,1)

    def test_overview_real_call_counts_and_date_filter(self):
        s = grade_alert_service
        with patch.object(s,'_ensure_background_urp_login',return_value='https://a.test/'), patch.object(s,'URP_query') as factory:
            query = factory.return_value
            query.score_current_semester.side_effect = RuntimeError('本学期成绩查询未打开')
            query.get_semesters.return_value = ['2025-2026学年第二学期','未知']
            query.score_failed.return_value = {'current': [], 'past': []}
            snap = s.fetch_trusted_grade_snapshot('alice','secret')
            self.assertEqual((snap.source, snap.items), ('unconfirmed', ()))
            query.score_by_semester.assert_not_called()
            query.score_failed.assert_called_once()
            query.score_failed.reset_mock()
            query.get_semesters.return_value.append('2026-2027学年第一学期')
            query.score_by_semester.return_value = [{'课程名':'X','成绩':'85.0','course_no':'001'}]
            query.score_failed.return_value = {'current':[
                {'课程名':'Y','成绩':'45','考试时间':'2026-11-10'},
                {'课程名':'Z','成绩':'45','考试时间':'2024-11-10'},
                {'课程名':'unknown','成绩':'45'}]}
            snap = s.fetch_trusted_grade_snapshot('alice','secret')
            self.assertEqual([item.course_name for item in snap.items],['X','Y'])
            query.score_by_semester.assert_called_once_with('2026-2027学年第一学期')
            query.score_failed.assert_called_once()
            self.assertEqual(query.score_current_semester.call_count,2)

    def test_heartbeat_renews_slow_query_and_expired_owner_fails_closed(self):
        self._activate()
        clock = [2000]
        renewed = threading.Event()
        renew = grade_alert_scheduler.renew_lease
        def observe(*args, **kwargs):
            ok = renew(*args, **kwargs)
            if ok and clock[0] == 2002:
                renewed.set()
            return ok
        def slow(*args):
            clock[0] = 2002
            self.assertTrue(renewed.wait(2))
            clock[0] = 2004
            return GradeSnapshot('2026-2027-1','',(), 'current')
        self.mock_grades['alice'] = slow
        with patch.object(grade_alert_scheduler,'renew_lease',side_effect=observe):
            self._tick(lambda:clock[0],lease_seconds=3, personal_ttl_seconds=5)
        self.assertEqual(self._row()['last_checked_at'], grade_alert_service._now_iso(2004))
        def expired(*args):
            clock[0] += 241
            return GradeSnapshot('2026-2027-1','',(), 'current')
        self.mock_grades['alice'] = expired
        clock[0] = 3000
        self.assertTrue(self._tick(lambda:clock[0],personal_ttl_seconds=5)['lease_lost'])
        self.assertEqual(self._row()['last_checked_at'], grade_alert_service._now_iso(2004))

    def test_revocation_and_stale_external_receipt_after_rebind(self):
        user = self._activate(scores=True)
        self._queue()
        grade_alert_service.deliver_pending_emails(now_ts=1200)
        uid = self._row('deliveries')['delivery_uid']
        grade_alert_service.disable_grade_alert(user)
        grade_alert_service.send_verification_code(user,'alice@example.com',now_ts=1400)
        grade_alert_service.enable_grade_alert(user,email='alice@example.com',consent=True,now_ts=1410,
            code=_extract_code(self.mailbox.sent[-1]),urp_fetcher=self._make_fetcher())
        affected = grade_alert_service.record_external_bounce('alice@example.com',delivery_uid=uid)
        self.assertEqual(affected,0)
        self.assertEqual(self._row()['state'],'active')

    def test_fanout_aliases_and_empty_placeholders(self):
        self._activate('alice','X')
        self._activate('bob','X')
        grade_alert_service.record_active_grade_observation('alice',
            [{'course':'X','course_no':'X','course_seq':'01','score':'80'}],now_ts=1120)
        self.mock_grades['bob'] = [{'course':'X','course_no':'X','score':'--'}]
        self._tick(1200)
        self.assertEqual(self._row('fanout_tasks','bob')['status'],'pending')
        self.assertEqual([m['To'] for m in self.mailbox.sent], ['alice@example.com'])
        self.mock_grades['bob'][0]['score'] = '85.00'
        self._tick(2100)
        self.assertEqual(self._row('fanout_tasks','bob')['status'],'done')
        self.assertEqual(self._row('baselines','bob')['score'],'')
        self.assertEqual([m['To'] for m in self.mailbox.sent], ['alice@example.com', 'bob@example.com'])

    def test_expired_subscription_before_smtp_stops_all_pending(self):
        self._activate()
        self._queue()
        self._queue(course='Y')
        build = grade_alert_service.build_grade_alert_email
        def expire(*args, **kwargs):
            with database.get_db() as conn:
                conn.execute("DELETE FROM memberships WHERE username='alice'")
            return build(*args, **kwargs)
        with patch.object(grade_alert_service,'build_grade_alert_email',side_effect=expire):
            grade_alert_service.deliver_pending_emails(now_ts=1200)
        self.assertEqual(self._row()['state'],'expired')
        self.assertFalse(self.mailbox.sent)
        with database.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM grade_alert_deliveries WHERE status='cancelled'").fetchone()[0],2)


    def test_schedule_rollover_never_relabels_unchanged_old_cache(self):
        self._activate('alice','X')
        cfg = config_service.get_config()
        cfg['semester_start'] = '2027-03-01'
        config_service.save_config(cfg)
        self._tick(1100)
        self._tick(1200)
        with database.get_db() as conn:
            self.assertFalse(conn.execute('SELECT 1 FROM grade_alert_courses').fetchone())
        self._write_schedule('alice',[{'课程名':'Y','course_no':'Y','course_seq':'02'}])
        self._tick(1300)
        self.assertEqual(self._row('courses')['semester_key'],'2026-2027-2')
        self.assertEqual(self._row('courses')['course_no'],'Y')

    def test_legacy_private_scores_removed_and_retention_runs(self):
        self._activate()
        self._queue()
        with database.get_db() as conn:
            conn.execute("UPDATE grade_alert_baselines SET score='85'")
            conn.execute('UPDATE grade_alert_deliveries SET payload_json=?',
                         (json.dumps({'items':[{'course_name':'X','score':'85'}]}),))
        database.init_db()
        self.assertEqual(self._row('baselines')['score'],'')
        self.assertNotIn('"score"', self._row('deliveries')['payload_json'])
        grade_alert_service.deliver_pending_emails(now_ts=1300)
        self.assertEqual(grade_alert_service.cleanup_grade_alert_records(now_ts=1300+31*86400)['deliveries'],1)

    def test_missing_semester_anchors_require_independent_empty_grade_pages(self):
        s = grade_alert_service
        with patch.object(s, '_ensure_background_urp_login', return_value='https://a.test/'), \
             patch.object(s, 'URP_query') as factory:
            query = factory.return_value
            query.score_current_semester.side_effect = RuntimeError('本学期成绩查询未打开')
            query.get_semesters.side_effect = s.GradePageError(page_type='missing_semesters')
            query.score_failed.return_value = {'current': [], 'past': []}
            query.score_gpa.return_value = {'学期绩点明细': [], '学分绩点': '0.00'}
            self.assertTrue(s.fetch_trusted_grade_snapshot('alice', 'pw').waiting_for_term)
            query.score_gpa.return_value['学分绩点'] = '3.45'
            with self.assertRaises(GradeAlertFetchError):
                s.fetch_trusted_grade_snapshot('alice', 'pw')
            query.score_gpa.reset_mock()
            query.score_failed.return_value = {'current': [{}], 'past': []}
            with self.assertRaises(GradeAlertFetchError):
                s.fetch_trusted_grade_snapshot('alice', 'pw')
            query.score_gpa.assert_not_called()
            query.score_failed.reset_mock()
            query.get_semesters.side_effect = s.GradePageError(page_type='truncated_grade_page')
            with self.assertRaises(GradeAlertFetchError):
                s.fetch_trusted_grade_snapshot('alice', 'pw')
            query.score_failed.assert_not_called()

    def test_waiting_for_first_result_does_not_exhaust_scheduler_failure_budget(self):
        for name in ('alice', 'bob', 'carol', 'dave'):
            self.mock_grades[name] = lambda *args: GradeSnapshot('2026-2027-1', '', (), 'unconfirmed')
            self._activate(name)
        result = self._tick(90000)
        self.assertFalse(result['aborted_transient'])
        self.assertEqual(result['personal_checks'], 4)
        self.assertEqual(self._row()['last_checked_at'], grade_alert_service._now_iso(90000))
        self.assertIsNone(self._row()['next_check_after'])
        self.assertFalse(self.mailbox.sent)

    def test_waiting_classmate_recheck_backs_off_and_finishes(self):
        self._activate('alice', 'X')
        self.mock_grades['bob'] = lambda *args: GradeSnapshot('2026-2027-1', '', (), 'unconfirmed')
        self._activate('bob', 'X')
        grade_alert_service.record_active_grade_observation('alice',
            [{'course':'X','course_no':'X','course_seq':'01','score':'80'}], now_ts=1120)
        self.assertEqual(self._tick(1200)['fanout_checks'], 1)
        task = self._row('fanout_tasks', 'bob')
        self.assertEqual((task['attempt'], task['due_at']), (1, 2100))
        self.assertEqual(self._tick(1500)['fanout_checks'], 0)
        self.assertEqual(self._tick(2100)['fanout_checks'], 1)
        self.assertEqual(self._tick(4800)['fanout_checks'], 1)
        self.assertEqual(self._row('fanout_tasks', 'bob')['status'], 'done')
        self.assertEqual([m['To'] for m in self.mailbox.sent], ['alice@example.com'])

    def test_unconfirmed_first_open_delivers_first_current_and_overview_results(self):
        s = grade_alert_service
        sem = '2026-2027-1'
        with patch.object(s, '_ensure_background_urp_login', return_value='https://a.test/'), \
             patch.object(s, 'URP_query') as factory:
            query = factory.return_value
            query.score_current_semester.side_effect = RuntimeError('本学期成绩查询未打开')
            query.get_semesters.side_effect = [['2025-2026学年第二学期'], []]
            query.score_failed.return_value = {'current': [], 'past': []}
            for name in ('alice', 'bob'):
                self._bind_member(name, name)
                headers = self._headers(name)
                email = name + '@example.com'
                sent = self.client.post('/api/grade-alerts/send-code', headers=headers, json={'email': email})
                self.assertEqual(sent.status_code, 200, sent.get_json())
                code = _extract_code(self.mailbox.sent.pop())
                response = self.client.post('/api/grade-alerts/enable', headers=headers,
                    json={'email': email, 'code': code, 'consent': True})
                self.assertEqual(response.status_code, 200, response.get_json())
                self.assertIn('首门成绩', response.get_json()['message'])
                self.assertEqual(self.client.get('/api/grade-alerts', headers=headers).get_json()['state'], 'active')
                self.assertEqual(self._row(name=name)['baseline_semester'], sem)
                self.assertIsNotNone(self._row('verification_codes', name)['used_at'])
            query.score_by_semester.assert_not_called()
            self.assertEqual(query.score_failed.call_count, 2)
        with database.get_db() as conn:
            self.assertIsNone(conn.execute('SELECT 1 FROM grade_alert_baselines').fetchone())
            self.assertIsNone(conn.execute('SELECT 1 FROM grade_alert_deliveries').fetchone())

        grades = [{'course': '高等数学', 'score': '91'}, {'course': '大学物理', 'score': '82'}]
        self.mock_grades['alice'] = grades
        items = normalize_grade_items(grades, semester_key=sem, source='passed')
        self.mock_grades['bob'] = lambda *args: GradeSnapshot(sem, sem, items, 'overview')
        now = s._now_epoch() + 90000
        self.assertEqual(self._tick(now)['deliveries']['sent'], 2)
        self.assertEqual(self._tick(now + 90000)['deliveries']['sent'], 0)
        self.assertCountEqual([m['To'] for m in self.mailbox.sent], ['alice@example.com', 'bob@example.com'])
        for message in self.mailbox.sent:
            self.assertIn('高等数学', message.get_content())
            self.assertIn('大学物理', message.get_content())

    def test_first_result_can_be_failed_even_if_passed_overview_is_previous_term(self):
        s = grade_alert_service
        term = '2025-2026学年第二学期'
        old = {'课程名': '往年挂科', '成绩': '45', '考试时间': '2025-11-01'}
        first = {'课程名': '本学期课程', '成绩': '52', '考试时间': '2026-11-01'}
        self.mock_grades['alice'] = lambda *args: GradeSnapshot('2026-2027-1', '', (), 'unconfirmed')
        self._activate()
        with patch.object(s, '_ensure_background_urp_login', return_value='https://a.test/'), \
             patch.object(s, 'URP_query') as factory:
            query = factory.return_value
            query.score_current_semester.side_effect = RuntimeError('本学期成绩查询未打开')
            query.get_semesters.return_value = [term]
            query.score_failed.return_value = {'current': [old, first]}
            snap = s.fetch_trusted_grade_snapshot('alice', 'pw')
            query.score_by_semester.assert_not_called()
            self.assertEqual([i.course_name for i in snap.items], ['本学期课程'])
            query.get_semesters.return_value = ['2026-2027学年第一学期']
            query.score_by_semester.return_value = [dict(first, 成绩='--')]
            with_placeholder = s.fetch_trusted_grade_snapshot('alice', 'pw')
            self.assertEqual(with_placeholder.items, snap.items)
            query.get_semesters.side_effect = s.GradePageError(page_type='missing_semesters')
            without_anchors = s.fetch_trusted_grade_snapshot('alice', 'pw')
            self.assertEqual(without_anchors.items, snap.items)
        self.mock_grades['alice'] = self.mock_grades['bob'] = lambda *args: snap
        self._activate('bob')
        for name, expected in [('alice', 1), ('bob', 0)]:
            result = s.record_active_grade_observation(name, [{'course':'往年及格','score':'90'}],
                source='overview', semester=term, failed_items=[old, first], now_ts=1200)
            self.assertEqual(result['new_count'], expected)
        self._tick(90000)
        self.assertEqual([m['To'] for m in self.mailbox.sent], ['alice@example.com'])
        self.assertNotIn('往年', self.mailbox.sent[0].get_content())

    def test_unconfirmed_first_open_requires_verified_empty_current_semester(self):
        s = grade_alert_service
        self._bind_member('device', 'alice')
        user = {'username': 'alice', 'device_id': 'device'}
        s.send_verification_code(user, 'alice@example.com', now_ts=1000)
        code = _extract_code(self.mailbox.sent.pop())

        def enable(submitted=code, fetcher=None):
            s.enable_grade_alert(user, email='alice@example.com', consent=True, code=submitted,
                                 urp_fetcher=fetcher, now_ts=1010)

        with patch.object(s, '_ensure_background_urp_login', return_value='https://a.test/'), \
             patch.object(s, 'URP_query') as factory:
            with self.assertRaises(s.GradeAlertError) as wrong:
                enable(f'{(int(code) + 1) % 1000000:06}')
            self.assertEqual(wrong.exception.code, 'CODE_MISMATCH')
            factory.assert_not_called()
            query = factory.return_value
            query.score_current_semester.side_effect = RuntimeError('本学期成绩查询未打开')
            for exc, error in [(TimeoutError(), 'BASELINE_UNAVAILABLE'),
                               (s.GradeEvaluationRequiredError(), 'EVALUATION_REQUIRED')]:
                query.get_semesters.side_effect = exc
                with self.assertRaises(s.GradeAlertError) as failure:
                    enable()
                self.assertEqual(failure.exception.code, error)

        sem = '2026-2027-1'
        items = normalize_grade_items([{'course': 'X', 'score': '85'}], semester_key=sem)
        for key, rows in [('2025-2026-2', ()), ('', ()), (sem, items)]:
            with self.subTest(key=key):
                with self.assertRaises(s.GradeAlertError) as invalid:
                    enable(fetcher=lambda *args: GradeSnapshot(key, '', rows, 'unconfirmed'))
                self.assertEqual(invalid.exception.code, 'BASELINE_UNAVAILABLE')
        self.assertEqual(s.get_alert_status(user)['state'], 'off')
        self.assertIsNone(self._row('verification_codes')['used_at'])

    def test_unconfirmed_first_foreground_result_excludes_history_and_deduplicates_background(self):
        s = grade_alert_service
        sem = '2026-2027-1'
        self.mock_grades['alice'] = lambda *args: GradeSnapshot(sem, '', (), 'unconfirmed')
        self._activate()
        before = self._row()
        old = [{'course': '往年课程', 'score': '66'}]
        result = s.record_active_grade_observation('alice', old, semester='2025-2026-2',
                                                   source='overview', now_ts=1100)
        self.assertFalse(result['observed'])
        grades = [{'course': '数据结构', 'score': '85'}]
        result = s.record_active_grade_observation('alice', grades, semester=sem, source='overview',
            failed_items=[{'课程名': '往年挂科', '成绩': '45', '考试时间': '2025-11-10'}], now_ts=1200)
        self.assertEqual(result['new_count'], 1)
        self.assertEqual(self._pending_recipients(), ['alice'])
        self.assertEqual(self._row()['baseline_source'], before['baseline_source'])
        self.assertEqual(self._row()['last_checked_at'], before['last_checked_at'])
        self.mock_grades['alice'] = grades
        self.assertEqual(self._tick(90000)['personal_checks'], 1)
        self.assertEqual(len(self.mailbox.sent), 1)
        body = self.mailbox.sent[0].get_content()
        self.assertIn('数据结构', body)
        self.assertNotIn('往年', body)

    def test_ambiguous_transport_disconnect_requires_reconciliation(self):
        self._activate()
        self._queue()
        calls = []
        def disconnect(msg, cfg):
            calls.append(msg['Message-ID'])
            raise smtplib.SMTPServerDisconnected('DATA response lost')
        for ts in (1200,2000):
            grade_alert_service.deliver_pending_emails(now_ts=ts,mail_transport=disconnect)
        self.assertEqual(self._row('deliveries')['status'],'unknown_outcome')
        self.assertEqual(len(calls),1)


    def test_real_parsers_to_schedule_fanout_and_personal_delivery(self):
        """仅替换 HTTP 返回值，实际课表、成绩解析、哨兵选取、扇出及邮件全部贯通。"""
        import requests
        from bs4 import BeautifulSoup
        from urp.query import URP_query

        def table(headers, values):
            th = ''.join(f'<th>{cell}</th>' for cell in headers)
            td = ''.join(f'<td>{cell}</td>' for cell in values)
            return f'<table class="displayTag" id="user"><thead><tr>{th}</tr></thead><tbody><tr>{td}</tr></tbody></table>'

        schedule = table('课程号 课程名 课序号 学分 周次 星期 节次 节数 校区 教学楼 教室'.split(),
                         ['001024','高等数学','01','4','1-2周','1','第一节','2','仙林','教2','201'])
        query = URP_query('https://school.test/', 'alice')
        self.addCleanup(query.x.close)
        weekly = query._parse_weekly_schedule(BeautifulSoup(schedule,'html.parser'))
        self.assertEqual(weekly['1'][0]['course_seq'],'01')
        for name in ('alice','bob'):
            self._write_schedule(name, weekly['1'])
            self._activate(name,scores=True)
        calls = []
        def respond(instance,*args,**kwargs):
            calls.append(instance.account)
            html = table('课程号 课序号 课程名 英文课程名 学分 课程属性 课堂最高分 课堂最低分 课堂平均分 成绩 名次 未通过原因'.split(),
                         ['001024','01','高等数学','Calculus','4.0','必修','99','45','78.5',
                          '85.0' if instance.account=='alice' else '90','5',''])
            response = requests.Response()
            response.status_code, response.encoding, response._content = 200,'utf-8',html.encode()
            return response
        with patch.object(URP_query,'_request',respond), patch.object(grade_alert_service,
                '_ensure_background_urp_login',return_value='https://school.test/'):
            summary = grade_alert_scheduler.run_scheduler_tick(now_ts=2000, mail_transport=self.mailbox,
                scheduler_config=grade_alert_scheduler.SchedulerConfig(min_request_interval=0,night_end_hour=0))
        self.assertEqual(calls,['alice','bob'])
        self.assertEqual((summary['sentinel_checks'],summary['fanout_checks']),(1,1))
        self.assertEqual(self._row('baselines')['course_key'],'cno:001024|01')
        self.assertEqual(len(self.mailbox.sent),2)
        for message, name, score in zip(self.mailbox.sent, ('alice','bob'), ('85','90')):
            self.assertEqual(message['To'],name+'@example.com')
            self.assertIn('成绩：'+score,message.get_content())

    def test_foreground_overview_does_not_reset_background_source(self):
        self._activate()
        grade_alert_service.record_active_grade_observation('alice', [], semester='2026-2027学年第一学期',
                                                            source='overview',now_ts=1100)
        self.assertEqual(self._row()['baseline_source'],'current')
        self.assertIsNotNone(self._queue())

    def test_foreground_cross_source_queues_only_new_courses_and_keeps_background_clock(self):
        s = grade_alert_service
        old = {'course': '已出分课程', 'score': '88'}
        self.mock_grades['alice'] = [old]
        self._activate()
        before = self._row()
        for source, course in [('overview', '高等数学'), ('passed', '大学物理')]:
            with self.subTest(source=source):
                new = {'course': course, 'score': '91'}
                for score, expected in [('91', 1), ('91', 0), ('93', 0)]:
                    new['score'] = score
                    result = s.record_active_grade_observation('alice', [old, new],
                        semester='2026-2027学年第一学期', source=source, now_ts=1200)
                    self.assertEqual(result['new_count'], expected)
                self.mock_grades['alice'].append(new)
        after = self._row()
        for field in ('baseline_source', 'last_checked_at', 'last_attempt_at'):
            self.assertEqual(after[field], before[field])
        self.assertEqual(self.mailbox.sent, [])
        self.assertEqual(self._tick(90000)['detected_items'], 0)
        self.assertEqual(len(self.mailbox.sent), 2)
        bodies = [message.get_content() for message in self.mailbox.sent]
        for course in ('高等数学', '大学物理'):
            self.assertEqual(sum(course in body for body in bodies), 1)
        self.assertFalse(any('已出分课程' in body for body in bodies))

    def test_foreground_and_worker_race_queues_one_email(self):
        self._activate()
        grades = [{'course': '微积分', 'course_no': '0001', 'score': '80'}]
        start = threading.Barrier(3, timeout=5)

        def background_fetch(*args):
            start.wait()
            return GradeSnapshot('2026-2027-1', '', normalize_grade_items(
                grades, semester_key='2026-2027-1'), 'current')

        def foreground():
            start.wait()
            return grade_alert_service.record_active_grade_observation(
                'alice', grades, semester='2026-2027-1', source='overview', now_ts=90000)

        self.mock_grades['alice'] = background_fetch
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(foreground), pool.submit(foreground), pool.submit(self._tick, 90000)]
            a, b, tick = [job.result(timeout=10) for job in jobs]
        self.assertTrue(a['observed'] and b['observed'])
        self.assertEqual(a['new_count'] + b['new_count'] + tick['detected_items'], 1)
        self.mock_grades['alice'] = grades
        self._tick(180000)
        self.assertEqual(len(self.mailbox.sent), 1)
        with database.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM grade_alert_deliveries').fetchone()[0], 1)

    def test_reenable_missing_previous_course_does_not_renotify_corrected_grade(self):
        s = grade_alert_service
        user = self._activate(scores=True)
        self._queue()
        s.deliver_pending_emails(now_ts=1200)
        s.disable_grade_alert(user, now_ts=1300)
        self.mock_grades['alice'] = []
        s.send_verification_code(user, 'alice@example.com', now_ts=1400)
        s.enable_grade_alert(user, email='alice@example.com', consent=True,
                             code=_extract_code(self.mailbox.sent[-1]), urp_fetcher=self._make_fetcher(), now_ts=1410)
        self.mailbox.sent.clear()
        self.assertEqual(self._row('baselines')['score'], '')
        self.mock_grades['alice'] = [{'course': 'X', 'course_no': 'X', 'course_seq': '01', 'score': '93'}]
        self._tick(90000)
        self.assertFalse(self.mailbox.sent)

    def test_foreground_pending_mail_cancelled_on_disable(self):
        user = self._activate()
        grade_alert_service.record_active_grade_observation('alice', [{'course': 'X', 'score': '85'}], now_ts=1120)
        self.assertEqual(self._pending_recipients(), ['alice'])
        grade_alert_service.disable_grade_alert(user, now_ts=1130)
        self._tick(1200)
        self.assertEqual(self._row('deliveries')['status'], 'cancelled')
        self.assertEqual(self.mailbox.sent, [])

    def test_migration_replay_preserves_opt_out_and_sent_delivery(self):
        import sqlite3
        from contextlib import nullcontext
        self._activate()
        self._queue()
        # 取源库副本后，在目标库完成发信和退订，重复导入旧副本。
        snapshot = str(self.root / 'old.db')
        source = sqlite3.connect(snapshot)
        with database.get_db() as conn:
            conn.backup(source)
        source.close()
        grade_alert_service.deliver_pending_emails(now_ts=1200)
        grade_alert_service.disable_grade_alert({'username':'alice'},now_ts=1300)
        with database.get_db() as target:
            target.execute('DELETE FROM grade_alert_verification_codes')
            with patch.object(database,'get_database_config',return_value={'type':'mysql'}), \
                 patch.object(database,'init_db'), patch.object(database,'get_db',return_value=nullcontext(target)):
                for _ in range(2):
                    ok, message, counts = database.migrate_sqlite_to_current_database(snapshot)
                    self.assertTrue(ok, message)
                    self.assertNotIn('grade_alert_verification_codes',counts)
            self.assertEqual(target.execute('SELECT COUNT(*) FROM grade_alert_verification_codes').fetchone()[0],0)
        self.assertEqual(self._row()['state'],'off')
        self.assertEqual(self._row('deliveries')['status'],'sent')

    def test_mysql_cooldown_uses_current_reads_for_both_dimensions(self):
        from contextlib import nullcontext
        self._bind_member('alice','alice')
        queries = []
        class RecordMySQLReads:
            def execute(self, sql, params=()):
                queries.append(database._normalize_mysql_sql(sql))
                return conn.execute(sql.removesuffix(' FOR UPDATE'), params)
        with database.get_db() as conn:
            with patch.object(grade_alert_service,'get_db',return_value=nullcontext(RecordMySQLReads())):
                grade_alert_service.send_verification_code({'username':'alice'},'alice@example.com',now_ts=1000)
                with self.assertRaises(grade_alert_service.GradeAlertError) as error:
                    grade_alert_service.send_verification_code({'username':'alice'},'alice@example.com',now_ts=1001)
                self.assertEqual(error.exception.status,429)
        reads = [sql for sql in queries if sql.startswith('SELECT') and 'grade_alert_verification_codes' in sql]
        self.assertEqual(len(reads),8)
        self.assertTrue(all(sql.endswith(' FOR UPDATE') for sql in reads))
        self.assertEqual(len(self.mailbox.sent),1)

    def test_concurrent_activation_only_latest_reservation_can_commit(self):
        self._bind_member('dev','alice')
        user = {'username':'alice','device_id':'dev'}
        for ts, address in ((1000,'first@example.com'),(1100,'second@example.com')):
            grade_alert_service.send_verification_code(user,address,now_ts=ts)
        first, second = map(_extract_code,self.mailbox.sent)
        def finish_second(*args):
            grade_alert_service.enable_grade_alert(user,email='second@example.com',code=second,consent=True,
                                                   now_ts=1201,urp_fetcher=self._make_fetcher())
            return self._make_fetcher()('alice','')
        with self.assertRaises(grade_alert_service.GradeAlertError) as error:
            grade_alert_service.enable_grade_alert(user,email='first@example.com',code=first,consent=True,
                                                   now_ts=1200,urp_fetcher=finish_second)
        self.assertEqual(error.exception.status,409)
        self.assertEqual(self._row()['email'],'second@example.com')


    def test_review_stop_before_session_retry_and_overview_requests(self):
        s = grade_alert_service
        for mode in ('retry', 'overview', 'lost_lease', 'expiry', 'password'):
            user = self._activate(mode)
            def interrupt():
                if mode == 'lost_lease':
                    with database.get_db() as conn:
                        conn.execute("UPDATE grade_alert_leases SET owner_id='replacement'")
                elif mode == 'expiry':
                    with database.get_db() as conn:
                        conn.execute('DELETE FROM memberships WHERE username=?',(mode,))
                elif mode == 'password':
                    bind_user(mode,mode,'new-password')
                else:
                    s.disable_grade_alert(user)
                if mode == 'overview':
                    raise RuntimeError('本学期成绩查询未打开')
                raise s.URPSessionExpiredError('expired')
            with patch.object(s,'_ensure_background_urp_login',return_value='https://school.test/') as login, \
                 patch.object(s,'URP_query') as query:
                query.return_value.score_current_semester.side_effect = interrupt
                grade_alert_scheduler.run_scheduler_tick(now_ts=90000, mail_transport=self.mailbox,
                    scheduler_config=grade_alert_scheduler.SchedulerConfig(min_request_interval=0,night_end_hour=0))
                self.assertEqual(login.call_count,1,mode)
                self.assertEqual(query.return_value.score_current_semester.call_count,1)
                query.return_value.get_semesters.assert_not_called()
            if mode == 'lost_lease':
                grade_alert_scheduler.release_lease('grade_alert_scheduler','replacement')
            s.disable_grade_alert(user)

    def test_review_close_between_code_validation_and_reservation(self):
        s = grade_alert_service
        self._bind_member('alice','alice')
        user = {'username':'alice','device_id':'alice'}
        s.send_verification_code(user,'alice@example.com')
        verify = s._verify_code_or_persist_penalty
        def close(*args):
            verified = verify(*args)
            self.assertTrue(s.disable_grade_alert(user)['ok'])
            return verified
        with patch.object(s,'_verify_code_or_persist_penalty',side_effect=close):
            with self.assertRaises(s.GradeAlertError) as exc:
                s.enable_grade_alert(user,email='alice@example.com',consent=True,
                    code=_extract_code(self.mailbox.sent[-1]),urp_fetcher=self._make_fetcher())
        self.assertEqual(exc.exception.status,409)
        self.assertEqual(self._row()['state'],'off')
        self.assertEqual(self.urp_calls,[])

    def test_review_slow_transport_does_not_block_disable_or_other_writer(self):
        self._activate()
        self._queue()
        entered, release = threading.Event(), threading.Event()
        def slow(*args):
            entered.set()
            release.wait(6)
            raise smtplib.SMTPDataError(451,b'busy')
        with ThreadPoolExecutor(3) as pool:
            delivery = pool.submit(grade_alert_service.deliver_pending_emails,mail_transport=slow)
            self.assertTrue(entered.wait(2))
            try:
                closing = pool.submit(self.client.post,'/api/grade-alerts/disable',headers=self._headers('alice'),json={})
                writing = pool.submit(bind_user,'another','another','pw')
                self.assertEqual(closing.result(timeout=5.7).status_code,200)
                writing.result(timeout=1)
                self.assertFalse(delivery.done())
            finally:
                release.set()
            delivery.result()
        self.assertEqual(self._row()['state'],'off')
        self.assertEqual(self._row('deliveries')['status'],'cancelled')

    def test_review_real_smtp_branch_classification(self):
        m = grade_alert_mail
        for failure, expected in (
            (smtplib.SMTPRecipientsRefused({'x@example.com':(550,b'5.1.1')}), m.MailPermanentError),
            (smtplib.SMTPRecipientsRefused({'x@example.com':(450,b'4.2.2')}), m.MailSoftBounceError),
            (smtplib.SMTPDataError(451,b'busy'), m.MailSystemError),
            (smtplib.SMTPServerDisconnected('lost'), m.MailOutcomeUnknown),
            (TimeoutError(), m.MailOutcomeUnknown),
        ):
            with self.subTest(failure=failure), patch.object(smtplib,'SMTP_SSL') as smtp:
                smtp.return_value.send_message.side_effect = failure
                with self.assertRaises(expected):
                    m.send_email(m.build_verification_email('x@example.com','123456'))
                smtp.return_value.quit.assert_called_once()

    def test_review_unconfirmed_does_not_starve_other_personal_check(self):
        self._activate()
        self._activate('bob')
        self.mock_grades['alice'] = lambda *args: GradeSnapshot('2026-2027-1','',(),'unconfirmed')
        for ts in (90000,90300,90600):
            self._tick(ts,max_checks_per_tick=1)
        self.assertEqual(self.urp_calls,['alice','bob'])
        self.assertEqual(self._row()['last_checked_at'],grade_alert_service._now_iso(1010))
        self.assertTrue(self._row()['next_check_after'])

    def test_review_relogin_recovers_to_paused_online_only(self):
        user = self._activate()
        self.mock_grades['alice'] = lambda *args: (_ for _ in ()).throw(GradeAlertFetchError('credentials','bad'))
        self._tick(90000)
        self.assertEqual(self._row()['state'],'relogin')
        bind_user('alice','alice','pw-secret',verify_saved=True)
        self.assertEqual(self._row()['state'],'relogin')
        bind_user('alice','alice','new')
        self.assertEqual(grade_alert_service.get_alert_status(user)['state'],'paused')
        with patch.dict(os.environ,{'GRADE_ALERT_ENABLED':'0'}):
            self.assertEqual(grade_alert_service.get_alert_status(user)['state'],'unavailable')
            self.assertEqual(self.client.post('/api/grade-alerts/disable',headers=self._headers('alice'),json={}).status_code,200)
        self.assertEqual(self._row()['state'],'off')

    def test_review_rollover_rejects_old_mail_and_partial_observation(self):
        s = grade_alert_service
        self._activate()
        self._queue()
        before = self._row()
        cfg = config_service.get_config()
        cfg['semester_start'] = '2027-03-01'
        config_service.save_config(cfg)
        s.deliver_pending_emails(now_ts=1400)
        self.assertEqual(self.mailbox.sent,[])
        self.assertEqual(self._row('deliveries')['status'],'cancelled')
        s.record_active_grade_observation('alice',[],semester='2026-2027-2',source='passed',now_ts=1500)
        self.assertEqual(self._row()['baseline_semester'],before['baseline_semester'])
        self.assertEqual(self._row()['last_checked_at'],before['last_checked_at'])
        sem = '2026-2027-2'
        snap = GradeSnapshot(sem,sem,normalize_grade_items([{'course':'Y','score':'78'}],semester_key=sem),'current')
        with database.get_db() as conn:
            self.assertEqual(s.diff_snapshot_and_queue_delivery(conn,'alice',snap),([],None))

    def test_review_score_correction_does_not_notify_twice(self):
        self._activate()
        self._queue()
        self.mock_grades['alice'][0]['score'] = '88'
        with database.get_db() as conn:
            result = grade_alert_service.diff_snapshot_and_queue_delivery(conn,'alice',self._make_fetcher()('alice',''))
        self.assertEqual(result,([],None))

    def test_review_unsubscribe_access_logs_referrer_and_wire(self):
        import logging
        from services.chat_access_log import _WerkzeugChatAccessFilter, chat_admin_log_path
        self._activate()
        self._queue()
        grade_alert_service.deliver_pending_emails()
        msg = self.mailbox.sent[-1]
        token = _extract_unsub_token(msg)
        path = '/api/grade-alerts/unsubscribe'
        url = path+'?token='+token
        for method in ('GET','POST'):
            record = logging.LogRecord('werkzeug',20,'',0,f'"{method} {url} HTTP/1.1" 200 -',(),None)
            self.assertTrue(_WerkzeugChatAccessFilter().filter(record))
            self.assertNotIn(token,record.getMessage())
        self.assertEqual(chat_admin_log_path(path),path)
        self.assertEqual(self.client.get(url).headers.get('Referrer-Policy'),'no-referrer')
        self.assertIn(('<https://urp.local.test'+url+'>').encode(),msg.as_bytes())

    def test_review_duplicate_dsn_and_missing_uid(self):
        s = grade_alert_service
        self._activate()
        self._queue()
        s.deliver_pending_emails(now_ts=1200)
        uid = self._row('deliveries')['delivery_uid']
        for _ in range(3):
            s.record_external_bounce('alice@example.com',delivery_uid=uid,bounce_type='soft')
        self.assertEqual(self._row()['bounce_count'],1)
        self.assertEqual(self._row()['state'],'active')
        with self.assertRaises(ValueError):
            s.record_external_bounce('alice@example.com')
        self.assertEqual(self._row()['state'],'active')

    def test_review_missing_sequence_resolves_only_own_class(self):
        for name,seq in [('2415108001','01'),('2415108002','01'),('2415108003','02'),('2415108004','')]:
            self._write_schedule(name,[{'course_no':'001','course_seq':seq,'课程名':'X'}])
            self._activate(name)
        grade_alert_service.record_active_grade_observation('2415108001',[{'course':'X','course_no':'001','score':'85'}])
        with database.get_db() as conn:
            rows = conn.execute('SELECT username FROM grade_alert_fanout_tasks').fetchall()
            self.assertEqual({r['username'] for r in rows},{'2415108002','2415108004'})
            self.assertFalse(conn.execute("SELECT 1 FROM grade_alert_courses WHERE username='2415108001' AND course_seq=''").fetchone())

    def test_review_disabled_stops_observation_and_fingerprints_scoped(self):
        self._activate()
        self._activate('bob')
        with patch.dict(os.environ,{'GRADE_ALERT_ENABLED':'0'}):
            result = grade_alert_service.record_active_grade_observation('alice',[{'course':'X','score':'85'}])
            self.assertFalse(result['observed'])
        self._queue()
        self._queue('bob')
        self.assertNotEqual(self._row('baselines')['score_hash'],self._row('baselines','bob')['score_hash'])

    def test_review_migration_rejects_uid_and_id_conflicts(self):
        import sqlite3
        from contextlib import contextmanager
        self._activate()
        self._queue()
        snapshot = str(self.root / 'older.db')
        with database.get_db() as conn:
            source = sqlite3.connect(snapshot)
            conn.backup(source)
            source.close()
        grade_alert_service.deliver_pending_emails(now_ts=1200)
        @contextmanager
        def target(config):
            self.assertEqual(config, {'database': {'type': 'mysql'}})
            conn = sqlite3.connect(self.db_file)
            conn.row_factory = sqlite3.Row
            try:
                with conn:
                    yield conn
            finally:
                conn.close()
        for did,uid in ((99,self._row('deliveries')['delivery_uid']),(1,'different')):
            with sqlite3.connect(snapshot) as source:
                source.execute('UPDATE grade_alert_deliveries SET id=?,delivery_uid=?',(did,uid))
                source.execute('UPDATE grade_alert_notified_items SET delivery_id=?',(did,))
            with patch.object(database,'get_database_config',return_value={'type':'mysql'}), \
                 patch.object(database,'init_db'),patch.object(database,'get_db',side_effect=target):
                ok, message, _ = database.migrate_sqlite_to_current_database(snapshot)
            self.assertFalse(ok,message)
            self.assertIn('成绩提醒投递 ID 或 UID 冲突', message)
            self.assertEqual(self._row('deliveries')['status'],'sent')
            grade_alert_service.deliver_pending_emails(now_ts=1300)
            self.assertEqual(len(self.mailbox.sent),1)


    def test_review_revocation_during_real_smtp_authentication(self):
        self._activate()
        self._queue()
        self.mail_patch.stop()
        with patch.object(smtplib,'SMTP_SSL') as smtp:
            def revoke(*args):
                self.assertEqual(self._row('deliveries')['handoff_stage'],'claimed')
                response = self.client.post('/api/grade-alerts/disable',headers=self._headers('alice'),json={})
                self.assertEqual(response.status_code,200)
            smtp.return_value.login.side_effect = revoke
            grade_alert_service.deliver_pending_emails(now_ts=1200)
            smtp.return_value.send_message.assert_not_called()
            smtp.return_value.quit.assert_called_once()
        self.assertEqual(self._row('deliveries')['status'],'cancelled')

    def test_review_activation_rechecks_before_retry(self):
        self._bind_member('alice','alice')
        user = {'username':'alice','device_id':'alice'}
        s = grade_alert_service
        s.send_verification_code(user,'alice@example.com')
        def close():
            s.disable_grade_alert(user)
            raise s.URPSessionExpiredError('expired')
        with patch.object(s,'_ensure_background_urp_login',return_value='https://school.test/') as login, \
             patch.object(s,'URP_query') as query:
            query.return_value.score_current_semester.side_effect = close
            with self.assertRaises(s.GradeAlertError) as exc:
                s.enable_grade_alert(user,email='alice@example.com',consent=True,code=_extract_code(self.mailbox.sent[-1]))
        self.assertEqual(exc.exception.status,409)
        self.assertEqual(login.call_count,1)
        self.assertEqual(self._row()['state'],'off')

    def test_review_login_submission_guard_after_captcha(self):
        import sys
        from types import SimpleNamespace
        from urp.login import URP_login, guard_urp_requests, URPRequestCancelled
        login = URP_login('https://school.test/','alice','pw')
        self.addCleanup(login.x.close)
        permission = [True]
        def captcha(*args):
            permission[0] = False
            return 'ABCD'
        with patch.dict(sys.modules,{'ddddocr':SimpleNamespace(DdddOcr=lambda **kw:None)}), \
             patch.object(login,'_get_login_page',return_value=('https://school.test/',SimpleNamespace(form_action='/login',inputs={}))), \
             patch.object(login,'_read_captcha',side_effect=captcha), patch.object(login.x,'post') as post, \
             guard_urp_requests(lambda:permission[0]):
            with self.assertRaises(URPRequestCancelled):
                login.login()
            post.assert_not_called()

    def test_review_mysql_deadlock_rolls_back_then_retries_observation(self):
        self._activate()
        original = grade_alert_service.diff_snapshot_and_queue_delivery
        calls = []
        def fail_once(*args,**kwargs):
            calls.append(1)
            result = original(*args,**kwargs)
            if len(calls)==1:
                raise RuntimeError(1213,'deadlock')
            return result
        with patch.object(grade_alert_service,'diff_snapshot_and_queue_delivery',side_effect=fail_once):
            result = grade_alert_service.record_active_grade_observation('alice',[{'course':'X','score':'85'}])
        self.assertEqual(len(calls),2)
        self.assertEqual(result['new_count'],1)
        self.assertEqual(self.mailbox.sent,[])

    def test_review_mysql_lock_wait_during_disable_retries_short_transaction(self):
        user = self._activate()
        original = grade_alert_service._cancel_user_pending_work
        calls = []
        def locked_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError(1205,'lock wait timeout')
            return original(*args,**kwargs)
        version = self._row()['version']
        with patch.object(grade_alert_service,'_cancel_user_pending_work',side_effect=locked_once):
            grade_alert_service.disable_grade_alert(user)
        self.assertEqual(self._row()['state'],'off')
        self.assertEqual(self._row()['version'],version+1)
        self.assertEqual(len(calls),2)

    def test_review_migrated_private_payload_and_legacy_hash_scrubbed_after_copy(self):
        import sqlite3
        from contextlib import nullcontext
        self._activate()
        self._queue()
        path = str(self.root / 'source.db')
        with database.get_db() as conn:
            source = sqlite3.connect(path)
            conn.backup(source)
            with source:
                old_hash = 'a'*32
                source.execute('UPDATE grade_alert_baselines SET score=?,score_hash=?',('85',old_hash))
                source.execute('UPDATE grade_alert_notified_items SET score_hash=?',(old_hash,))
                source.execute('UPDATE grade_alert_deliveries SET payload_json=?',
                               (json.dumps({'items':[{'course_name':'X','score':'85','score_hash':old_hash}]}),))
            source.close()
            for table in ('grade_alert_baselines','grade_alert_notified_items','grade_alert_deliveries'):
                conn.execute('DELETE FROM '+table)
            with patch.object(database,'get_database_config',return_value={'type':'mysql'}), \
                 patch.object(database,'init_db'),patch.object(database,'get_db',return_value=nullcontext(conn)):
                for attempt in range(2):
                    ok, message, counts = database.migrate_sqlite_to_current_database(path)
                    self.assertTrue(ok,message)
                    self.assertEqual(counts['grade_alert_deliveries'],1-attempt)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM grade_alert_notified_items').fetchone()[0],1)
        self.assertEqual(self._row('baselines')['score'],'')
        self.assertNotEqual(self._row('baselines')['score_hash'],old_hash)
        self.assertNotIn('"score"',self._row('deliveries')['payload_json'])
        self.assertNotIn('"score_hash"',self._row('deliveries')['payload_json'])

    def test_review_gunicorn_omits_token_and_referrer(self):
        import runpy, sys
        from types import SimpleNamespace
        from unittest.mock import Mock
        base = type('Logger',(),{'access':Mock()})
        with patch.dict(sys.modules,{'gunicorn.glogging':SimpleNamespace(Logger=base)}):
            logger = runpy.run_path(str(Path(__file__).resolve().parents[1]/'gunicorn.conf.py'))['UrpAccessLogger']()
        logger.access_log = Mock()
        path = '/api/grade-alerts/unsubscribe'
        for method in ('GET','POST'):
            env = dict(PATH_INFO=path,REQUEST_METHOD=method,QUERY_STRING='token=secret',HTTP_REFERER=path+'?token=secret')
            logger.access(SimpleNamespace(status='200 OK'),None,env,timedelta(seconds=1))
            self.assertNotIn('secret',str(logger.access_log.info.call_args))
            base.access.assert_not_called()
        env['PATH_INFO'] = '/favicon.ico'
        logger.access(SimpleNamespace(status='200 OK'),None,env,timedelta(seconds=1))
        self.assertEqual(base.access.call_args.args[2]['HTTP_REFERER'],'-')


    def test_review_code_reservation_retries_db_without_duplicate_smtp(self):
        self._bind_member('alice','alice')
        s = grade_alert_service
        original = s._hash_verification_code
        attempts = []
        def conflict(*args):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError(1213, 'deadlock during reservation')
            return original(*args)
        with patch.object(s,'_hash_verification_code',side_effect=conflict):
            s.send_verification_code({'username':'alice'},'alice@example.com')
        self.assertEqual(len(attempts),2)
        self.assertEqual(len(self.mailbox.sent),1)

    def test_review_foreground_observation_does_not_take_over_personal_clock(self):
        self._activate()
        initial = self._row()['last_checked_at']
        for source in ('current','passed','overview'):
            grade_alert_service.record_active_grade_observation('alice',[],semester='2026-2027-1',
                                                                 source=source,now_ts=90000)
        self.assertEqual(self._row()['last_checked_at'],initial)
        self.assertEqual(self._tick(90001)['personal_checks'],1)

    def test_review_scheduler_counter_after_lease_steal_during_smtp_login(self):
        self._activate()
        self._queue()
        self.mail_patch.stop()
        with patch.object(smtplib,'SMTP_SSL') as smtp:
            def change_owner(*args):
                with database.get_db() as conn:
                    conn.execute("UPDATE grade_alert_leases SET owner_id='new-owner'")
            smtp.return_value.login.side_effect = change_owner
            result = grade_alert_scheduler.run_scheduler_tick(now_ts=1200,urp_fetcher=self._make_fetcher())
            smtp.return_value.send_message.assert_not_called()
        self.assertTrue(result['lease_lost'])
        self.assertEqual(self._row('deliveries')['handoff_stage'],'claimed')

    def test_status_can_disable_across_all_states_and_outage_disable_transition(self):
        # Unauthenticated / temporary / never-subscribed -> can_disable is False
        self.assertIs(self.client.get('/api/grade-alerts').get_json()['can_disable'], False)
        self._bind_member('dev-cd-none', '2415108901', days=30)
        res = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-cd-none'}).get_json()
        self.assertEqual((res['state'], res['can_disable']), ('off', False))
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            res = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-cd-none'}).get_json()
            self.assertEqual((res['state'], res['can_disable']), ('unavailable', False))

        # Active subscription -> can_disable is True across active / relogin / paused / expired / unavailable
        user = self._activate('cduser')
        for expected_state, mutate in (
            ('active', lambda: None),
            ('relogin', lambda: self._set_sub_state('cduser', 'relogin')),
            ('paused', lambda: self._set_sub_state('cduser', 'paused')),
        ):
            mutate()
            status = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'cduser'}).get_json()
            self.assertEqual((status['state'], status['can_disable']), (expected_state, True))
            with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
                outage = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'cduser'}).get_json()
                self.assertEqual((outage['state'], outage['can_disable']), ('unavailable', True))
                self.assertTrue(outage['masked_email'])

        # Expired membership with existing subscription -> expired & can_disable=True
        with database.get_db() as conn:
            conn.execute('DELETE FROM memberships WHERE username = ?', ('cduser',))
        expired = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'cduser'}).get_json()
        self.assertEqual((expired['state'], expired['can_disable']), ('expired', True))
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            outage_exp = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'cduser'}).get_json()
            self.assertEqual((outage_exp['state'], outage_exp['can_disable']), ('unavailable', True))

        # Disable during outage -> masked_email remains, but can_disable flips to False immediately
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            dis = self.client.post('/api/grade-alerts/disable', headers=self._headers('cduser'), json={})
            self.assertEqual(dis.status_code, 200)
            outage_off = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'cduser'}).get_json()
            self.assertEqual((outage_off['state'], outage_off['can_disable']), ('unavailable', False))
            self.assertTrue(outage_off['masked_email'])

        # After outage ends and membership restored -> off & can_disable=False
        self._bind_member('cduser', 'cduser', days=30)
        off_status = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'cduser'}).get_json()
        self.assertEqual((off_status['state'], off_status['can_disable']), ('off', False))

        # Temporary session even during outage -> unavailable & can_disable=False
        save_temporary_session('dev-cd-temp', 'cduser', {'JSESSIONID': 't1'})
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            temp_outage = self.client.get('/api/grade-alerts', headers={'X-Device-ID': 'dev-cd-temp'}).get_json()
            self.assertEqual((temp_outage['state'], temp_outage['can_disable']), ('unavailable', False))

        # Unbound device on active subscription -> can_disable=False
        self._activate('cduser2')
        with patch.dict(os.environ, {'GRADE_ALERT_ENABLED': '0'}):
            stale_device_status = grade_alert_service.get_alert_status({'username': 'cduser2', 'device_id': 'nonexistent-dev'})
            self.assertEqual((stale_device_status['state'], stale_device_status['can_disable']), ('unavailable', False))

    def _set_sub_state(self, username, state):
        with database.get_db() as conn:
            conn.execute('UPDATE grade_alert_subscriptions SET state = ? WHERE username = ?', (state, username))


if __name__ == '__main__':
    unittest.main()
