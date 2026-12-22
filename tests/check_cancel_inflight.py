"""C07/C08. Real SQL and dispatch, synthetic provider transport only."""
import os
import unittest
from unittest.mock import patch

from direct_batch_evidence import DirectBatchCase, batch_case, db
from provider_outcome_evidence import DirectOutcomes, provider_evidence, tx
from check_direct_execution import expire, takeover
from shared import generation_progress, generation_public, media
from shared.direct_local import run_sql


class InFlight(DirectBatchCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_MEDIA_RECOVERY_ONLY=''))
        super().setUp()

    async def send(self, route, request):
        result = await super().send(route, request)
        if request.method == 'GET' and self.mode == 'unrecognized_status':
            from shared.direct_media_http import Response
            return Response(200, b'{"ErrCode":0,"Resp":{"id":1000,"status":1024}}')
        if request.method == 'GET' and self.mode == 'cancel_during_query':
            # The original task and GET path have been validated. Do not
            # return the provider response until cancellation commits.
            await run_sql(self.cancel)
        return result

    def evidence(self, *, notice=False):
        self.assertFalse(self.sale.batch.route.reconciliation.supports_cancel)
        with db.tx() as cur:
            cur.execute("""SELECT kind,payload FROM conversation_events
                           WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND is_deleted=0
                           AND kind IN ('job.cancel_requested','job.progress') ORDER BY seq LIMIT 20""",
                        (self.cid, self.jid))
            rows = cur.fetchall()
            self.assertEqual(generation_progress.latest(cur, self.cid, self.jid).get('cancel_notice', False), notice)
        self.assertLess(len(rows), 20)
        self.assertEqual(sum(r['kind'] == 'job.cancel_requested' for r in rows), 1)
        progress = [db.decode(r['payload']) for r in rows if r['kind'] == 'job.progress']
        notices = [r for r in progress if r.get('cancel_notice') is True]
        self.assertEqual(len(notices), int(notice))
        if notice:
            self.assertEqual(progress[-1], notices[0])
            self.assertEqual((notices[0]['stage'], notices[0]['item_id']), ('provider_waiting', self.targets[0]))
            self.assertIn('无法取消', notices[0]['message'])

    @batch_case('video', 2, steps=3, submits=1, polls=1)
    def test_cancel_during_post_stops_unsent_sibling(self):
        self.mode = 'cancel_during_submit'
        self.dispatch()
        self.assertEqual(self.rows()[self.targets[0]]['state'], 'accepted')
        self.assertEqual(self.inspect(), ('running', 0, 940_000, 60_000))
        self.evidence()
        self.cancel()
        self.dispatch()
        self.assertEqual(self.inspect(), ('running', 0, 970_000, 30_000))
        with db.tx() as cur:
            cur.execute("""SELECT target,reason FROM credit_transactions
                           WHERE owner_id=%s AND kind='release' LIMIT 2""", (self.uid,))
            self.assertEqual(list(cur.fetchall()), [dict(target=self.targets[1], reason='cancelled_before_send')])
        self.dispatch()
        self.assertEqual(self.polls, [self.targets[0]])
        self.evidence(notice=True)
        self.assertEqual(self.inspect(), ('running', 0, 970_000, 30_000))

    @batch_case('video', 1, steps=4, polls=3)
    def test_cancel_during_original_query_never_resubmits(self):
        self.dispatch()
        self.mode = 'cancel_during_query'
        self.dispatch()
        self.evidence()
        self.mode = 'accept'
        self.dispatch()
        self.cancel()
        self.dispatch()
        self.evidence(notice=True)
        self.assertEqual(self.polls, [self.targets[0]] * 3)
        self.assertEqual(self.inspect(), ('running', 0, 970_000, 30_000))

    @batch_case('image', 2, steps=5, downloads=3)
    def test_download_failure_yields_to_ready_sibling(self):
        first, second = self.targets
        self.round()
        originals = self.rows()
        self.assertEqual(self.posts, [first, second])
        self.assertTrue(all(row['result_ref'] and row['state']=='completed' for row in originals.values()))
        # AsyncMock.side_effect is a descriptor. Restore the actual response
        # explicitly so the one-shot timeout cannot bleed into the sibling.
        serve = self.download.side_effect
        try:
            self.download.side_effect = TimeoutError
            self.dispatch()
        finally:
            self.download.side_effect = serve
        self.download.assert_awaited_once()
        self.assertTrue(self.download.await_args.args[0].endswith('&target=' + first))
        self.assertEqual(self.inspect(), ('running', 0, 980_000, 20_000))
        saved = db.decode(self.rows()[first]['diagnostics'])['collection']
        self.assertEqual(saved['count'], 1)
        self.assertEqual(saved['first']['collection_issue'], 'timeout')
        self.assertEqual(saved['first']['collection_operation'], 'download')
        self.dispatch()
        self.assertEqual(self.inspect(), ('running', 1, 980_000, 10_000))
        with db.tx() as cur:
            cur.execute("SELECT target,state FROM credit_order_items WHERE owner_id=%s ORDER BY target LIMIT 2",
                        (self.uid,))
            self.assertEqual(list(cur.fetchall()), [dict(target=first, state='frozen'), dict(target=second, state='settled')])
        self.dispatch()
        self.assertEqual(self.inspect(), ('completed', 2, 980_000, 0))
        self.assertEqual(self.result()['delivered'], [first, second])
        self.assertEqual(self.result()['plan_update'], 'unavailable')
        self.assertEqual([call.args[0].split('&target=')[-1] for call in self.download.await_args_list],
                         [first, second, first])
        recovered = self.rows()
        self.assertEqual(db.decode(recovered[first]['diagnostics'])['collection'], saved)
        for key in self.targets:
            self.assertEqual(recovered[key]['result_ref'], originals[key]['result_ref'])

    def expire_failure(self, code, phase, effect):
        from shared import credit_expiry
        row, = self.rows().values()
        incident = db.decode(row['diagnostics'])['latest']
        with db.tx() as cur:
            cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND state='frozen'",
                        (self.uid,))
            self.assertEqual(cur.rowcount, 1)
        self.assertEqual(credit_expiry.run_once()['released'], 1)
        self.dispatch()
        self.assertEqual(self.inspect(), ('failed', 0, 1_000_000, 0))
        error = self.result()['error']
        self.assertEqual((error['code'], error['phase'], error['side_effect_state'], error['reference']),
                         (code, phase, effect, incident['reference']))
        self.assertIn('已解冻', error['message'])
        self.assertIn('到期', error['message'])
        self.assertFalse(error['retryable'])
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_id=%s "
                        "AND ref_type='job' AND kind='job.failed' LIMIT 2", (self.cid, self.jid))
            event, = cur.fetchall()
            public = db.decode(event['payload'])
            self.assertEqual(public['result']['error'], error)
            self.assertNotIn('untrusted_diagnostic', public)
            self.assertNotIn('UPSTREAM_ERROR', str(public))
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND dedupe_key=%s LIMIT 1",
                        (self.cid, 'media:' + self.jid))
            private = db.decode(cur.fetchone()['payload'])['untrusted_diagnostic']
            self.assertEqual(private['reference'], error['reference'])
            self.assertEqual(private['scope']['item'], self.targets[0])

    @batch_case('video', 1, steps=3, polls=1)
    def test_expiry_preserves_pending_query_reference(self):
        self.dispatch()
        self.mode = 'unrecognized_status'
        self.dispatch()
        self.assertEqual(self.rows()[self.targets[0]]['state'], 'accepted')
        self.expire_failure('provider_task_pending', 'status', 'accepted')

    @batch_case('image', 1, steps=2)
    def test_expiry_preserves_uncertain_submission_reference(self):
        self.mode = 'unknown'
        self.dispatch()
        self.assertEqual(self.rows()[self.targets[0]]['state'], 'unknown')
        self.expire_failure('provider_submission_unknown', 'submission', 'unknown')

    @batch_case('video', 1, steps=3, polls=1, downloads=1)
    def test_cancel_first_query_already_succeeded(self):
        self.dispatch()
        self.cancel()
        self.mode = 'success'
        self.dispatch()
        self.assertEqual(self.rows()[self.targets[0]]['state'], 'completed')
        self.evidence()
        self.assertEqual(self.inspect(), ('running', 0, 970_000, 30_000))
        self.dispatch()
        self.delivered()

    @batch_case('video', 2, steps=4, submits=1, polls=1)
    def test_cancel_first_query_failed_unsent_sibling_cancelled(self):
        first, second = self.targets
        self.dispatch()
        self.cancel()
        self.dispatch()
        self.mode = 'fatal'
        self.dispatch()
        self.assertEqual(self.rows()[first]['state'], 'failed')
        self.evidence()
        self.dispatch()
        self.assertEqual(self.inspect(), ('failed', 0, 1_000_000, 0))
        expected = [dict(shot_id=first, status='failed'), dict(shot_id=second, status='cancelled')]
        result = self.result()
        self.assertEqual(result['video_results'], expected)
        self.assertEqual(result['error']['code'], 'provider_unclassified_error')
        self.assertEqual(generation_public.result('run_generation', result)['video_results'], expected)
        with db.tx() as cur:
            cur.execute("""SELECT target,reason FROM credit_transactions WHERE owner_id=%s
                           AND kind='release' ORDER BY target LIMIT 3""", (self.uid,))
            self.assertEqual(list(cur.fetchall()), [dict(target=first, reason='provider_failed'),
                                                    dict(target=second, reason='cancelled_before_send')])
            cur.execute("""SELECT payload FROM conversation_events WHERE conversation_id=%s
                           AND ref_type='job' AND ref_id=%s AND kind='job.failed' LIMIT 2""", (self.cid, self.jid))
            event, = cur.fetchall()
            public = generation_public.event('job.failed', db.decode(event['payload']))
            self.assertEqual(public['result']['video_results'], expected)
            self.assertEqual(public['result']['error'], result['error'])

    def delivered(self):
        self.assertEqual(self.inspect(), ('completed', 1, 1_000_000-self.sale.batch.units, 0))
        result = self.result()
        self.assertEqual((result['delivered'], result['released']), (list(self.targets), []))
        self.assertIn('无法取消', result['message'])
        self.assertEqual(result['plan_update'], 'unavailable')
        with db.tx() as cur:
            self.assertEqual(media.cancel(cur, self.cid, self.jid), 'completed')
            cur.execute("""SELECT seq,kind,payload FROM conversation_events WHERE conversation_id=%s
                           AND ref_type='job' AND ref_id=%s AND is_deleted=0
                           AND kind IN ('job.cancel_requested','job.progress','job.completed')
                           ORDER BY seq LIMIT 20""", (self.cid, self.jid))
            events = cur.fetchall()
            self.assertLess(len(events), 20)
            cancelled, = [r for r in events if r['kind']=='job.cancel_requested']
            terminal, = [r for r in events if r['kind']=='job.completed']
            published, = [r for r in events if r['kind']=='job.progress'
                          and db.decode(r['payload'])['stage']=='publishing']
            self.assertLess(cancelled['seq'], published['seq'])
            self.assertLess(published['seq'], terminal['seq'])
            progress = generation_public.event('job.progress', db.decode(published['payload']))
            self.assertEqual((progress['item_id'], progress['message']), (self.targets[0], '已交付并完成结算'))
            self.assertNotIn('cancel_notice', progress)
            public = generation_public.event('job.completed', db.decode(terminal['payload']))
            self.assertIn('无法取消', public['result']['message'])
            cur.execute("""SELECT kind,units FROM credit_transactions WHERE owner_id=%s
                           AND kind IN ('settle','release') LIMIT 2""", (self.uid,))
            self.assertEqual(list(cur.fetchall()), [dict(kind='settle', units=self.sale.batch.units)])

    @batch_case('video', 1, steps=4, polls=2, downloads=1)
    def test_cancel_after_acceptance_notice_then_delivery(self):
        self.dispatch()
        self.cancel()
        self.dispatch()
        self.evidence(notice=True)
        self.assertEqual(self.inspect(), ('running', 0, 970_000, 30_000))
        self.mode = 'success'
        self.dispatch()
        self.assertEqual(self.inspect(), ('running', 0, 970_000, 30_000))
        self.dispatch()
        self.delivered()

    @batch_case('image', 1, steps=2, downloads=1)
    def test_cancel_during_sync_post_late_delivery(self):
        self.mode = 'cancel_during_submit'
        self.dispatch()
        self.evidence()
        self.assertEqual(self.inspect(), ('running', 0, 990_000, 10_000))
        self.assertEqual(self.rows()[self.targets[0]]['state'], 'completed')
        self.dispatch()
        self.delivered()


class Expiry(DirectOutcomes):
    @provider_evidence(calls=4, submits=1, polls=1)
    def test_cancel_accepted_takeover_expires_undelivered(self):
        e = self.fixture()
        self.step(e, dict(id='original-owned'))
        with tx() as cur:
            # The credit-only transaction fixture never publishes Redis hints.
            cur.ready_media = set()
            for _ in range(2):
                self.assertEqual(media.cancel(cur, e.conversation_id, e.job_id), 'cancelling')
            self.assertEqual(cur.ready_media, {e.job_id})
            e = takeover(cur, e)
        pending = self.step(e, dict(id='original-owned', status='running'))
        self.assertEqual(pending.receipt.reason, 'cannot_cancel')
        self.assertFalse(pending.receipt.posted)
        self.assertEqual(self.read(e)['credit'], 'frozen')
        with tx() as cur:
            expire(cur, e)
        expired = self.step(e).receipt
        self.assertTrue(expired.posted)
        self.assertEqual(expired.reason, 'expired')
        self.assertFalse(self.step(e).receipt.posted)
        self.assertEqual(self.read(e)['credit'], 'released')
        with tx() as cur:
            cur.execute("""SELECT kind,reason FROM credit_transactions WHERE owner_id=%s
                           AND kind IN ('settle','release') LIMIT 2""", (e.owner_id,))
            self.assertEqual(list(cur.fetchall()), [dict(kind='release', reason='expired')])


if __name__ == '__main__':
    unittest.main(verbosity=2)
