from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from services import activity_service, site_stats
from services.weekly_activity import WeeklyActivity


class SiteStatsTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / 'weekly.db'
        self.tracker = WeeklyActivity(self.path)
        self.enterContext(patch.object(site_stats, 'weekly_activity', self.tracker))
        self.addCleanup(site_stats._summary.cache_clear)

    def test_window_and_workers(self):
        self.assertEqual(self.tracker.snapshot(100), {'active_days': 1, 'active_users': 0})
        self.tracker.record('old', 100)
        self.tracker.record('repeat', 100)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda day: WeeklyActivity(self.path).record('repeat', day), [103, 102, 106, 101]))
        self.assertEqual(self.tracker.snapshot(106), {'active_days': 7, 'active_users': 2})
        self.assertEqual(WeeklyActivity(self.path).snapshot(107)['active_users'], 1)
        self.assertEqual(self.tracker.snapshot(113)['active_users'], 0)
        self.assertNotIn(b'repeat', self.path.read_bytes())

    def test_aggregate_and_beijing_dates(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE users(username, bind_time);
            CREATE TABLE user_account(username, registered_at);
            INSERT INTO users VALUES ('a','2026-02-02'), ('b','bad'), ('c','2027-01-01');
            INSERT INTO user_account VALUES ('a','2026-01-31T18:00:00Z');
        """)
        with patch.object(site_stats, 'get_db', return_value=nullcontext(db)):
            result = site_stats._summary(date(2026, 2, 3), 0)
        self.assertEqual(result, dict(total_users=3, running_days=3))

    def test_today_uses_live_admin_total_without_source_breakdown(self):
        snapshots = [{'active_users': 42, 'sources': {'web': 40}}, {'active_users': 43}]
        with patch.object(site_stats, 'historical_users', return_value=[]), \
                patch.object(site_stats, 'get_db', return_value=nullcontext()), \
                patch.object(activity_service.daily_activity, 'snapshot', side_effect=snapshots):
            for count in (42, 43):
                self.assertEqual(site_stats.site_stats(), dict(total_users=0, active_days=1, active_users=count))

    def test_multiple_days_keep_unique_accounts(self):
        today = activity_service.datetime.now(activity_service.BEIJING_TIME).date().toordinal()
        self.tracker.record('a', today - 1)
        self.tracker.record('a', today)
        self.tracker.record('b', today)
        with patch.object(site_stats, 'historical_users', return_value=[]), \
                patch.object(site_stats, 'get_db', return_value=nullcontext()), \
                patch.object(site_stats, 'get_today_activity') as daily:
            self.assertEqual(site_stats.site_stats(), dict(total_users=0, active_days=2, active_users=2))
            daily.assert_not_called()

    def test_independent_failures(self):
        with patch.object(activity_service.daily_activity, 'record', side_effect=OSError), \
                patch.object(activity_service, 'weekly_activity', self.tracker):
            activity_service._record_safely(activity_service.daily_activity, 'a', 'web')
        today = activity_service.datetime.now(activity_service.BEIJING_TIME).date()
        self.assertEqual(self.tracker.snapshot(today.toordinal())['active_users'], 1)
        with patch.object(activity_service.daily_activity, 'record') as daily, \
                patch.object(activity_service.weekly_activity, 'record', side_effect=sqlite3.Error):
            activity_service._record_safely(activity_service.daily_activity, 'b', 'app')
            daily.assert_called_once()
