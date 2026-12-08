import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import get_db, init_db
from services import member_service as member


class ReferralScopeTests(unittest.TestCase):
    def test_one_inviters_history_does_not_scan_other_paid_orders(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {'database': {'sqlite_path': str(Path(directory) / 'ledger.db')}}
            init_db(config)
            with get_db(config) as conn:
                paid = '2026-09-10T00:00:00'
                conn.execute('INSERT INTO invitations (inviter_username,invitee_username,create_time) VALUES (?,?,?)',
                             ('target', 'student-0', paid))
                conn.executemany(
                    """INSERT INTO orders (order_no, username, device_id, member_type, amount, status, create_time)
                       VALUES (?, ?, 'test-device', 'basic', '3.00', 'paid', ?)""",
                    [(f'order-{i}', f'student-{i}', paid) for i in range(3000)],
                )
                # SQLite interrupts the statement if it walks unrelated paid orders.
                conn.set_progress_handler(lambda: 1, 1000)
                try:
                    rows = member._fetch_first_paid_rows(conn, 'target')
                finally:
                    conn.set_progress_handler(None, 0)
                self.assertEqual([row['order_no'] for row in rows], ['order-0'])

    def test_targeted_payment_only_reads_its_inviter_and_global_reconciliation_still_works(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {'database': {'sqlite_path': str(Path(directory) / 'ledger.db')}}
            init_db(config)
            with get_db(config) as conn:
                date = '2026-09-10T00:00:00'
                conn.executemany(
                    'INSERT INTO invitations (inviter_username, invitee_username, create_time) VALUES (?, ?, ?)',
                    [('a', 'invited-a', date), ('b', 'invited-b', date)],
                )
                conn.executemany(
                    """INSERT INTO orders (order_no, username, device_id, member_type, amount, status, create_time)
                       VALUES (?, ?, 'test-device', 'basic', '3.00', 'paid', ?)""",
                    [('a-order', 'invited-a', date), ('b-order', 'invited-b', date),
                     ('direct-order', 'no-inviter', date)],
                )
                with patch.object(member, '_fetch_first_paid_rows', wraps=member._fetch_first_paid_rows) as scan:
                    self.assertEqual(member.ensure_invitation_earnings(conn, order_no='direct-order'), 0)
                    scan.assert_not_called()
                    self.assertEqual(member.ensure_invitation_earnings(conn, order_no='a-order'), 1)
                    scan.assert_called_once_with(conn, 'a')
                self.assertEqual(member.ensure_invitation_earnings(conn), 1)
                self.assertEqual(member.ensure_invitation_earnings(conn), 0)
                self.assertEqual([row['order_no'] for row in conn.execute(
                    'SELECT order_no FROM invitation_earnings ORDER BY order_no'
                )], ['a-order', 'b-order'])

                campaign = {'id': 'review-campaign', 'start_at': '2026-09-01T00:00:00',
                            'end_at': '2026-09-30T23:59:59', 'target_count': 1, 'bonus': '3.00'}
                with patch.object(member, 'REFERRAL_MILESTONES', [campaign]):
                    member.ensure_invitation_earnings(conn, order_no='direct-order')
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM invitation_milestone_rewards').fetchone()[0], 0)
                    member.ensure_invitation_earnings(conn, inviter_username='a')
                    self.assertEqual(conn.execute('SELECT username FROM invitation_milestone_rewards').fetchone()[0], 'a')
                    member.ensure_invitation_earnings(conn)
                    member.ensure_invitation_earnings(conn)
                self.assertEqual([tuple(row) for row in conn.execute(
                    'SELECT username, amount FROM invitation_milestone_rewards ORDER BY username'
                )], [('a', '3.00'), ('b', '3.00')])
