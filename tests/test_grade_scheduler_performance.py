"""调度器离线对照。用完整名单、出队次数和写事务数验证优化，不依赖机器速度。"""
import json
import os
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
from services import grade_alert_scheduler as scheduler, grade_alert_service as alerts


NOW = 1798500000
TERM = '2026-2027-1'
INTERVAL = 900
URL = 'https://example.invalid/'


def reference_plan(groups, checked, rotated, warm):
    """原轮换策略的直接实现。每次贪心选择都重新遍历所有候选。"""
    due = set().union(*groups.values())
    for name in groups:
        if NOW - checked[name] < INTERVAL:
            due.difference_update(groups[name])
    result = []
    while due:
        scores = [(rotated[name], -len(keys & due), name not in warm, name)
                  for name, keys in groups.items() if keys & due]
        name = min(scores)[-1]
        result.append(name)
        due.difference_update(groups[name])
    return result


class SchedulerPlanTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        database._create_grade_alert_schema(self.conn, 'sqlite')

    def subscribe(self, name, *, state='active', ready=1, checked=NOW, rotated=0, after=0, term=TERM):
        iso = alerts._now_iso
        self.conn.execute(
            "INSERT INTO grade_alert_subscriptions (username,state,baseline_ready,last_checked_at,"
            "last_sentinel_at,next_check_after,schedule_semester,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (name, state, ready, iso(checked), iso(rotated) if rotated else None,
             iso(after) if after else None, term, iso(NOW), iso(NOW)),
        )

    def course(self, name, code, seq='01', term=TERM):
        self.conn.execute("INSERT INTO grade_alert_courses VALUES (?,?,?,?,?,?,?)",
                          (name, term, code + ':' + seq, code, seq, code, alerts._now_iso(NOW)))

    def test_equivalent_complete_plans_with_overlap_prefix_backoff_and_ties(self):
        for seed in range(30):
            rng = random.Random(seed)
            groups, checked, rotated, warm = {}, {}, {}, set()
            self.conn.execute('DELETE FROM grade_alert_subscriptions')
            self.conn.execute('DELETE FROM grade_alert_courses')
            for i in range(50):
                name = f'guest{i}' if i % 11 == 0 else str(8000000000 + i + i // 20 * 1000)
                state = 'active' if i % 13 else 'off'
                ready = int(i % 17 != 0)
                after = NOW + 1 if i % 19 == 0 else NOW
                checked[name] = NOW - rng.choice([899, 900, 3600, 7200])
                rotated[name] = rng.choice([0, 0, NOW - 200, NOW - 300])
                if rng.choice([0, 1]):
                    warm.add(name)
                self.subscribe(name, state=state, ready=ready, checked=checked[name],
                               rotated=rotated[name], after=after)
                keys = {(str(rng.randrange(10)), str(rng.randrange(3))) for _ in range(rng.randrange(6))}
                for code, seq in keys:
                    self.course(name, code, seq)
                self.course(name, 'no-seq', '')
                self.course(name, 'old', term='2025-2026-2')
                if state == 'active' and ready and after <= NOW:
                    groups[name] = keys or ({name[:7]} if name.isdigit() else set())
            with self.subTest(seed=seed), patch.object(scheduler, 'user_cookie_exists', lambda n, url: n in warm):
                plan = scheduler._select_sentinel_plan(self.conn, TERM, sentinel_interval=INTERVAL,
                                                        now_ts=NOW, urp_url=URL)
                self.assertEqual(plan, reference_plan(groups, checked, rotated, warm))

    def test_iteration_after_connection_closed(self):
        self.subscribe('alice', checked=NOW - INTERVAL)
        self.course('alice', 'x')
        plan = scheduler._iter_sentinel_plan(self.conn, TERM, sentinel_interval=INTERVAL, now_ts=NOW, urp_url='')
        self.conn.close()
        self.assertEqual(list(plan), ['alice'])

    def setup_tick(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.config = {'semester_start': '2026-09-01'}
        for module, attr, value in (
            (scheduler, 'get_db', self.conn),
            (scheduler, 'get_config', self.config),
            (alerts, 'get_config', self.config),
            (scheduler, 'get_current_urp_url', URL),
            (scheduler, 'is_grade_alert_service_available', True),
            (scheduler, 'user_cookie_exists', False),
            (scheduler, 'deliver_pending_emails', {}),
            (scheduler, 'cleanup_grade_alert_records', None),
        ):
            self.enterContext(patch.object(module, attr, return_value=value))
        self.check = self.enterContext(patch.object(scheduler, '_process_single_user_check',
                                                    side_effect=AssertionError('意外查分')))
        self.sql = []
        self.conn.set_trace_callback(self.sql.append)

    def tick(self, **kwargs):
        self.conn.commit()
        self.sql.clear()
        cfg = scheduler.SchedulerConfig(night_start_hour=0, night_end_hour=0, min_request_interval=0, **kwargs)
        return scheduler.run_scheduler_tick(scheduler_config=cfg, now_ts=NOW)

    def test_refills_after_rejection_and_stops_popping_at_budget(self):
        self.setup_tick()
        for name in 'abcdef':
            self.subscribe(name, checked=NOW - INTERVAL)
            self.course(name, name)

        def check(name, **kwargs):
            self.assertFalse(self.conn.in_transaction)
            return dict(checked=name != 'a', detected=0, fanout=0, transient=False)

        self.check.side_effect = check
        with patch.object(scheduler, 'heappop', wraps=scheduler.heappop) as pop:
            summary = self.tick(max_checks_per_tick=2)
        self.assertEqual(summary['sentinel_checks'], 2)
        self.assertEqual([call.args[0] for call in self.check.call_args_list], list('abc'))
        self.assertEqual(pop.call_count, 3)

    def test_write_transactions_only_for_changes_and_once_per_rollover(self):
        self.setup_tick()
        self.tick()
        fixed_cost = self.sql.count('BEGIN IMMEDIATE')
        for i in range(50):
            self.subscribe(f'guest{i}')
        self.subscribe('alice', term='')
        self.tick()
        self.assertEqual(self.sql.count('BEGIN IMMEDIATE'), fixed_cost + 1)
        self.tick()
        self.assertEqual(self.sql.count('BEGIN IMMEDIATE'), fixed_cost)

        path = Path('user_data/alice/schedule.json')
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'1': [{'course_no': 'x', 'course_seq': '01'}]}))
        self.tick()
        self.assertEqual(self.sql.count('BEGIN IMMEDIATE'), fixed_cost + 1)
        self.assertEqual(self.conn.execute('SELECT course_no FROM grade_alert_courses').fetchone()[0], 'x')

        self.config['semester_start'] = '2027-03-01'
        self.course('alice', 'from-grade', term='2026-2027-2')
        self.tick()
        self.assertEqual(self.sql.count('BEGIN IMMEDIATE'), fixed_cost + 1)
        self.tick()
        self.assertEqual(self.sql.count('BEGIN IMMEDIATE'), fixed_cost)
        self.assertEqual([r[0] for r in self.conn.execute('SELECT course_no FROM grade_alert_courses')], ['from-grade'])
        path.unlink()
        self.tick()
        self.assertEqual(self.sql.count('BEGIN IMMEDIATE'), fixed_cost + 1)
        version = self.conn.execute("SELECT schedule_semester,schedule_mtime_ns FROM grade_alert_subscriptions "
                                    "WHERE username='alice'").fetchone()
        self.assertEqual(tuple(version), ('2026-2027-2', 0))

    def test_preselection_cannot_overwrite_new_subscription_version(self):
        self.setup_tick()
        self.subscribe('alice')
        self.course('alice', 'original')
        path = Path('user_data/alice/schedule.json')
        path.parent.mkdir(parents=True)
        path.write_text('{}')

        def concurrent_edit(name):
            self.assertFalse(self.conn.in_transaction)
            with self.conn:
                self.conn.execute("UPDATE grade_alert_subscriptions SET version=version+1 WHERE username=?", (name,))
            return path.stat().st_mtime_ns

        with patch.object(scheduler, '_schedule_file_mtime_ns', concurrent_edit):
            self.tick()
        self.assertEqual(self.conn.execute('SELECT course_no FROM grade_alert_courses').fetchone()[0], 'original')
        self.tick()
        self.assertIsNone(self.conn.execute('SELECT 1 FROM grade_alert_courses').fetchone())

    def test_lost_lease_between_scan_and_write_aborts_without_sync_or_delivery(self):
        self.setup_tick()
        self.subscribe('alice')
        self.course('alice', 'original')

        def takeover(name):
            with self.conn:
                self.conn.execute("UPDATE grade_alert_leases SET owner_id='other'")
            return 1

        with patch.object(scheduler, '_schedule_file_mtime_ns', takeover), \
             patch.object(scheduler, 'sync_user_courses_from_schedule') as sync:
            result = self.tick()
            sync.assert_not_called()
        self.assertTrue(result['lease_lost'])
        scheduler.deliver_pending_emails.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT owner_id FROM grade_alert_leases').fetchone()[0], 'other')
