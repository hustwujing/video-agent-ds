"""Offline lock acquisition order. Actual row waits are checked by Checkout."""
from unittest import TestCase
from unittest.mock import Mock, patch

from shared import credit_ledger as ledger, db, media


class QueueClose(TestCase):
    def setUp(self):
        self.job = dict(id='job', kind='run_generation', owner_id='a' * 32,
                        payload=dict(approval_id='test', _direct_order='direct.test', quote_digest='b' * 64))
        self.cur = Mock(rowcount=1)
        self.cur.connection.get_autocommit.return_value = False
        self.calls = []
        self.manifest = self.enterContext(patch.object(ledger, '_queued_manifest',
                                                      side_effect=self.check_original))
        self.cur.execute.side_effect = self.transition
        self.enterContext(patch.object(media.media_queue, 'cancel_queued',
                                       side_effect=lambda *_: self.calls.append('scheduler')))
        self.enterContext(patch.object(ledger, '_account', side_effect=self.stop_at_account))

    def check_original(self, *_):
        self.calls.append('original')
        return self.job, {}

    def transition(self, sql, params):
        self.assertIn("UPDATE media_jobs", sql)
        self.assertIn("AND status='queued'", sql)
        self.assertEqual(params[-1], self.job['id'])
        self.calls.append('admission')

    def stop_at_account(self, *_args, lock):
        self.assertTrue(lock)
        self.calls.append('credit')
        raise InterruptedError

    def test_both_transitions_precede_scheduling_and_credit(self):
        for reason in ('cancelled_before_send', 'expired'):
            with self.subTest(reason=reason), self.assertRaises(InterruptedError):
                media._close_queue(self.cur, self.job, reason, result={'message':'timeout'})
            self.assertEqual(self.calls, ['original', 'admission', 'scheduler', 'credit'])
            self.calls.clear()

    def test_no_projection_change_on_conflict(self):
        self.cur.rowcount = 0
        with self.assertRaises(db.LeaseLost):
            media._close_queue(self.cur, self.job, 'cancelled_before_send')
        self.assertEqual(self.calls, ['original', 'admission'])
        self.calls.clear()
        self.manifest.side_effect = ledger.LedgerError()
        with self.assertRaises(ledger.LedgerError):
            media._close_queue(self.cur, self.job, 'cancelled_before_send')
        self.assertFalse(self.calls)

    def test_other_media_keeps_trigger_first(self):
        media._close_queue(self.cur, dict(self.job, kind='video_read'), 'cancelled_before_send')
        self.assertEqual(self.calls, ['admission', 'scheduler'])
