"""Direct batch acceptance. Real queue/SQL leases and archives, controlled HTTP.

Each nonterminal lease advances one target. Synchronous images retain their
result envelope instead of polling a task. The host admits independent targets
only, with no new dependency discovery or model fallback during recovery.
"""
import os
import unittest
from unittest.mock import patch

from direct_batch_evidence import DirectBatchCase, batch_case, db
from shared import direct_inputs


class GenerationBatch(DirectBatchCase):
    def unknown(self):
        self.mode = 'unknown'
        self.dispatch()
        self.dispatch()
        row, = self.rows().values()
        self.assertEqual((row['state'],row['task_id']),('unknown',None))
        meta = db.decode(row['diagnostics'])
        first = meta['first']
        self.assertFalse(first['allow_resubmit'])
        self.assertEqual(first['causes'][0]['code'],'UPSTREAM_ERROR')
        self.assertIn('nested cause',first['causes'][0]['reason'])
        self.assertNotIn('private input',str(meta))
        self.assertNotIn('credits_charged',str(meta))
        self.assertEqual(self.inspect()[3],self.sale.batch.units)

    @batch_case('video',1,steps=2)
    def test_unknown_video_submission_never_switches_route_or_resubmits(self):
        self.unknown()

    @batch_case('image',1,steps=2)
    def test_unknown_image_submission_never_switches_route_or_resubmits(self):
        self.unknown()

    @batch_case('image',1,steps=2,submits=0,extra=('direct_dispatch.video_capacity',))
    def test_full_provider_budget_never_switches_video_or_image_route(self):
        from shared import provider_capacity
        from check_direct_dispatch import Dispatch
        with patch.dict(os.environ,XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='0',
                       XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='0'):
            self.dispatch()
            self.dispatch()
            self.assertEqual(self.rows(),{})
            # A second isolated schema prevents the still-ready image job
            # from influencing which video request is claimed.
            def video():
                secondary = Dispatch()
                secondary.redis_url = self.redis_url
                try:
                    secondary.setUp()
                    secondary.setup_job(role='video')
                    secondary.step()
                    secondary.step()
                    secondary.transport.send.assert_not_awaited()
                    with db.tx() as cur:
                        self.assertEqual(provider_capacity.blocked(cur,'video'),('domain_inflight',0,0))
                        cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 1',
                                    (secondary.jid,))
                        self.assertIsNone(cur.fetchone())
                    self.assertEqual(secondary.inspect()[3],secondary.sale.batch.units)
                    return True
                finally:
                    secondary.doCleanups()
            self.call('direct_dispatch.video_capacity',video)

    def ordered(self):
        first = self.dispatch()
        for _ in self.targets[1:]:
            self.dispatch()
        self.assertEqual(self.posts,list(self.targets))
        self.dispatch(stale=first)

    @batch_case('video',7,steps=22,polls=14)
    def test_pending_receipts_do_not_starve_later_shots_after_takeover(self):
        self.ordered()
        self.round()
        self.round()
        self.assertEqual(self.polls,list(self.targets)*2)
        self.assertEqual({r['state'] for r in self.rows().values()},{'accepted'})

    def retry_collection(self):
        self.round()
        if self.role=='video':
            self.mode='success'
            self.round()
        refs = {t:r['result_ref'] for t,r in self.rows().items()}
        self.assertTrue(all(refs.values()))
        prior = self.dispatch(interrupt=True)
        self.dispatch(stale=prior)
        self.assertEqual(self.inspect()[3],self.sale.batch.units)
        self.round()
        self.assertEqual(self.inspect()[0:2],('completed',len(self.targets)))
        self.assertEqual(self.result()['plan_update'],'unavailable')
        self.assertEqual(self.inspect()[3],0)
        self.assertEqual({t:r['result_ref'] for t,r in self.rows().items()},refs)
        urls = [c.args[0] for c in self.download.await_args_list]
        self.assertEqual(urls[0],urls[1])
        self.assertEqual(len(set(urls)),len(self.targets))

    @batch_case('video',7,steps=23,polls=7,downloads=8)
    def test_collection_retry_keeps_all_original_receipts_without_new_submissions(self):
        self.retry_collection()

    @batch_case('video',7,steps=14,polls=7)
    def test_cancelled_job_still_reconciles_every_accepted_shot(self):
        self.round()
        self.cancel()
        self.round()
        self.assertEqual(self.polls,list(self.targets))
        self.assertEqual(self.inspect()[3],self.sale.batch.units)
        with db.tx() as cur:
            cur.execute("""SELECT payload FROM conversation_events WHERE conversation_id=%s
                           AND kind='job.progress' ORDER BY seq DESC LIMIT 7""",(self.cid,))
            notices = [db.decode(row['payload']) for row in cur.fetchall()]
        self.assertEqual({n['item_id'] for n in notices if '无法取消' in str(n)},set(self.targets))

    @batch_case('video',7,steps=8)
    def test_approved_batch_starts_all_items_once_with_bounded_concurrency(self):
        self.ordered()

    @batch_case('image',7,steps=9,downloads=1)
    def test_pending_images_do_not_starve_siblings_after_takeover(self):
        self.ordered()
        self.assertEqual({r['state'] for r in self.rows().values()},{'completed'})
        self.dispatch()
        self.assertEqual(self.inspect()[1],1)

    @batch_case('image',7,steps=16,downloads=8)
    def test_image_collection_retries_original_receipts_without_resubmission(self):
        self.retry_collection()

    def cancelled_images(self, *, missing=False):
        self.round()
        if missing:
            self.delete_input()
        self.cancel()
        self.plans.clear()
        with patch.object(direct_inputs.InputScope,'async_load',side_effect=AssertionError) as load:
            self.round()
            load.assert_not_awaited()
        self.assertEqual(self.inspect()[0:2],('completed',len(self.targets)+int(hasattr(self,'input_id') and not missing)))
        self.assertEqual(self.result()['plan_update'],'unavailable')
        self.assertIn('无法取消',self.result()['message'])
        self.assertEqual(self.result()['delivered'],list(self.targets))
        self.assertEqual(self.inspect()[3],0)

    @batch_case('image',7,steps=14,downloads=7)
    def test_cancelled_image_job_reconciles_all_accepted_siblings(self):
        self.cancelled_images()

    @batch_case('image',2,steps=4,downloads=2,edit=True)
    def test_cancelled_image_dag_still_reconciles_previously_accepted_children(self):
        # Previously generated references must now resolve to a frozen asset.
        self.cancelled_images()

    @batch_case('image',2,steps=4,downloads=2,edit=True)
    def test_cancelled_image_takeover_recovers_originals_without_local_references(self):
        self.cancelled_images(missing=True)

    @batch_case('video',7,steps=15,polls=7)
    def test_cancelled_video_takeover_recovers_originals_without_local_references(self):
        self.ordered()
        self.cancel()
        self.plans.clear()
        with patch.object(direct_inputs.InputScope,'async_load',side_effect=AssertionError) as load:
            self.round()
            load.assert_not_awaited()
        self.assertEqual(self.polls,list(self.targets))

    @batch_case('image',7,steps=8)
    def test_independent_images_submit_once_with_bounded_parallelism(self):
        self.ordered()

    @batch_case('image',7,steps=9,downloads=1)
    def test_fatal_original_image_still_drains_accepted_siblings_outside_current_wave(self):
        self.mode='fatal'
        self.round()
        self.dispatch()
        self.dispatch()
        self.assertEqual(self.rows()[self.targets[0]]['state'],'rejected')
        self.assertEqual(self.inspect()[1],1)
        self.assertEqual(self.inspect()[3],5*10_000)

    @batch_case('video',7,steps=15,polls=7)
    def test_fatal_original_video_still_drains_accepted_siblings_outside_current_wave(self):
        self.round()
        self.mode='fatal'
        self.round()
        self.dispatch()
        self.assertEqual(self.polls,list(self.targets))
        self.assertEqual(self.rows()[self.targets[0]]['state'],'failed')
        self.assertEqual(self.inspect()[3],6*30_000)


if __name__ == '__main__':
    unittest.main(verbosity=2)
