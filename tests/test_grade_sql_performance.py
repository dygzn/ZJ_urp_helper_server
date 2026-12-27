"""用内存 SQLite 验证定向复查的访问范围和清理写入量。"""
import sqlite3
import unittest
from unittest.mock import patch

import database
from services import grade_alert_service as alerts


TERM = '2026-2027-1'
NOW = 1798500000
ITEM = alerts.NormalizedGradeItem(TERM, 'cno:07|01', '07', '01', '高数', '2', '80', 'hash', 'current')


class GradeSqlTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        database._create_schema_sqlite(self.db)
        database._create_grade_alert_schema(self.db, 'sqlite')
        database._create_indexes(self.db)
        self.sql = []
        self.db.set_trace_callback(self.sql.append)

    def subscribe(self, name, seq='01'):
        self.db.execute("INSERT INTO grade_alert_subscriptions "
                        "(username,state,baseline_ready,created_at,updated_at) VALUES (?,'active',1,'','')", (name,))
        self.db.execute("INSERT INTO grade_alert_courses VALUES (?,?,'key','07',?,'高数','')", (name, TERM, seq))

    def baseline(self, name, *, key=ITEM.course_key, number='07', seq='01', term=TERM,
                 score='', score_hash='hash', updated=''):
        self.db.execute(
            "INSERT INTO grade_alert_baselines "
            "(username,semester,course_key,course_no,course_seq,course_name,credit,score,score_hash,first_seen_at,updated_at) "
            "VALUES (?,?,?,?,?,' 高数 ','2.00',?,?,'',?)",
            (name, term, key, number, seq, score, score_hash, updated),
        )

    def fanout(self):
        self.sql.clear()
        return alerts.enqueue_fanout_for_detected(self.db, 'source', TERM, [ITEM], now_ts=NOW)

    def test_no_target_skips_baselines(self):
        self.subscribe('source')
        self.subscribe('other', '02')
        self.assertEqual(self.fanout(), 0)
        self.assertFalse(any('grade_alert_baselines' in query for query in self.sql))

    def test_only_target_baselines_loaded_and_equivalence_preserved(self):
        for name in ('exact', 'alias', 'name', 'blank', 'other_term', 'different_seq', 'missing'):
            self.subscribe(name)
        self.subscribe('outsider', '02')
        self.baseline('outsider')
        self.baseline('exact')
        self.baseline('alias', key='old', seq='')
        self.baseline('name', key='old', number='', seq='')
        self.baseline('blank', score_hash='')
        self.baseline('other_term', term='2025-2026-1')
        self.baseline('different_seq', key='old', seq='02')
        with patch.object(alerts, '_find_equivalent_baseline', wraps=alerts._find_equivalent_baseline) as match:
            self.assertEqual(self.fanout(), 4)
            self.assertEqual(match.call_count, 4)
        query, = (q for q in self.sql if 'FROM grade_alert_baselines' in q)
        self.assertNotIn('outsider', query)
        self.assertTrue(any('SEARCH grade_alert_baselines' in row[3]
                            for row in self.db.execute('EXPLAIN QUERY PLAN ' + query)))
        self.assertEqual([row[0] for row in self.db.execute('SELECT username FROM grade_alert_fanout_tasks ORDER BY id')],
                         ['blank', 'different_seq', 'missing', 'other_term'])
        self.assertEqual(self.fanout(), 0)

    def test_large_class_bounded_parameters(self):
        self.db.set_trace_callback(None)
        for i in range(1050):
            self.subscribe(f'student{i:04d}')
        self.baseline('student1049')
        if hasattr(self.db, 'setlimit'):
            self.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        self.assertEqual(self.fanout(), 1049)
        self.assertFalse(self.db.execute(
            "SELECT 1 FROM grade_alert_fanout_tasks WHERE username='student1049'").fetchone())

    def test_case_insensitive_lookup_does_not_exclude_different_account(self):
        # 模拟 MySQL 忽略账号大小写的 IN 匹配。原集合按 Python 字符串精确区分。
        self.subscribe('Student')
        self.baseline('student')
        self.db.execute('ALTER TABLE grade_alert_baselines RENAME TO original_baselines')
        self.db.execute('CREATE VIEW grade_alert_baselines AS SELECT username COLLATE NOCASE AS username, '
                        'semester,course_key,course_no,course_seq,course_name,credit,score_hash FROM original_baselines')
        self.assertTrue(self.db.execute("SELECT 1 FROM grade_alert_baselines WHERE username IN ('Student')").fetchone())
        self.assertEqual(self.fanout(), 1)
        self.assertEqual(self.db.execute('SELECT username FROM grade_alert_fanout_tasks').fetchone()[0], 'Student')

    def test_cleanup_rolls_back_both_updates_on_failure(self):
        self.baseline('user', score='80')
        self.db.execute("INSERT INTO grade_alert_deliveries "
                        "(username,email,subscription_version,include_scores,payload_json,status,created_at,updated_at) "
                        "VALUES ('user','',1,1,'original','unknown_outcome','','')")
        self.db.execute("CREATE TRIGGER fail_clear BEFORE UPDATE ON grade_alert_baselines "
                        "BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
        self.db.commit()
        with patch.object(alerts, 'get_db', return_value=self.db), self.assertRaisesRegex(
                sqlite3.IntegrityError, 'test rollback'):
            alerts.cleanup_grade_alert_records(now_ts=NOW, retention_days=30)
        self.assertEqual(self.db.execute('SELECT score FROM grade_alert_baselines').fetchone()[0], '80')
        self.assertEqual(self.db.execute('SELECT payload_json FROM grade_alert_deliveries').fetchone()[0], 'original')

    def test_cleanup_skips_empty_values_and_preserves_cutoff_and_lease(self):
        cutoff = alerts._now_iso(NOW - 30 * 86400)
        old = alerts._now_iso(NOW - 30 * 86400 - 1)
        for name, score, payload, updated in [('empty', '', '{}', old), ('spaces', '  ', '{} ', old),
                                              ('value', '80', '{"a":1}', old), ('limit', '90', '{"b":2}', cutoff)]:
            self.baseline(name, score=score, updated=updated)
            self.db.execute("INSERT INTO grade_alert_deliveries "
                            "(username,email,subscription_version,include_scores,payload_json,status,created_at,updated_at,delivery_uid) "
                            "VALUES (?,'',1,1,?,'unknown_outcome','',?,?)", (name, payload, updated, name))
        self.db.commit()
        self.sql.clear()
        before = self.db.total_changes

        def verify(conn):
            self.assertIs(conn, self.db)
            self.assertTrue(conn.in_transaction)

        with patch.object(alerts, 'get_db', return_value=self.db):
            for _ in range(2):
                counts = alerts.cleanup_grade_alert_records(now_ts=NOW, retention_days=30, lease_verifier=verify)
                self.assertEqual(counts, dict(codes=0, unsub_tokens=0, fanout=0, deliveries=0))
                self.assertEqual(self.db.total_changes - before, 4)
        self.assertEqual(dict(self.db.execute('SELECT username,score FROM grade_alert_baselines')),
                         dict(empty='', spaces='', value='', limit='90'))
        self.assertEqual(dict(self.db.execute('SELECT username,payload_json FROM grade_alert_deliveries')),
                         dict(empty='{}', spaces='{}', value='{}', limit='{"b":2}'))
        query = next(q for q in self.sql if q.startswith('UPDATE grade_alert_baselines'))
        self.assertTrue(any('idx_grade_alert_baselines_cleanup' in row[3]
                            for row in self.db.execute('EXPLAIN QUERY PLAN ' + query)))


if __name__ == '__main__':
    unittest.main()
