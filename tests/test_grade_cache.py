import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g

from services import grade_cache, temporary_session_service
from services.grade_cache import load_grade_snapshot as load, save_grade_snapshot as save


class GradeCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        storage = patch.object(grade_cache, 'user_data_file', side_effect=lambda username, filename:
                               self.root / temporary_session_service.user_data_file(username, filename))
        storage.start()
        self.addCleanup(storage.stop)
        self.data = {'success': True, 'grades': [{'course': '测试课', 'score': 0}]}

    def test_account_and_query_isolation(self):
        key = '../../2026/1'
        save('alice', key, self.data)
        self.assertIsNone(load('alice', '../../2026/2'))
        self.assertIsNone(load('bob', key))
        result = load('alice', key)
        self.assertTrue(result.pop('stale'))
        self.assertEqual(datetime.fromisoformat(result.pop('cached_at')).utcoffset(), timedelta(hours=8))
        self.assertEqual(result, self.data)
        self.assertEqual(grade_cache._path('alice').stat().st_mode & 0o777, 0o600)

    def test_temporary_session(self):
        save('alice', 'key', self.data)
        with Flask(__name__).test_request_context():
            g.temporary_session = {'username': 'alice', 'session_id': 'a' * 32}
            self.assertIsNone(load('alice', 'key'))
            grade_cache._path('alice').parent.mkdir(parents=True)
            save('alice', 'key', {'success': True, 'grades': [90]})
            self.assertEqual(load('alice', 'key')['grades'], [90])
        self.assertEqual(load('alice', 'key')['grades'], self.data['grades'])

    def test_empty_or_failed_result_preserves_snapshot(self):
        save('alice', 'key', self.data)
        for response in ({'grades': []}, {'grades': [1], 'success': False},
                         {'current': [], 'past': []}, {'passed': [], 'failed': {'current': [], 'past': []}},
                         {'gpa': {'学位绩点': None, '明细': []}}, {'latest_published': None, 'checked_periods': 6},
                         {'exams': [], 'semesters': ['a']}, {'stale': True, 'grades': [5]}):
            save('alice', 'key', {'success': True, **response})
            self.assertEqual(load('alice', 'key')['grades'], self.data['grades'])

    def test_bounded_replacement(self):
        with patch.object(grade_cache, '_MAX_ENTRIES', 2):
            for key in ('a', 'b', 'a', 'c'):
                save('alice', key, self.data)
        self.assertIsNotNone(load('alice', 'a'))
        self.assertIsNone(load('alice', 'b'))
        self.assertIsNotNone(load('alice', 'c'))

    def test_invalid_path_or_corrupt_database(self):
        with self.assertLogs(grade_cache.__name__, level='WARNING'):
            save('../escape', 'key', self.data)
            self.assertFalse(list(self.root.iterdir()))
            path = grade_cache._path('alice')
            path.parent.mkdir(parents=True)
            path.write_bytes(b'broken database')
            save('alice', 'key', self.data)
            self.assertIsNone(load('alice', 'key'))
