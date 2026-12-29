"""核心配置必须可完整读取后才能改写，所有文件、请求和数据库均在本地隔离。"""
import json
import runpy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from flask import Flask

import database
from services import config_service as config


@pytest.fixture
def path(tmp_path, monkeypatch):
    path = tmp_path / 'config.json'
    monkeypatch.setattr(config, 'CONFIG_FILE', str(path))
    return path


def test_first_run_then_disappearing_config_must_not_reinitialize(path):
    assert config.get_config()['database']['type'] == 'sqlite'
    assert not path.exists()
    config.update_config(lambda c: c.update(semester_start='2027-03-01'))
    assert config.get_config()['semester_start'] == '2027-03-01'
    path.unlink()
    with pytest.raises(RuntimeError):
        config.update_config(lambda c: c.update(grades_require_member=False))
    assert not path.exists()


def test_lost_config_stays_unavailable_for_new_workers(path, monkeypatch):
    config.save_config({'semester_start': '2027-03-01', 'database': {'type': 'mysql'}})
    path.unlink()
    monkeypatch.setattr(config, '_known_config_paths', set())
    with pytest.raises(RuntimeError):
        config.update_config(lambda data: data.update(grades_require_member=False))
    assert not path.exists()


@pytest.mark.parametrize('invalid', [
    b'', b'{"database":', b'\xff', b'[]', b'false', b'null',
    b'{"database":false}', b'{"database":{"type":"unsupported"}}',
])
def test_bad_config_cannot_be_overwritten_or_route_data_to_sqlite(path, invalid):
    path.write_bytes(invalid)
    mutate = Mock()
    with pytest.raises(RuntimeError):
        config.update_config(mutate)
    mutate.assert_not_called()
    assert path.read_bytes() == invalid
    with patch('database._connect_sqlite') as connect, pytest.raises(RuntimeError):
        with database.get_db():
            pytest.fail('配置错误时不应连接默认库')
    connect.assert_not_called()
    # 其他可丢弃的 JSON 缓存仍按原契约降级。
    cache = path.with_name('cache.json')
    cache.write_bytes(b'{')
    assert config.load_json_file(cache, []) == []


def test_update_rereads_under_lock_even_with_request_and_background_snapshots(path):
    document = {'database': {'type': 'mysql', 'mysql': {'host': 'local.test'}},
                'semester_start': '2027-03-01', 'custom': ['preserve']}
    path.write_text(json.dumps(document), encoding='utf-8')
    original = path.read_bytes()
    real_open = open

    def temporary_failure(name, *args, **kwargs):
        if str(name) == str(path):
            raise PermissionError('synthetic details')
        return real_open(name, *args, **kwargs)

    with Flask(__name__).test_request_context():
        assert config.get_config() == document
        with config.use_config_snapshot({'semester_start': 'old'}), \
                patch('builtins.open', side_effect=temporary_failure):
            with pytest.raises(RuntimeError):
                config.update_config(lambda c: c.update(grades_require_member=False))
            assert config.get_config()['semester_start'] == 'old'
        assert path.read_bytes() == original
        with config.use_config_snapshot({'semester_start': 'old'}):
            config.update_config(lambda c: c.update(grades_require_member=False))
        assert config.get_config() == {**document, 'grades_require_member': False}


def test_concurrent_edits_keep_independent_fields(path):
    config.save_config({'custom': 1})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [pool.submit(config.update_config, lambda c, i=i: c.update({str(i): i}))
                   for i in range(8)]
        for result in results:
            result.result(timeout=5)
    assert config.get_config() == {'custom': 1, **{str(i): i for i in range(8)}}


def test_bad_config_returns_safe_unavailable_response_and_recovers(path, monkeypatch):
    monkeypatch.setenv('FLASK_DEBUG', '1')
    monkeypatch.setenv('ADMIN_KEY', 'synthetic-admin')
    monkeypatch.setenv('ADMIN_USERNAME', '')
    monkeypatch.delenv('URP_WORKER_ROLE', raising=False)
    monkeypatch.delenv('URP_STATIC_RELEASES', raising=False)
    path.write_text('{"bad":"private-value",', encoding='utf-8')
    entry = Path(__file__).resolve().parents[1] / 'app.py'
    with patch('database.init_db'), patch('services.urp_routing_store.initialize_routing_store'), \
            patch('threading.Thread.start'):
        app = runpy.run_path(str(entry), run_name='offline_config')['app']
        client = app.test_client()
        headers = {'X-Admin-Key': 'synthetic-admin'}
        response = client.post('/api/admin/config/grades_member', headers=headers,
                               json={'grades_require_member': False})
        assert response.status_code == 503 and response.json['success'] is False
        assert b'private-value' not in response.data and str(path).encode() not in response.data
        assert response.cache_control.no_store
        assert client.get('/').status_code == 503
        assert path.read_text(encoding='utf-8') == '{"bad":"private-value",'
        path.write_text('{"grades_require_member": true}', encoding='utf-8')
        assert client.get('/api/admin/config', headers=headers).json['config']['grades_require_member']
