"""Offline expiry paging and paid fixture boundaries. No database connections."""
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import Mock, patch
import os

import direct_fixture_credits as grants
from shared import credit_ledger as ledger, credit_expiry as expiry


class Sweep(TestCase):
    def test_carries_first_cutoff_across_conflicts_and_wraps(self):
        cur = Mock()
        rows = [dict(id=i, deadline_us=7, owner_id='a', order_key=str(i), amount_units=i*7, sweep_us=9) for i in (1, 2)]
        cur.fetchall.side_effect = [[rows[0]], [rows[1]], [], [rows[0]]]
        with patch.object(expiry.db, 'tx', side_effect=lambda: nullcontext(cur)), \
                patch.object(expiry, '_process', side_effect=[ledger.LedgerError(), 1, 1]):
            first = expiry.run_once(limit=1)
            self.assertEqual((first['page_items'], first['page_units'], first['page_max_overdue_seconds']), (1, 7, 0))
            self.assertEqual(first['next_cursor'], (7, 1, 9))
            self.assertEqual(first['failures'], [(1, 'credit_conflict')])
            second = expiry.run_once(limit=1, after=first['next_cursor'])
            self.assertEqual(second['next_cursor'], (7, 2, 9))
            end = expiry.run_once(limit=1, after=second['next_cursor'])
            self.assertIsNone(end['next_cursor'])
            self.assertEqual(expiry.run_once(limit=1, after=end['next_cursor'])['released'], 1)
        scans = [c.args for c in cur.execute.call_args_list if 'credit_order_items' in c.args[0]]
        self.assertEqual(len(scans), 4)
        self.assertIn(ledger._NOW, scans[0][0])
        self.assertEqual(scans[1][1], (9, 9, 7, 7, 1, 1))
        self.assertEqual(scans[2][1], (9, 9, 7, 7, 2, 1))
        self.assertNotIn(ledger._NOW, scans[1][0])
        self.assertEqual(scans[3], scans[0])

    def test_invalid_cursor_cannot_start_query(self):
        cur = Mock()
        for cursor in [(1, 1), (2, 1, 1), (True, 1, 2), (1, 0, 1), (1, 1, 0), (1, 1, 2**64)]:
            with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                ledger.expired(cur, after=cursor)
        cur.execute.assert_not_called()


class PaidFixtures(TestCase):
    def setUp(self):
        self.owner = 'a' * 32
        self.user = 'real-material-' + self.owner[:12]
        self.cur = Mock()
        self.enterContext(patch.dict(os.environ, XIAOBAI_RUN_PAID_MATERIAL_SHOOT='1'))
        self.tx = self.enterContext(patch.object(grants.db, 'tx', side_effect=lambda: nullcontext(self.cur)))
        self.grant = self.enterContext(patch.object(ledger, 'grant'))

    def test_gate_ceiling_and_name_before_sql(self):
        for ceiling in (True, 0, -1, 1.1, 100001):
            with self.assertRaises(ValueError):
                grants.grant_for_case(self.owner, ceiling)
        with self.assertRaises(ValueError):
            grants.grant_for_case(self.owner, 1, username='real-material-' + 'b' * 12)
        with patch.dict(os.environ, XIAOBAI_RUN_PAID_MATERIAL_SHOOT='0'), self.assertRaises(RuntimeError):
            grants.grant_for_case(self.owner, 1)
        self.tx.assert_not_called()

    def test_fresh_owner_and_account_type(self):
        for row in (None, dict(username='another', synthetic=True), dict(username=self.user, synthetic=False)):
            self.cur.fetchone.return_value = row
            with self.assertRaises(RuntimeError):
                grants.grant_for_case(self.owner, 1)
        self.grant.assert_not_called()
        self.cur.fetchone.return_value = dict(username=self.user, synthetic=True)
        grants.grant_for_case(self.owner, 3)
        sql, params = self.cur.execute.call_args.args
        self.assertIn('is_deleted=0', sql)
        self.assertIn('INTERVAL 10 MINUTE', sql)
        self.assertIn('FOR UPDATE', sql)
        self.assertEqual(params, (self.owner,))
        self.grant.assert_called_once_with(self.cur, self.owner, 'direct-fixture-grant', units=30000,
                                           actor='direct-canary', evidence='fixture-' + self.owner)
