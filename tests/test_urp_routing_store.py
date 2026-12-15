import multiprocessing
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from services import urp_routing_store as routing


URLS = tuple(f'http://urp-{index}.example/' for index in range(4))
VPN_URL = 'http://vpn.example/urp/'
NOW = datetime(2026, 1, 5, 0, 5, tzinfo=timezone(timedelta(hours=8))).timestamp()


def initialize_worker(barrier):
    global worker_barrier
    worker_barrier = barrier


def reserve_in_worker(_):
    worker_barrier.wait(timeout=10)
    return os.getpid(), [routing.reserve_login(URLS, source='web', now=NOW) for _ in range(5)]


class RoutingStoreTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'routing.db'
        self.enterContext(patch.dict(os.environ, {'URP_ROUTING_DB_PATH': str(self.path)}))
        self.settings = {
            'mode': 'direct',
            'direct_urls': [{'url': url, 'enabled': True} for url in URLS],
            'vpn_url': VPN_URL,
        }

    def reserve(self, now=NOW, urls=URLS[:1]):
        return routing.reserve_login(urls, source='web', now=now)

    def metrics(self, now=NOW):
        return {row['url']: row for row in routing.get_login_metrics(self.settings, now=now, require_verified=False)}

    def test_existing_data_verification_still_counts_as_successful_login(self):
        url = URLS[0]
        routing.get_login_metrics(self.settings, now=NOW, require_verified=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute('INSERT INTO route_verification VALUES (?, ?, ?)', (url, 'data_verified', NOW))
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW, require_verified=True)[0]['status'], 'verified')
        self.assertIsNotNone(routing.reserve_login([url], source='web', now=NOW, require_verified=True))

    def test_verified_mode_excludes_unverified_and_failed_lines_until_successful_probe(self):
        url = URLS[0]
        self.assertIsNone(routing.reserve_login([url], source='web', now=NOW, require_verified=True))
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW, require_verified=True)[0]['status'], 'unverified')
        probe = routing.claim_route_probe(url, now=NOW)
        self.assertIsNone(routing.claim_route_probe(URLS[1], now=NOW + 1))
        self.assertIsNone(routing.reserve_login([url], source='web', now=NOW + 1, require_verified=True))
        routing.finish_route_probe(probe, success=True)
        lease = routing.reserve_login([url], source='web', now=NOW + 2, require_verified=True)
        self.assertIsNotNone(lease)
        routing.settle_login(lease, 'unavailable', now=NOW + 3, require_verified=True)
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 40, require_verified=True)[0]['status'], 'quarantined')
        self.assertIsNone(routing.reserve_login([url], source='web', now=NOW + 40, require_verified=True))
        self.assertTrue(routing.all_routes_in_cooldown([url], now=NOW + 40, require_verified=True))
        self.assertFalse(routing.all_routes_in_cooldown(URLS, now=NOW + 40, require_verified=True))
        failed = routing.claim_route_probe(url, now=NOW + 61)
        routing.finish_route_probe(failed, success=False)
        self.assertIsNone(routing.reserve_login([url], source='web', now=NOW + 62, require_verified=True))
        recovered = routing.claim_route_probe(url, now=NOW + 122)
        routing.finish_route_probe(recovered, success=True)
        self.assertIsNotNone(routing.reserve_login([url], source='web', now=NOW + 123, require_verified=True))

    def test_direct_health_is_default_and_normal_success_can_verify(self):
        with patch('services.config_service.get_urp_routing', return_value=self.settings), \
                patch.dict(os.environ, {'URP_PROBE_USERNAME': '', 'URP_PROBE_PASSWORD': ''}):
            lease = self.reserve()
            self.assertIsNotNone(lease)
            routing.settle_login(lease, 'success', now=NOW + 1)
            self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 1)[0]['status'], 'verified')
            failed = self.reserve(now=NOW + 2)
            routing.settle_login(failed, 'unavailable', now=NOW + 3)
            self.assertIsNone(self.reserve(now=NOW + 50))
            self.assertIsNotNone(self.reserve(now=NOW + 50, urls=[VPN_URL]))

    def test_due_probe_rotates_across_workers(self):
        first = routing.claim_due_probe(URLS[:2], now=NOW)
        self.assertEqual(first[0], URLS[0])
        self.assertIsNone(routing.claim_due_probe(URLS[:2], now=NOW + 1))
        second = routing.claim_due_probe(URLS[:2], now=NOW + 60)
        self.assertEqual(second[0], URLS[1])
        self.assertIsNone(routing.claim_due_probe(URLS[:2], now=NOW + 120))
        self.assertEqual(routing.claim_due_probe(URLS[:2], now=NOW + 300)[0], URLS[0])

    def test_stale_verified_line_waits_for_new_probe_and_allows_no_user_trial(self):
        url = URLS[0]
        routing.finish_route_probe(routing.claim_route_probe(url, now=NOW), success=True)
        with patch.object(routing, 'can_probe_url', return_value=True):
            self.assertIsNotNone(routing.reserve_login([url], source='web', now=NOW + 899, require_verified=True))
            self.assertIsNone(routing.reserve_login([url], source='web', now=NOW + 900, require_verified=True))
            self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 900)[0]['status'], 'unverified')
            self.assertFalse(routing.all_routes_in_cooldown([url], now=NOW + 900, require_verified=True))

    def test_account_rejection_pauses_dedicated_probe_without_quarantining_route(self):
        url = URLS[0]
        probe = routing.claim_route_probe(url, now=NOW)
        routing.finish_route_probe(probe, success=None, account_rejected=True)
        self.assertIsNone(routing.claim_due_probe(URLS, now=NOW + 899))
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 899)[0]['status'], 'unverified')
        self.assertIsNotNone(routing.claim_due_probe(URLS, now=NOW + 900))

    def test_old_login_failure_cannot_undo_newer_successful_probe(self):
        url = URLS[0]
        routing.finish_route_probe(routing.claim_route_probe(url, now=NOW), success=True)
        old = routing.reserve_login([url], source='web', now=NOW + 55, require_verified=True)
        routing.finish_route_probe(routing.claim_route_probe(url, now=NOW + 61), success=True)
        routing.settle_login(old, 'timeout', now=NOW + 62, require_verified=True)
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 63, require_verified=True)[0]['status'], 'verified')

    def test_in_flight_probe_cannot_restore_a_route_after_it_is_quarantined(self):
        url = URLS[0]
        routing.finish_route_probe(routing.claim_route_probe(url, now=NOW), success=True)
        login = routing.reserve_login([url], source='web', now=NOW + 59, require_verified=True)
        early_probe = routing.claim_route_probe(url, now=NOW + 60)

        routing.settle_login(login, 'unavailable', now=NOW + 61, require_verified=True)
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 61)[0]['status'], 'quarantined')
        self.assertFalse(routing.finish_route_probe(early_probe, success=True))
        self.assertIsNone(routing.reserve_login([url], source='web', now=NOW + 121, require_verified=True))

        new_probe = routing.claim_route_probe(url, now=NOW + 121)
        self.assertTrue(routing.finish_route_probe(new_probe, success=True))
        self.assertEqual(routing.get_login_metrics(self.settings, now=NOW + 122)[0]['status'], 'verified')

    def test_recovery_releases_invalidated_probe_without_resetting_scheduled_interval(self):
        url = URLS[0]
        routing.finish_route_probe(routing.claim_route_probe(url, now=NOW), success=False)
        first = routing.claim_route_probe(url, recovery=True, now=NOW + 1)
        with patch('services.config_service.get_urp_routing', return_value=self.settings):
            routing.mark_route_unavailable(url, NOW + 2)
        with self.assertRaises(routing.RecoveryBlocked):
            routing.claim_route_probe(url, recovery=True, now=NOW + 3)
        self.assertFalse(routing.finish_route_probe(first, success=True))
        retry = routing.claim_route_probe(url, recovery=True, now=NOW + 4)
        self.assertTrue(routing.finish_route_probe(retry, success=True))
        self.assertIsNone(routing.claim_due_probe([url], now=NOW + 303))
        self.assertIsNotNone(routing.claim_due_probe([url], now=NOW + 304))

    def test_multiple_processes_reserve_evenly_with_unique_leases(self):
        context = multiprocessing.get_context('spawn')
        barrier = context.Barrier(4)
        with ProcessPoolExecutor(
            max_workers=4, mp_context=context, initializer=initialize_worker, initargs=(barrier,),
        ) as executor:
            workers = list(executor.map(reserve_in_worker, range(4), timeout=15))

        self.assertEqual(len({pid for pid, _ in workers}), 4)
        leases = [lease for _, batch in workers for lease in batch]
        self.assertEqual(Counter(lease.url for lease in leases), dict.fromkeys(URLS, 5))
        self.assertEqual(len({lease.id for lease in leases}), 20)
        counts = self.metrics()
        self.assertEqual([counts[url]['in_flight'] for url in URLS], [5] * 4)

    def test_finished_attempts_count_toward_the_sixty_second_tie_break(self):
        for offset in range(4):
            lease = self.reserve(NOW + offset, URLS)
            self.assertEqual(lease.url, URLS[offset])
            routing.settle_login(lease, 'success', now=NOW + offset)

        self.assertEqual(self.reserve(NOW + 4, URLS).url, URLS[0])
        self.assertEqual(self.reserve(NOW + 65, URLS).url, URLS[1])

    def test_upstream_failures_open_cooldown_then_allow_only_one_probe(self):
        for offset, outcome in enumerate(('unavailable', 'timeout', 'unavailable')):
            lease = self.reserve(NOW + offset)
            self.assertTrue(routing.settle_login(lease, outcome, now=NOW + offset))

        self.assertEqual(self.metrics(NOW + 31)[URLS[0]]['status'], 'cooldown')
        self.assertIsNone(self.reserve(NOW + 31))
        probe = self.reserve(NOW + 32)
        self.assertIsNotNone(probe)
        self.assertEqual(self.metrics(NOW + 32)[URLS[0]]['status'], 'probing')
        self.assertIsNone(self.reserve(NOW + 32))

        routing.settle_login(probe, 'rejected', now=NOW + 33)
        self.assertEqual(self.metrics(NOW + 33)[URLS[0]]['status'], 'ready')
        next_lease = self.reserve(NOW + 33)
        routing.settle_login(next_lease, 'timeout', now=NOW + 33)
        self.assertEqual(self.metrics(NOW + 33)[URLS[0]]['status'], 'ready')

    def test_internal_result_leaves_failure_streak_and_rejection_resets_it(self):
        for offset, outcome in enumerate(('timeout', 'unavailable', 'internal', 'rejected', 'timeout', 'internal', 'timeout')):
            lease = self.reserve(NOW + offset)
            routing.settle_login(lease, outcome, now=NOW + offset)

        self.assertEqual(self.metrics(NOW + 6)[URLS[0]]['status'], 'ready')
        lease = self.reserve(NOW + 7)
        routing.settle_login(lease, 'unavailable', now=NOW + 7)
        self.assertEqual(self.metrics(NOW + 7)[URLS[0]]['status'], 'cooldown')

    def test_older_attempt_cannot_change_an_open_route_or_extend_its_cooldown(self):
        older_success = self.reserve()
        older_timeout = self.reserve()
        for _ in range(3):
            lease = self.reserve()
            routing.settle_login(lease, 'timeout', now=NOW + 1)

        routing.settle_login(older_success, 'success', now=NOW + 29)
        routing.settle_login(older_timeout, 'timeout', now=NOW + 30)
        self.assertIsNone(self.reserve(NOW + 30))
        self.assertIsNotNone(self.reserve(NOW + 31))

    def test_timed_out_worker_retains_occupancy_and_cannot_rewrite_its_result(self):
        lease = self.reserve()
        self.assertTrue(routing.settle_login(lease, 'timeout', release=False, now=NOW + 8))
        self.assertEqual(self.metrics(NOW + 9)[URLS[0]]['in_flight'], 1)
        self.assertFalse(routing.settle_login(lease, 'success', release=False, now=NOW + 12))
        routing.release_login(lease)
        routing.release_login(lease)

        row = self.metrics(NOW + 12)[URLS[0]]
        self.assertEqual(row['in_flight'], 0)
        self.assertEqual(row['success_15m'], 0)
        self.assertEqual(row['timeouts_15m'], 1)
        self.assertEqual(row['p95_ms'], 8000)

    def test_crashed_lease_expires_and_cannot_settle(self):
        lease = self.reserve()
        self.assertEqual(self.metrics(NOW + 119)[URLS[0]]['in_flight'], 1)
        self.assertEqual(self.metrics(NOW + 120)[URLS[0]]['in_flight'], 0)
        self.assertFalse(routing.settle_login(lease, 'success', now=NOW + 120))
        self.assertEqual(self.metrics(NOW + 121)[URLS[0]]['attempts_15m'], 1)

    def test_metrics_follow_shanghai_midnight_and_route_mode(self):
        outcomes = ('rejected', 'success', 'timeout', 'unavailable', 'internal')
        for offset, outcome in zip((-301, 0, 5, 10, 15), outcomes):
            lease = self.reserve(NOW + offset)
            routing.settle_login(lease, outcome, now=NOW + offset + 2)

        self.settings['direct_urls'][1]['enabled'] = False
        rows = self.metrics(NOW + 20)
        self.assertEqual(rows[URLS[0]], {
            'url': URLS[0], 'kind': 'direct', 'status': 'ready', 'in_flight': 0,
            'attempts_15m': 5, 'attempts_today': 4, 'success_15m': 1,
            'timeouts_15m': 1, 'failures_15m': 1, 'rejections_15m': 1, 'p95_ms': 2000,
        })
        self.assertEqual(rows[URLS[1]]['status'], 'disabled')
        self.assertEqual(rows[VPN_URL]['status'], 'standby')
        self.settings['mode'] = 'vpn'
        rows = self.metrics(NOW + 20)
        self.assertEqual(rows[URLS[0]]['status'], 'standby')
        self.assertEqual(rows[VPN_URL]['status'], 'ready')
        self.assertIsNone(rows[VPN_URL]['p95_ms'])

    def test_reservation_prunes_old_attempts_and_records_only_source_categories(self):
        routing.reserve_login(URLS[:1], source='automatic', now=NOW - 2 * 86400 - 1)
        routing.reserve_login(URLS[:1], source='miniprogram', now=NOW - 86400)
        routing.reserve_login(URLS[:1], source='student-123456', now=NOW)

        with closing(sqlite3.connect(self.path)) as connection:
            sources = connection.execute('SELECT source FROM login_attempts ORDER BY started_at').fetchall()
        self.assertEqual(sources, [('miniprogram',), ('unknown',)])

    def test_affinity_uses_digest_and_rejects_an_older_completion(self):
        self.assertIsNone(routing.get_affinity('student-123456'))
        routing.remember_affinity('student-123456', URLS[1], NOW + 1)
        routing.remember_affinity('student-123456', URLS[0], NOW)
        self.assertEqual(routing.get_affinity('student-123456'), URLS[1])
        self.assertNotIn(b'student-123456', self.path.read_bytes())
