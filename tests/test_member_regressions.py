import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from flask import Flask

import auth
import database
from routes import admin_routes as admin, member_routes as payments, wechat_routes as wechat
from services import config_service, member_service as member
from services.invitation_service import bind_invitation_by_token


@pytest.fixture
def panel(tmp_path, monkeypatch):
    config = {'database': {'type': 'sqlite', 'sqlite_path': str(tmp_path / 'members.db')}}
    monkeypatch.setattr(database, 'get_config', lambda: config)
    monkeypatch.setattr(auth, 'get_admin_key', lambda: 'test-admin')
    database.init_db(config)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(admin.admin_bp)
    app.register_blueprint(payments.member_bp)

    def post(url, **data):
        return app.test_client().post('/api/admin/' + url, json=data, headers={'X-Admin-Key': 'test-admin'})

    return app, post


def test_single_review_under_concurrent_requests(panel):
    _, post = panel
    with database.get_db() as conn:
        conn.execute("""INSERT INTO withdrawals(username, real_name, alipay_account, amount, create_time)
                        VALUES ('student', 'demo', 'test', '5', '2026-01-01')""")
    barrier = Barrier(2)

    def review(action):
        barrier.wait(5)
        return post('withdrawals/1/' + action).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(review, ['approve', 'reject'])) == [200, 409]
    with database.get_db() as conn:
        first = tuple(conn.execute('SELECT status, review_time FROM withdrawals').fetchone())
    assert first[0] in ('approved', 'rejected') and first[1]
    assert post('withdrawals/1/approve').status_code == 409
    assert post('withdrawals/1/reject').status_code == 409
    assert post('withdrawals/42/approve').status_code == 409
    with database.get_db() as conn:
        assert tuple(conn.execute('SELECT status, review_time FROM withdrawals').fetchone()) == first


def test_grant_status_payment_and_revoke(panel, monkeypatch):
    app, post = panel
    headers = {'X-Admin-Key': 'test-admin'}
    for invalid in [None, False, '30', 0, -1, 1.5, 10**10]:
        assert post('members/grant', username='s', days=invalid).status_code == 400
    with database.get_db() as conn:
        conn.execute("INSERT INTO memberships VALUES ('s','advanced','2098-12-31T16:00:00Z','2025-01-01')")
        conn.execute("""INSERT INTO orders(order_no, device_id, username, member_type, amount, create_time)
                        VALUES ('test-order','device','s','basic','3.00','2026-01-01')""")
    assert auth._check_member_access('s', 'advanced')[0]
    assert wechat.membership_summary('s')['expire_time'] == '2099-01-01T00:00:00+08:00'
    response = post('members/grant', username='s', days=30)
    assert response.json['expire_time'] == '2099-01-31T00:00:00'
    assert auth._check_member_access('s', 'advanced')[0]
    client = app.test_client()
    assert client.get('/api/admin/members/expiry', headers=headers).json['data']['unbound'] == 1
    with database.get_db() as conn:
        conn.execute("INSERT INTO user_account VALUES ('s','','2025-01-01','2025-01-01','2025-01-01')")
    assert client.get('/api/admin/members/expiry', headers=headers).json['data']['unbound'] == 0
    monkeypatch.setattr(payments, 'MERCHANT_NUM', 'test')
    monkeypatch.setattr(payments, 'PAY_SECRET_KEY', 'fixture')
    callback = {'orderNo': 'test-order', 'state': '1', 'amount': '3.00',
                'sign': member._generate_md5('1testtest-order3.00fixture')}
    for _ in range(2):
        assert client.post('/api/member/pay_notify', data=callback).data == b'success'
    detail = client.get('/api/admin/members?username=s', headers=headers).json['data']['membership']
    expected = datetime(2099, 1, 31) + timedelta(days=payments.MEMBER_DURATION_DAYS)
    assert detail['status']['is_member'] and detail['expire_time'] == expected.isoformat()
    assert post('members/revoke', username='s').json['success']
    assert not auth._check_member_access('s', 'basic')[0]
    with database.get_db() as conn:
        assert [row['action'] for row in conn.execute('SELECT action FROM membership_events ORDER BY id')] == [
            'grant', 'pay', 'revoke']


def test_expired_restarts_invalid_expiry_preserved(panel):
    _, post = panel
    with database.get_db() as conn:
        conn.execute("INSERT INTO memberships VALUES ('s','advanced','2000-01-01','1999-01-01')")
        conn.execute("INSERT INTO memberships VALUES ('bad','basic','9999-12-31T23:59:59Z','1999-01-01')")
    with patch.object(member, 'member_now', return_value=datetime(2030, 1, 1)):
        assert post('members/grant', username='s', days=1).json['expire_time'] == '2030-01-02T00:00:00'
    assert not auth._check_member_access('bad', 'basic')[0]
    assert post('members/grant', username='bad', days=1).status_code == 400
    with database.get_db() as conn:
        assert conn.execute("SELECT expire_time FROM memberships WHERE username='bad'").fetchone()[0].endswith('Z')


def test_old_orders_do_not_create_referral_rewards(panel):
    app, post = panel
    with database.get_db() as conn:
        conn.execute("INSERT INTO invitation_links VALUES('owner','link','2026-01-01')")
        conn.executemany("""INSERT INTO orders(order_no, username, device_id, member_type, amount, status, create_time)
                            VALUES (?,?,'d','basic','3.00','paid',?)""",
                         [('first','old','2025-01-01'), ('renew','old','2026-02-01'), ('new','new','2026-03-01')])
        assert not bind_invitation_by_token(conn, 'old', 'link')
        conn.executemany("""INSERT INTO invitations(inviter_username,invitee_username,create_time)
                            VALUES ('owner',?,'2026-01-01')""", [('old',), ('new',)])
        assert member.get_referral_progress(conn, 'owner')['effective_invite_count'] == 1
    for path in ['withdrawals', 'commission_stats']:
        result = app.test_client().get('/api/admin/' + path, headers={'X-Admin-Key': 'test-admin'})
        assert result.json['success']
    with database.get_db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM invitation_earnings').fetchone()[0] == 0
    for _ in range(2):
        assert post('commission/reconcile').json['success']
    with database.get_db() as conn:
        assert [row[0] for row in conn.execute('SELECT order_no FROM invitation_earnings')] == ['new']


def test_config_reloads_after_snapshot_and_hides_password(panel, tmp_path, monkeypatch):
    app, post = panel
    path = tmp_path / 'config.json'
    monkeypatch.setattr(config_service, 'CONFIG_FILE', path)
    path.write_text(json.dumps({'member_page_enabled': False, 'database': {'mysql': {'password': 'private-value'}}}))
    assert post('config/member_page', member_page_enabled=True).status_code == 404
    public = app.test_client().get('/api/admin/config', headers={'X-Admin-Key': 'test-admin'}).json['config']
    assert 'member_page_enabled' not in public and 'password' not in public['database']['mysql']
    assert post('config/grades_member', grades_require_member='false').status_code == 400
    with app.test_request_context():
        config_service.get_config()
        response = post('config/grades_member', grades_require_member=False)
        assert response.json['success'] and b'private-value' not in response.data
        config_service.update_config(lambda cfg: cfg.update(semester_start='2030-04-01'))
    saved = json.loads(path.read_text(encoding='utf8'))
    assert saved['grades_require_member'] is False
    assert saved['semester_start'] == '2030-04-01'
    assert saved['database']['mysql']['password'] == 'private-value'


def test_wechat_stale_exams_hidden(panel):
    app, _ = panel
    with app.app_context(), patch.object(wechat.urp, 'is_calendar_cache_stale', return_value=True), \
            patch.object(wechat.urp, 'get_exams') as read:
        response = wechat.exams.__wrapped__({'username': 's'}).json
        assert response['cache_stale'] and response['exams'] == []
        read.assert_not_called()


def test_growth_only_loads_legacy_renewal_history():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE orders (username TEXT, status TEXT, create_time TEXT, pay_time TEXT)')
    conn.executemany("INSERT INTO orders VALUES (?, 'paid', ?, NULL)", [
        ('legacy','2025-12-15'), ('legacy','2026-01-08'), ('tracked','2026-01-08'), ('old','2025-01-01')])
    members = {name: {'create_time': '2025-01-01'} for name in ('legacy','tracked','old')}
    baseline = datetime(2026, 1, 5, tzinfo=admin.BEIJING_TIME)
    rows = list(admin._legacy_paid_orders(conn, members, {'tracked': {}}, baseline))
    assert [r['username'] for r in rows] == ['legacy', 'legacy']
    conn.close()


def test_admin_grant_replay_and_stale_preview(panel):
    _, post = panel
    payload = dict(username='student', days=30, expected_expiry=None, request_id='a' * 32)
    barrier = Barrier(2)

    def grant(_):
        barrier.wait(5)
        return post('members/grant', **payload).json

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(grant, range(2)))
    assert all(response['success'] for response in results)
    expiry = results[0]['expire_time']
    assert results[1]['expire_time'] == expiry
    assert post('members/grant', **dict(payload, days=60)).status_code == 409
    stale = dict(payload, request_id='b' * 32)
    assert not post('members/grant', **stale).json['success']
    second = post('members/grant', **dict(stale, expected_expiry=expiry)).json
    assert datetime.fromisoformat(second['expire_time']) == datetime.fromisoformat(expiry) + timedelta(days=30)
    with database.get_db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM membership_events').fetchone()[0] == 2
        assert conn.execute('SELECT COUNT(*) FROM admin_grants').fetchone()[0] == 2
