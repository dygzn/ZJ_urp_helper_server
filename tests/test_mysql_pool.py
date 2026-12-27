"""只用驱动替身覆盖池容量、事务、异常、配置切换与 fork。"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import patch

import database
from services import mysql_pool


class Cursor:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params):
        if not self.raw:
            raise RuntimeError('closed')
        self.raw.queries.append((sql, params))

    def close(self):
        self.raw = None


class Raw:
    charset = 'utf8mb4'

    def __init__(self):
        self.queries = []
        self.trace = []
        self.closed = False
        self.fail = set()

    def op(self, name):
        self.trace.append(name)
        if name in self.fail:
            raise RuntimeError(name)

    def cursor(self):
        return Cursor(self)

    def commit(self):
        self.op('commit')

    def rollback(self):
        self.op('rollback')

    def _execute_command(self, command, argument):
        assert (command, argument) == (31, b'')
        self.op('reset')

    def _read_ok_packet(self):
        self.op('ok')

    def query(self, sql):
        assert sql == 'SET NAMES utf8mb4, autocommit=0'
        self.op('configure')

    def get_autocommit(self):
        return False

    def select_db(self, name):
        self.op('select:' + name)

    def close(self):
        self.closed = True
        self.op('close')


class MySQLPoolTests(unittest.TestCase):
    def setUp(self):
        self.pool = mysql_pool.MySQLPool(2, wait_seconds=.15)
        self.enterContext(patch.object(mysql_pool, 'pool', self.pool))
        self.addCleanup(self.pool.drain)
        self.config = {'database': {'type': 'mysql', 'mysql': {
            'host': 'fixture.invalid', 'port': 3306, 'user': 'synthetic', 'database': 'a', 'password': 'fake',
        }}}
        self.enterContext(patch.object(database, 'get_config', return_value=self.config))
        self.opened = []

        def connect(db_config, ensure_database):
            raw = Raw()
            self.opened.append(raw)
            return database.MySQLConnectionAdapter(raw)

        self.connect = self.enterContext(patch.object(database, '_connect_mysql', side_effect=connect))

    def test_order_and_old_handles_cannot_execute_on_next_lease(self):
        with database.get_db() as first:
            cursor = first.execute('SELECT ?', (1,))
        with database.get_db() as second:
            self.assertIsNot(first, second)
            self.assertIs(second.conn, self.opened[0])
            with self.assertRaises(RuntimeError):
                first.execute('SELECT 2')
            with self.assertRaises(RuntimeError):
                cursor.execute('SELECT 3', ())
            self.assertEqual(second.conn.trace, ['commit', 'reset', 'ok', 'configure', 'select:a'])
        self.assertEqual(self.connect.call_count, 1)

    def test_commit_failure_preserves_original_exception_despite_failed_rollback(self):
        with self.assertRaisesRegex(RuntimeError, 'commit'):
            with database.get_db() as db:
                db.conn.fail.update({'commit', 'rollback'})
                db.execute("UPDATE orders SET status='paid'")
        raw = self.opened[0]
        self.assertEqual(raw.trace, ['commit', 'rollback', 'close'])
        self.assertEqual(len(raw.queries), 1)
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(self.pool._total, 0)

    def test_failure_during_work_or_reset_discards_only_that_connection(self):
        with self.assertRaisesRegex(ValueError, 'aborted'):
            with database.get_db():
                raise ValueError('aborted')
        self.assertEqual(self.opened[0].trace, ['rollback', 'close'])
        with database.get_db() as db:
            db.conn.fail.add('reset')
        self.assertEqual(self.opened[1].trace, ['commit', 'reset', 'close'])
        self.assertEqual(self.pool._total, 0)

    def test_expiry_stale_socket_and_failed_create_release_slot(self):
        with database.get_db() as first:
            first.conn.fail.add('select:a')
        with database.get_db():
            self.assertTrue(self.opened[0].closed)
        self.pool.idle_seconds = 0
        with patch.object(database, '_connect_mysql', side_effect=OSError('offline')), self.assertRaises(OSError):
            with database.get_db():
                self.fail('must not enter')
        self.assertTrue(self.opened[1].closed)
        self.assertEqual(self.pool._total, 0)

    def test_nested_transactions_have_independent_slots_and_wait_is_bounded(self):
        with database.get_db() as outer, database.get_db() as inner:
            self.assertIsNot(outer.conn, inner.conn)
            with self.assertRaises(TimeoutError):
                with database.get_db():
                    self.fail('overflow')
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(len(self.pool._idle), 2)

    def test_each_connection_setting_invalidates_and_alternate_targets_bypass(self):
        with database.get_db():
            pass
        for name, value in [('password', 'changed'), ('host', 'second.invalid'), ('port', 3310),
                            ('database', 'b'), ('user', 'other')]:
            old = self.opened[-1]
            self.config['database']['mysql'][name] = value
            with database.get_db():
                self.assertTrue(old.closed)
        for options in [dict(ensure_database=True), dict(config_override=self.config)]:
            with database.get_db(**options):
                pass
            self.assertTrue(self.opened[-1].closed)
        with tempfile.TemporaryDirectory() as tmp:
            self.config['database'] = {'type':'sqlite', 'sqlite_path':str(Path(tmp)/'new.db')}
            with database.get_db():
                pass
            self.assertTrue(all(raw.closed for raw in self.opened))

    def test_switch_during_slow_close_never_exceeds_physical_bound(self):
        with database.get_db(), database.get_db():
            pass
        closing, release = Event(), Event()
        close = self.opened[1].close

        def delay():
            closing.set()
            release.wait(timeout=2)
            close()

        def transaction():
            with database.get_db():
                return True

        self.opened[1].close = delay
        self.config['database']['mysql']['database'] = 'new'
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(transaction)
            try:
                self.assertTrue(closing.wait(1))
                self.assertRaises(TimeoutError, pool.submit(transaction).result, 1)
                self.assertEqual(self.connect.call_count, 2)
            finally:
                release.set()
            self.assertTrue(first.result(timeout=1))

    def test_parallel_checkout_never_shares_a_handle(self):
        barrier = Barrier(5)
        active = set()
        lock = Lock()

        def use_connection(_):
            barrier.wait(timeout=2)
            for _ in range(10):
                with database.get_db() as conn:
                    with lock:
                        self.assertNotIn(conn.conn, active)
                        active.add(conn.conn)
                    conn.execute('SELECT 1')
                    with lock:
                        active.remove(conn.conn)
        with ThreadPoolExecutor(5) as workers:
            list(workers.map(use_connection, range(5)))
        self.assertLessEqual(len(self.opened), 2)

    def test_prefork_without_python_callback_replaces_inherited_pool_and_lock(self):
        with database.get_db():
            pass
        inherited = self.opened[0]
        self.pool.pid -= 1  # 模拟宿主在 Python 外 fork，未触发 after_in_child。
        with patch.dict(mysql_pool._worker_pools, {}, clear=True), \
                patch.dict(os.environ, {'URP_MYSQL_POOL_SIZE': '2'}), \
                patch.object(self.pool, '_take', side_effect=AssertionError('继承的池不能借用')):
            for _ in range(20):
                with database.get_db() as conn:
                    self.assertIsNot(conn.conn, inherited)
            current = mysql_pool.pool
            self.assertEqual(current.pid, os.getpid())
            self.assertEqual((current._total, len(current._idle)), (1, 1))
            self.assertEqual(self.connect.call_count, 2)
            self.assertFalse(inherited.closed)
            current.drain()

    def test_concurrent_first_checkout_after_host_fork_uses_one_pool(self):
        self.pool.pid -= 1
        barrier = Barrier(6)

        def create():
            barrier.wait(timeout=3)
            return mysql_pool.MySQLPool(2)

        with patch.dict(mysql_pool._worker_pools, {}, clear=True), \
                patch.object(mysql_pool, '_new_pool', side_effect=create), \
                ThreadPoolExecutor(6) as workers:
            pools = list(workers.map(lambda _: mysql_pool.current_pool(), range(6)))
            self.assertTrue(all(p is pools[0] for p in pools))
            self.assertEqual(mysql_pool.pool.pid, os.getpid())

    def test_disabled_and_invalid_size_and_fork_reset(self):
        with patch.dict(os.environ, {'URP_MYSQL_POOL_SIZE': 'bad'}):
            with self.assertLogs('services.mysql_pool', level='WARNING'):
                self.assertEqual(mysql_pool._new_pool().size, 0)
        with database.get_db():
            pass
        with patch.dict(os.environ, {'URP_MYSQL_POOL_SIZE':'0'}):
            mysql_pool._after_fork()
            self.assertIsNot(mysql_pool.pool, self.pool)
            with database.get_db():
                pass
            self.assertTrue(self.opened[-1].closed)
            self.assertFalse(self.opened[0].closed)
