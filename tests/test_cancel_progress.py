"""Offline cancellation projections. Real ledger and event checks live in check_cancel_inflight."""
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'edit-worker')]
import direct_dispatch as dispatch
from shared import db, generation_public, media


class Cancellation(unittest.IsolatedAsyncioTestCase):
    async def test_continue_notice_only_if_original_still_pending(self):
        route = SimpleNamespace(ref='route')
        runtime = SimpleNamespace(routes={'route': route}, resources=lambda *_a, **_kw: {})
        original = SimpleNamespace(route=route)
        observe = self.enterContext(patch.object(dispatch, 'advance_original', new_callable=AsyncMock))
        self.enterContext(patch.object(dispatch, '_execution', return_value=original))
        notice = self.enterContext(patch.object(dispatch, 'run_sql', new_callable=AsyncMock))
        for state, accepted, calls in [('accepted', True, 1), ('accepted', False, 0),
                                      ('completed', True, 0), ('failed', True, 0), ('cancelled', True, 0)]:
            with self.subTest(state=state, accepted=accepted):
                notice.reset_mock()
                attempt = SimpleNamespace(state=state, accepted=accepted, result_ref='archived')
                receipt = SimpleNamespace(reason='cannot_cancel', posted=False)
                observe.return_value = SimpleNamespace(attempt=attempt, receipt=receipt)
                await dispatch._one({}, runtime, {'_direct_snapshot': {}}, None, 'A')
                self.assertEqual(notice.await_count, calls)
                self.assertEqual(receipt.reason, 'cannot_cancel')
                if calls:
                    self.assertEqual(notice.await_args.args[2], 'provider_waiting')
                    self.assertTrue(notice.await_args.kwargs['cancel_notice'])

    def test_only_publishable_delivery_crosses_cancellation_fence(self):
        cur = Mock()
        cur.fetchone.return_value = None
        row = dict(kind='run_generation', status='running', cancel_requested=True, turn_id='T',
                   payload={'_direct_order': 'order'})
        job = dict(id='J', lease='L', conversation_id='C')
        execution = SimpleNamespace(job_id='J', lease='L', conversation_id='C', target='A')
        self.enterContext(patch.object(media, 'owned', return_value=row))
        self.enterContext(patch.object(media.workflow, 'timing', return_value={'observed_at': 5}))
        self.enterContext(patch.object(media.workflow, 'stored', return_value={}))
        self.enterContext(patch.object(media.obs, 'event'))
        self.enterContext(patch.object(db, 'tx', side_effect=AssertionError('nested transaction')))
        event = self.enterContext(patch.object(db, 'event'))
        media.progress(job, 'publishing', item_id='A', transaction=lambda: nullcontext(cur))
        media.progress(job, 'artifact_verifying', item_id='A', transaction=lambda: nullcontext(cur),
                       delivery_receipt=True)
        dispatch._finalize(cur, execution, SimpleNamespace(can_publish=False), None)
        event.assert_not_called()
        receipt = SimpleNamespace(can_publish=True)
        dispatch._finalize(cur, execution, receipt, {'size': 1}, 'image/png')
        event.assert_called_once()
        self.assertEqual(event.call_args.args[:3], (cur, 'C', 'job.progress'))
        payload = event.call_args.args[3]
        self.assertEqual((payload['stage'], payload['item_id']), ('publishing', 'A'))
        self.assertNotIn('cancel_notice', payload)
        event.side_effect = db.LeaseLost()
        with self.assertRaises(db.LeaseLost):
            dispatch._finalize(cur, execution, receipt, {'size': 1}, 'image/png')

    def test_mixed_release_and_delivery(self):
        cur = Mock(rowcount=1)
        job = dict(id='J', lease='L', owner_id='O', conversation_id='C', cancel_requested=True)
        args = dict(phase='design', _direct_order='order')
        items = [dict(target=t, state='settled' if t=='A' else 'released', decision_key=t) for t in 'ABC']
        assets = dict(A=dict(id='a'*32, name='a.jpg', media_type='image/jpeg'))
        self.enterContext(patch.object(dispatch.media_queue, 'finish'))
        self.enterContext(patch.object(dispatch.materials, 'release'))
        self.enterContext(patch.object(dispatch, '_failure', return_value=(
            dict(code='provider_failed', message='本项失败', phase='execution', side_effect_state='accepted',
                 retryable=False), None)))
        publish = self.enterContext(patch.object(media, 'publish'))
        for reason, status, failures in [('provider_failed', 'failed', 1), ('provider_cancelled', 'cancelled', 0)]:
            with self.subTest(reason=reason):
                cur.fetchall.return_value = [dict(target='C', reason='cancelled_before_send'),
                                             dict(target='B', reason=reason)]
                outcome = dispatch._finish(cur, job, args, SimpleNamespace(domain='image'), items, assets, 'attached')
                self.assertEqual(outcome, (status, failures))
                public = generation_public.result('run_generation', publish.call_args.args[3])
                self.assertIn('无法取消', public['message'])
                self.assertEqual([r['status'] for r in public['design_results']], ['completed', status, 'cancelled'])
                self.assertEqual(public['design_results'][0]['asset_id'], assets['A']['id'])
