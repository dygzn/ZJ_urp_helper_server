"""空教室公共索引的版本切换、个人冲突和后台预构建。"""

import json
import multiprocessing
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import call, patch

from flask import Flask, g

from services import classroom_service as rooms
from services import study_service as study


def publish_index(root, cache, config, now):
    with patch.multiple(rooms, _ROOT=root, _CACHE=cache):
        rooms._index(config, now)


class ClassroomCacheTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = root / 'classrooms.json'
        self.enterContext(patch.multiple(rooms, _ROOT=root / 'users', _CACHE=self.cache, _cached_index=None))
        self.config = {'semester_start': '2026-03-02'}
        self.now = datetime(2026, 3, 3, 3, 59, tzinfo=rooms.CHINA)
        self.path = rooms._ROOT / 'example' / 'schedule.json'
        self.path.parent.mkdir(parents=True)
        self.course = dict(校区='东', 教学楼='A', 教室='201', 星期=2, 节次=1)
        self.path.write_text(json.dumps({'1': [self.course]}))

    def index(self):
        return rooms._index(self.config, self.now)

    def test_one_read_only_index_and_request_local_options(self):
        with patch.object(rooms, 'datetime') as clock, patch.object(study, 'datetime', clock), \
                patch.object(study, 'read_raw_schedule', return_value={}), \
                patch.object(study, 'get_exams', return_value=[]), \
                patch.object(study, 'is_calendar_cache_stale', return_value=False):
            clock.now.return_value = self.now
            ctx = study.study_context(self.config, 'first')
            ctx._coverage['东'].clear()
            ctx.buildings['东'].clear()
            ctx.campuses.clear()
            rooms.query_classrooms(self.config, 1, 1, 1, 1)['available_weeks'].clear()
            with self.assertRaises(TypeError):
                ctx._occupancy['东 A 201']['1-2'] = 0
            with patch.object(rooms, 'load_json_file', side_effect=AssertionError), \
                    patch.object(rooms, '_prepare_index', side_effect=AssertionError):
                other = study.study_context(self.config, 'second')
            self.assertIs(ctx._locations, other._locations)
            self.assertIsNot(ctx._busy, other._busy)
            self.assertEqual(other._coverage, {'东': {1}})
            self.assertEqual(other.campuses, ['东'])
            self.assertEqual(other.buildings, {'东': ['A']})
            self.assertEqual(other.available_weeks, [1])

    def test_temporary_users_latest_exams_do_not_leak_to_next_context(self):
        temporary = rooms._ROOT / '.temporary'
        (temporary / 'one').mkdir(parents=True)
        exam = dict(考试星期=1, 校区='东', 教学楼='A', 教室='201', 考试时间='09:00-10:00')
        with Flask(__name__).test_request_context(), \
                patch('services.temporary_session_service._session_directory', side_effect=temporary.joinpath):
            for session, occupied in [('one', False), ('one', True), ('two', False)]:
                g.temporary_session = {'username': 'example', 'session_id': session}
                if occupied:
                    (temporary / session / 'exams.json').write_text(json.dumps({'1': [exam]}))
                ctx = study.study_context(self.config, 'example')
                self.assertEqual(ctx.room_statuses(1, 1, 540, 600)[0]['exam'], occupied)
                self.assertEqual(ctx.plan(1, 1, 540, 600)['conflict'], occupied)
        self.assertEqual(json.loads(self.cache.read_text())['exams'], {})

    def test_replacement_same_size_and_time_then_deletion_and_reset(self):
        old = self.index()
        before = self.cache.stat()
        other = self.cache.with_suffix('.new')
        other.write_bytes(self.cache.read_bytes().replace(b'201', b'202'))
        os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(other, self.cache)
        self.assertIn('东 A 202', self.index()['locations'])
        self.assertIn('东 A 201', old['locations'])
        self.cache.unlink()
        self.assertIn('东 A 201', self.index()['locations'])
        self.config['semester_cache_reset_at_ns'] = self.path.stat().st_mtime_ns + 1
        self.assertFalse(self.index()['occupancy'])

    def test_other_worker_publishes_while_waiting_for_lock(self):
        self.index()
        self.now += timedelta(minutes=1)
        self.path.write_text(json.dumps({'1': [dict(self.course, 教室='202')]}))
        read_stamp = rooms._cache_stamp
        worker = multiprocessing.get_context('spawn').Process(
            target=publish_index, args=(rooms._ROOT, self.cache, self.config, self.now))

        def publish_after_first_stat():
            stamp = read_stamp()
            if worker.pid is None:
                worker.start()
                worker.join(timeout=15)
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                    self.fail('教室索引发布超时')
                self.assertEqual(worker.exitcode, 0)
            return stamp

        with patch.object(rooms, '_cache_stamp', side_effect=publish_after_first_stat), \
                patch.object(rooms, '_build_index', side_effect=AssertionError):
            self.assertIn('东 A 202', self.index()['locations'])

    def test_broken_index_or_failed_save_does_not_pin_memory_version(self):
        self.index()
        self.cache.write_text('{}')
        with patch.object(rooms, 'save_json_file', side_effect=OSError), self.assertRaises(OSError):
            self.index()
        self.path.unlink()
        self.assertFalse(self.index()['occupancy'])

    def test_prebuild_starts_once_per_process(self):
        with patch.object(rooms, '_prebuild_pid', None), patch.object(rooms.threading, 'Thread') as thread, \
                patch.object(rooms.os, 'getpid', side_effect=[1, 1, 2]):
            for _ in range(3):
                rooms.start_classroom_prebuild()
            self.assertEqual(thread.return_value.start.call_count, 2)
            self.assertTrue(thread.call_args.kwargs['daemon'])

    def run_prebuild(self):
        at_four = self.now + timedelta(minutes=1)
        with patch.object(rooms, 'datetime') as clock, \
                patch.object(rooms.time, 'sleep', side_effect=[None, StopIteration]) as sleep:
            clock.now.side_effect = [self.now, at_four, at_four]
            with self.assertRaises(StopIteration):
                rooms._prebuild_loop()
            self.assertEqual(sleep.call_args_list, [call(60), call(86400)])

    def test_prebuild_skips_unused_and_rebuilds_at_four(self):
        with patch.object(rooms, 'get_config', return_value=self.config) as config:
            self.run_prebuild()
            config.assert_not_called()
            self.index()
            self.path.unlink()
            self.run_prebuild()
            config.assert_called_once_with(fresh=True)
            self.assertFalse(json.loads(self.cache.read_text())['occupancy'])

    def test_failed_prebuild_keeps_old_file_and_request_retries(self):
        self.index()
        original = self.cache.read_bytes()
        with patch.object(rooms, 'get_config', return_value=self.config), \
                patch.object(rooms, '_build_index', side_effect=OSError('private_user_path')), \
                self.assertLogs(level='WARNING') as logs:
            self.run_prebuild()
        self.assertNotIn('private_user_path', str(logs.output))
        self.assertEqual(self.cache.read_bytes(), original)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.index()['updated_at'], '2026-03-03 04:00:00')
