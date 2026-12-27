"""自习偏好在临时 SQLite 中测试，不使用本机业务库。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import database
from services.study_plan_service import PlanConflict, read_plan, save_plan


FIRST = '2026-09-07'
SLOT = dict(day=3, start=500, end=1065, campus='东校区', building='A')


class StudyStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = {'semester_start': FIRST, 'database': {
            'type': 'sqlite', 'sqlite_path': str(self.root / 'target.db')}}
        database.init_db(self.config)

    def write(self, slots, revision=0):
        return save_plan('student', self.config, FIRST, revision, slots)

    def test_reopen_and_switch_accounts_and_terms(self):
        self.assertEqual(read_plan('student', self.config), dict(first=FIRST, revision=0, slots=[]))
        earlier = dict(SLOT, day=2, campus='', building='')
        saved = self.write([SLOT, earlier])
        database.init_db(self.config)
        self.assertEqual(read_plan('student', self.config), saved)
        self.assertEqual(saved['slots'], [earlier, SLOT])
        self.assertEqual(read_plan('Student', self.config)['slots'], [])
        next_config = dict(self.config, semester_start='2027-03-01')
        self.assertEqual(read_plan('student', next_config)['slots'], [])
        with self.assertRaises(PlanConflict):
            save_plan('student', next_config, FIRST, 0, [SLOT])

    def test_simultaneous_create_update_and_stale_after_clear(self):
        for revision in (0, 1):
            ready = Barrier(2)

            def save(day):
                ready.wait(timeout=3)
                try:
                    return self.write([dict(SLOT, day=day)], revision)
                except PlanConflict:
                    return None

            with ThreadPoolExecutor(2) as pool:
                winners = [result for result in pool.map(save, (1, 2)) if result]
            self.assertEqual(winners, [read_plan('student', self.config)])
            self.assertEqual(winners[0]['revision'], revision + 1)
        self.assertEqual(self.write([], 2), dict(first=FIRST, revision=3, slots=[]))
        for rev in (0, 1, 2):
            with self.assertRaises(PlanConflict):
                self.write([SLOT], rev)
        self.assertEqual(read_plan('student', self.config)['slots'], [])

    def test_invalid_input_never_replaces_existing_plan(self):
        saved = self.write([SLOT])
        for rev in (False, True, 1.0, '1', -1, 2**100, None):
            with self.assertRaises(ValueError):
                self.write([], rev)
        invalid = [None, {}, [None], [SLOT] * 22, [SLOT, dict(SLOT, start=490, end=501)]]
        for field, value in [('day', True), ('day', 8), ('start', 359), ('start', 500.5),
                             ('end', 1381), ('end', 500), ('building', ['A']), ('campus', 'a\n'),
                             ('campus', '楼' * 61), ('campus', '\ud800'), ('building', None)]:
            invalid.append([dict(SLOT, **{field: value})])
        for slots in invalid:
            with self.assertRaises(ValueError):
                self.write(slots, 1)
        self.assertEqual(read_plan('student', self.config), saved)
        self.assertEqual(self.write([dict(SLOT, end=600), dict(SLOT, start=600)], 1)['revision'], 2)

    def test_import_missing_accounts_without_overwriting_target(self):
        source = self.root / 'source.db'
        previous = self.write([dict(SLOT, day=5)])
        with sqlite3.connect(source) as db:
            db.execute('CREATE TABLE study_plans(username,semester_start,revision,slots_json)')
            db.executemany('INSERT INTO study_plans VALUES (?,?,?,?)', [
                ('student', FIRST, 3, '[]'), ('other', FIRST, 2, '[]')])
        original = database.get_db
        physical = database.get_database_config(self.config)

        def select_config(config=None):
            return physical if config is self.config else {'type': 'mysql'}

        def target(config):
            self.assertEqual(config, {'database': {'type': 'mysql'}})
            return original(self.config)

        with (patch.object(database, 'get_database_config', side_effect=select_config),
              patch.object(database, 'get_db', side_effect=target),
              patch.object(database, 'init_db')):
            success, message, _ = database.migrate_sqlite_to_current_database(str(source))
        self.assertTrue(success, message)
        self.assertEqual(read_plan('student', self.config), previous)
        self.assertEqual(read_plan('other', self.config)['revision'], 2)
