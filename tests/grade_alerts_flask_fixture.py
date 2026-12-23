"""Local-only Flask fixture launched by browser_grade_alerts_integration.cjs."""
import signal
import json
import os
import re
import smtplib
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from flask import jsonify, request
from werkzeug.serving import make_server

REPO_ROOT = os.environ['URP_INTEGRATION_REPO']
sys.path.insert(0, REPO_ROOT)

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
tmpdir = tempfile.TemporaryDirectory(prefix='urp-grade-alerts-it-')
tmp_root = Path(tmpdir.name)
(tmp_root / 'data').mkdir(exist_ok=True)
(tmp_root / 'user_data').mkdir(exist_ok=True)
os.chdir(tmp_root)

os.environ.update({
    'FLASK_DEBUG': '0',
    'SECRET_KEY': 'integration-test-secret-key-0123456789',
    'ADMIN_KEY': 'integration-test-admin-key-0123456789',
    'MERCHANT_NUM': 'integration-merchant-001',
    'PAY_SECRET_KEY': 'integration-pay-secret-0123456789',
    'URP_CREDENTIAL_KEY': Fernet.generate_key().decode('ascii'),
    'GRADE_ALERT_MIN_MEMBER_LEVEL': 'basic',
    'GRADE_ALERT_ENABLED': '1',
    'GRADE_ALERT_PUBLIC_URL': 'https://alerts.campus.test',
    'GRADE_ALERT_SMTP_HOST': 'smtp.local.test',
    'GRADE_ALERT_SMTP_PORT': '465',
    'GRADE_ALERT_SMTP_SECURITY': 'ssl',
    'GRADE_ALERT_SMTP_USER': 'alerts@local.test',
    'GRADE_ALERT_SMTP_PASSWORD': 'smtp-test-password-never-sent',
    'GRADE_ALERT_FROM_EMAIL': 'alerts@local.test',
    'GRADE_ALERT_FROM_NAME': 'URP 教务助手',
    'GRADE_ALERT_UNSUBSCRIBE_SECRET': 'integration-unsub-secret-0123456789',
    'GRADE_ALERT_PERSONAL_TTL_SECONDS': '1800',
    'GRADE_ALERT_MIN_REQUEST_INTERVAL': '0',
    'GRADE_ALERT_NIGHT_MULTIPLIER': '1',
})

def restrict_network(event, args):
    if event == 'socket.connect':
        raise RuntimeError('Outbound connection forbidden')
sys.addaudithook(restrict_network)

import constants
import database
from services import config_service, urp_route_probe

config_file = str(tmp_root / 'data' / 'config.json')
db_file = str(tmp_root / 'data' / 'urp_helper.db')
constants.CONFIG_FILE = config_file
config_service.CONFIG_FILE = config_file
database.DB_FILE = db_file

config_service.save_config({
    'urp_routing': {
        'transport': 'zerotier',
        'direct_urls': [{'url': 'http://127.0.0.1:1/', 'enabled': True}],
    },
    'server_url': 'http://127.0.0.1',
    'semester_start': '2026-09-01',
    'grades_require_member': False,
    'member_page_enabled': True,
    'database': {'type': 'sqlite', 'sqlite_path': db_file},
})

# Block any accidental real SMTP or background route probe traffic.
def _forbid_smtp(*args, **kwargs):
    raise RuntimeError('Real SMTP traffic is strictly forbidden in integration tests')

smtplib.SMTP = _forbid_smtp
smtplib.SMTP_SSL = _forbid_smtp
urp_route_probe.start_route_probes = lambda *a, **kw: None

import app as app_module
from services import grade_alert_mail, grade_alert_scheduler, grade_alert_service
from services.activity_service import BEIJING_TIME
from services.user_service import bind_user
import auth as auth_module

flask_app = app_module.app
flask_app.template_folder = os.path.join(REPO_ROOT, 'templates')
flask_app.static_folder = os.path.join(REPO_ROOT, 'static')

# Ensure isolated DB initialized cleanly.
with database.get_db() as conn:
    assert Path(conn.execute('PRAGMA database_list').fetchone()[2]).resolve() == Path(db_file).resolve()

state_lock = threading.Lock()
mailbox = []
mock_urp_grades = {}
mock_urp_semesters = ['2026-2027学年第一学期']
urp_fetch_log = []


def _record_email(message, config):
    body = message.get_content() if hasattr(message, 'get_content') else str(message)
    code_match = re.search(r'验证码为：(\d{6})', body)
    entry = {
        'to': str(message.get('To', '')),
        'subject': str(message.get('Subject', '')),
        'body': body,
        'list_unsubscribe': str(message.get('List-Unsubscribe', '')),
        'code': code_match.group(1) if code_match else None,
        'kind': 'verification' if code_match else 'grade_alert',
        'sent_at': datetime.now(BEIJING_TIME).isoformat(),
    }
    with state_lock:
        mailbox.append(entry)
    return True


_orig_send_email = grade_alert_mail.send_email


def _mock_send_email(message, *, config=None, transport=None):
    return _orig_send_email(message, config=config, transport=transport or _record_email)


grade_alert_service.send_email = _mock_send_email


class _FakeUrpSession:
    def close(self):
        pass


class _FakeURPLogin:
    def __init__(self, url, username, password, stored_password=False, **kwargs):
        self.url = url
        self.username = username
        self.password = password
        self.stored_password = stored_password
        self.x = _FakeUrpSession()

    def is_logined(self):
        return True

    def login(self):
        # 与成功的 URP 登录一样写入临时目录，后续调度探活复用，保留实际重登限额。
        from urp.session_store import save_user_cookies
        save_user_cookies(self.username, self.url, {'JSESSIONID': 'integration-only'})
        return True, '登录成功', None


class _FakeURPQuery:
    def __init__(self, url, username, **kwargs):
        self.url = url
        self.username = username
        self.x = _FakeUrpSession()

    def score_current_semester(self):
        with state_lock:
            urp_fetch_log.append({'username': self.username, 'source': 'current'})
            rows = list(mock_urp_grades.get(self.username, []))
        return rows

    def get_semesters(self):
        return list(mock_urp_semesters)

    def score_by_semester(self, semester):
        with state_lock:
            rows = list(mock_urp_grades.get(self.username, []))
        return rows

    def score_failed(self):
        return {'current': [], 'past': []}


grade_alert_service.URP_login = _FakeURPLogin
grade_alert_service.URP_query = _FakeURPQuery


# Mock foreground URP queries in urp_service & auth so ordinary grade page loads without real URP.
def _mock_check_login_status(username, password, cookies=None, url=None, **kwargs):
    return True, {'url': url or 'http://127.0.0.1:1/'}


def _mock_latest_summary(username, *args, **kwargs):
    with state_lock:
        rows = list(mock_urp_grades.get(username, []))
    return {
        'semester': '2026-2027学年第一学期',
        'passed': [
            {'course': r.get('course', ''), 'credit': str(r.get('credit', '')), 'score': str(r.get('score', ''))}
            for r in rows
        ],
        'failed': {'current': [], 'past': []},
    }


def _mock_gpa_info(username, *args, **kwargs):
    with state_lock:
        rows = list(mock_urp_grades.get(username, []))
    total_credits = sum(float(r.get('credit') or 0) for r in rows)
    return {
        '学分绩点': '3.84',
        '学位绩点': '3.90',
        '加权学分学位绩点': '3.87',
        '学期绩点明细': [
            {'学年学期': '2026-2027学年第一学期', '学分绩点': '3.84', '总学分': str(round(total_credits, 2))}
        ],
    }


def _mock_latest_makeup(username, *args, **kwargs):
    return {'latest_session': None, 'latest_published': None}


import routes.data_routes as data_routes_module

auth_module.check_login_status = _mock_check_login_status
data_routes_module.get_latest_semester_grade_summary = _mock_latest_summary
data_routes_module.get_gpa = _mock_gpa_info
data_routes_module.get_latest_makeup_grade_summary = _mock_latest_makeup


# Local test-only control endpoints for inspecting mocked mailbox & driving scheduler ticks.
@flask_app.post('/__test__/seed-user')
def _test_seed_user():
    body = request.get_json(force=True)
    device_id = body['device_id']
    username = body['username']
    password = body.get('password', 'pw-test-123')
    is_member = bool(body.get('is_member', False))
    member_type = body.get('member_type', 'basic')
    days = int(body.get('days', 30))
    if body.get('temporary'):
        from services.temporary_session_service import save_temporary_session
        save_temporary_session(device_id, username, {'JSESSIONID': 'test-only'})
        return jsonify({'ok': True})
    bind_user(device_id, username, password)
    with database.get_db() as conn:
        if is_member:
            expire = (datetime.now(BEIJING_TIME) + timedelta(days=days)).replace(tzinfo=None).isoformat()
            created = datetime.now(BEIJING_TIME).replace(tzinfo=None).isoformat()
            conn.execute(
                'INSERT OR REPLACE INTO memberships (username, member_type, expire_time, create_time) VALUES (?, ?, ?, ?)',
                (username, member_type, expire, created),
            )
        else:
            conn.execute('DELETE FROM memberships WHERE username = ?', (username,))
    return jsonify({'ok': True})


@flask_app.post('/__test__/credentials-rejected')
def _test_credentials_rejected():
    # Seed the persisted scheduler failure, then exercise normal binding and alert routes.
    with database.get_db() as conn:
        result = conn.execute(
            "UPDATE grade_alert_subscriptions SET state = 'relogin', pause_reason = 'credentials_rejected', "
            "version = version + 1, status_message = '' WHERE username = ? AND state = 'active'",
            (request.get_json()['username'],),
        )
        assert result.rowcount == 1
    return jsonify(ok=True)


@flask_app.post('/__test__/smtp-outage')
def _test_smtp_outage():
    os.environ['GRADE_ALERT_SMTP_PASSWORD'] = '' if request.get_json()['down'] else 'smtp-test-password-never-sent'
    return jsonify(ok=True)


@flask_app.post('/__test__/set-grades')
def _test_set_grades():
    body = request.get_json(force=True)
    username = body['username']
    grades = body.get('grades', [])
    with state_lock:
        mock_urp_grades[username] = list(grades)
    return jsonify({'ok': True, 'count': len(grades)})


@flask_app.get('/__test__/emails')
def _test_emails():
    with state_lock:
        return jsonify({'emails': list(mailbox), 'urp_fetch_log': list(urp_fetch_log)})


@flask_app.post('/__test__/advance-cooldown')
def _test_advance_cooldown():
    body = request.get_json(silent=True) or {}
    seconds = int(body.get('seconds', 120))
    with database.get_db() as conn:
        conn.execute('UPDATE grade_alert_verification_codes SET created_at = created_at - ?', (seconds,))
    return jsonify({'ok': True})


@flask_app.post('/__test__/run-scheduler')
def _test_run_scheduler():
    body = request.get_json(silent=True) or {}
    offset_seconds = int(body.get('offset_seconds', 7200))
    now_ts = int(time.time()) + offset_seconds
    summary = grade_alert_scheduler.run_scheduler_tick(
        owner_id='integration-test-worker',
        mail_transport=_record_email,
        now_ts=now_ts,
        sleep_fn=lambda _: None,
    )
    return jsonify({'ok': True, 'summary': summary})


@flask_app.get('/__test__/db-snapshot')
def _test_db_snapshot():
    username = request.args.get('username', '')
    with database.get_db() as conn:
        sub = conn.execute('SELECT state, baseline_ready FROM grade_alert_subscriptions WHERE username = ?', (username,)).fetchone()
        baseline = conn.execute('SELECT course_name, score FROM grade_alert_baselines WHERE username = ? ORDER BY course_key ASC', (username,)).fetchall()
    return jsonify({
        'subscription': dict(sub) if sub else None,
        'baseline': [dict(row) for row in baseline],
    })


server = make_server('127.0.0.1', 0, flask_app, threaded=True)
port = server.server_port
print(json.dumps({'ready': True, 'port': port, 'db_file': db_file}), flush=True)
try:
    server.serve_forever()
finally:
    tmpdir.cleanup()
