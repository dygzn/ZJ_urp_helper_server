import sqlite3
from datetime import datetime, timedelta
from unittest.mock import patch

from flask import Flask

from routes import admin_routes as admin


def test_expiry_boundaries_and_months():
    now = datetime(2026, 1, 25, tzinfo=admin.BEIJING_TIME)
    values = [now - timedelta(microseconds=1), now, 'invalid', None,
              '2026-01-31T16:00:00Z', '2026-02-01T00:00:00.000001']
    values.extend(now + timedelta(days=d) for d in (30, 90, 180, 365, 366))
    stats = admin._membership_expiry([{'expire_time': value} for value in values], now)
    assert (stats['active'], stats['expired'], stats['invalid']) == (8, 1, 2)
    assert [item['count'] for item in stats['durations']] == [2, 2, 1, 1, 1, 1]
    assert stats['months'][:2] == [{'month': '2026-01', 'count': 1},
                                  {'month': '2026-02', 'count': 3}]
    assert sum(item['count'] for item in stats['months']) == stats['active']


def test_expiry_admin_only_and_empty():
    app = Flask(__name__)
    app.register_blueprint(admin.admin_bp)
    client = app.test_client()
    url = '/api/admin/members/expiry'
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE memberships(username TEXT PRIMARY KEY, expire_time TEXT)')
    with patch('auth.get_admin_key', return_value='test'), patch.object(admin, 'get_db', return_value=conn):
        assert client.get(url).status_code == 403
        headers = {'X-Admin-Key': 'test'}
        data = client.get(url, headers=headers).json['data']
        assert data['active'] == 0 and data['months'] == []
        conn.execute("INSERT INTO memberships VALUES ('private-id', '2099-01-01')")
        response = client.get(url, headers=headers)
        assert response.json['data']['active'] == 1
        assert b'private-id' not in response.data
    conn.close()
