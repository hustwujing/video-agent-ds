"""Direct adapters, controlled provider HTTP responses and disposable SQL. No paid calls."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from statistics import median
from time import perf_counter
import unittest
from unittest.mock import patch

from provider_outcome_evidence import DirectOutcomes, provider_evidence, tx, validation_error
from check_direct_execution import takeover
from shared import db, direct_execution as host, generation_progress, generation_public, media, provider_capacity
from shared.direct_media import Result
from shared.errors import media_failure

INVALID = dict(error=dict(code='InvalidParameter', message='private upstream text'))
BUSY = dict(error=dict(code='RateLimitReached', message='controlled refusal'))


class ProviderOutcomes(DirectOutcomes):
    def counts(self, cur, e):
        return self.call('generation_progress.counts', e, lambda:generation_progress.counts(cur, e.job_id),
                         failure=validation_error)

    @provider_evidence(calls=4, submits=2, polls=1)
    def test_partial_rejection_visible_while_original_request_still_running(self):
        e = self.fixture(pair=True)
        job = dict(id=e.job_id, conversation_id=e.conversation_id, lease=e.lease)
        self.step(e, dict(id='original-owned'))
        self.step(e, dict(id='original-owned', status='running'))
        self.step(self.b, INVALID, 400)
        rejected = self.progress_rows(e)[-1]
        self.assertEqual(rejected['stage'], 'provider_rejected')
        self.assertEqual(rejected['generation_counts']['video'],
                         dict(completed=0, pending=1, failed=1, reasons=['生成参数不符合当前模型要求']))
        unsafe = {'generation_counts':{'video':{'reasons':['private upstream text']}}}
        filtered = generation_public.event('job.progress', unsafe)
        self.assertEqual(filtered['generation_counts']['video']['reasons'], ['上游生成任务执行失败'])
        self.assertEqual(self.step(self.b).receipt.reason, 'provider_failed')
        self.assertEqual([r['stage'] for r in self.progress_rows(e)],
                         ['provider_submitting','provider_accepted','provider_waiting',
                          'provider_submitting','provider_rejected'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda n:media.progress(job, 'provider_waiting', item_id=e.target,
                                                  percent=n, transaction=tx), (30,40)))
        rows = self.progress_rows(e)
        self.assertEqual(rows[-1]['generation_counts'], rejected['generation_counts'])
        self.assertNotIn('private upstream text', json.dumps(rows))
        with tx() as cur:
            cur.execute('SELECT status FROM media_jobs WHERE id=%s', (e.job_id,))
            self.assertEqual(cur.fetchone()['status'], 'running')
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (e.job_id,))
        media.progress(job, 'provider_rejected', item_id=self.b.target, transaction=tx)
        self.assertEqual(len(self.progress_rows(e)), len(rows))
        with tx() as cur:
            takeover(cur, e)
        with self.assertRaises(db.LeaseLost):
            media.progress(job, 'provider_rejected', item_id=self.b.target, transaction=tx)
        self.assertEqual(len(self.progress_rows(e)), len(rows))

    @provider_evidence(calls=4, operations=['generation_progress.counts'] * 4, rows=7)
    def test_generation_counts_follow_target_outcomes_and_rollback(self):
        e = self.fixture()
        rows=[('a','rejected','INSUFFICIENT_CREDIT'),('a','accepted',None),
              ('b','failed','TASK_FAILED'),('b','completed',None),
              ('c','unknown','SUBMISSION_UNKNOWN'),('d','rejected','CONTENT_POLICY'),
              ('e','rejected','INSUFFICIENT_CREDIT')]
        with tx() as cur:
            for index,(item,state,code) in enumerate(rows):
                cur.execute('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,error_code) '
                            'VALUES(%s,%s,%s,%s,%s,%s,%s)',(e.job_id,str(index),'image',item,e.conversation_id,state,code))
            summary=self.counts(cur, e)['image']
            self.assertEqual(summary,{'completed':1,'pending':2,'unconfirmed':1,'failed':2,'reasons':sorted(['生成积分不足','上游内容审核未通过'])})
        class Rollback(Exception):pass
        with self.assertRaises(Rollback),tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='completed' WHERE job_id=%s",(e.job_id,))
            self.assertEqual(self.counts(cur, e)['image']['failed'],0)
            raise Rollback()
        with tx() as cur:self.assertEqual(self.counts(cur, e)['image'],summary)

        # A refusal before dispatch and rejection of an accepted task can
        # carry the same upstream code. Keep the receipt attached to its item.
        for code in ('CONTENT_POLICY', 'FACE_AUDIT_REJECTED'):
            refused = dict(ok=False, error=dict(code=code))
            accepted = dict(ok=False, error=dict(code=code, data=dict(task_id='original-image-task')))
            failure = media_failure(refused, 'run_generation')
            self.assertEqual((failure.phase, failure.side_effect_state), ('validation', 'none'))
            for value in (accepted, {'ok':False, 'design_results':[
                    {'design_id':'card', 'status':'failed', 'attempts':[accepted]}]}):
                failure = media_failure(value, 'run_generation')
                self.assertEqual((failure.code, failure.phase, failure.side_effect_state, failure.retryable),
                                 ('provider_task_content_rejected','execution','accepted',False))
                self.assertNotIn('original-image-task', json.dumps(failure.public()))
            mixed = {'ok':False,'design_results':[{'status':'failed','attempts':[accepted,refused]}]}
            self.assertEqual(media_failure(mixed,'run_generation').side_effect_state,'none')
        with tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='failed',task_id=%s WHERE job_id=%s AND request_key=%s",
                        ('original-image-task',e.job_id,'5'))
            progress=self.counts(cur, e)['image']
            self.assertEqual(progress['failed'],2)
            message=media_failure(dict(ok=False, error=dict(code='CONTENT_POLICY', data=dict(task_id='original-image-task'))),'run_generation').message
            self.assertIn(message,progress['reasons'])
            self.assertNotIn('上游内容审核未通过',progress['reasons'])

    @provider_evidence(calls=22, operations=['generation_progress.counts'] * 22, rows=301)
    def test_progress_receipts_have_indexed_hard_bound(self):
        e = self.fixture()
        with tx() as cur:
            cur.executemany('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,error_code) '
                            "VALUES(%s,%s,'video',%s,%s,'rejected','INSUFFICIENT_CREDIT')",
                            [(e.job_id,f'{i:04}',str(i//3),e.conversation_id) for i in range(300)])
            self.assertEqual(self.counts(cur, e)['video']['failed'],100)
            old=[];new=[]
            for _ in range(20):
                start=perf_counter()
                cur.execute("SELECT media_kind,item_id,MAX(state='completed') AS done, "
                            "MAX(state IN ('accepted','submitting','unknown')) AS pending FROM provider_attempts "
                            'WHERE job_id=%s AND is_deleted=0 GROUP BY media_kind,item_id',(e.job_id,))
                cur.fetchall();old.append((perf_counter()-start)*1000)
                start=perf_counter();self.counts(cur, e);new.append((perf_counter()-start)*1000)
            cur.execute('EXPLAIN ANALYZE SELECT media_kind,item_id,state,error_code FROM provider_attempts '
                        'FORCE INDEX(uk_provider_request) WHERE job_id=%s AND is_deleted=0 ORDER BY request_key LIMIT 301',(e.job_id,))
            plan=str(cur.fetchone())
            self.assertIn('uk_provider_request',plan)
            self.assertIn('rows=300',plan)
            print(json.dumps({'event':'fixture.progress.query_budget','rows':300,
                'baseline_median_ms':median(old),'new_median_ms':median(new),'plan':plan}),flush=True)
            cur.execute('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state) '
                        "VALUES(%s,'overflow','video','overflow',%s,'unknown')",(e.job_id,e.conversation_id))
            with self.assertRaisesRegex(ValueError,'receipt bound'):self.counts(cur, e)

    @provider_evidence(calls=4, submits=2, jobs=2)
    def test_installed_cli_queue_refusal_releases_slot_and_keeps_original_receipt(self):
        # Historical case selector. The installed path now uses direct HTTP.
        with patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT='1'):
            for _ in range(2):
                e = self.fixture('openai-image')

                def inflight():
                    with tx() as cur:
                        self.assertEqual(provider_capacity.blocked(cur,'image'), ('inflight',1,1))

                response = self.step(e, BUSY, 429, during=inflight)
                failure = response.attempt.incident.failure()
                self.assertEqual((failure.code, failure.side_effect_state, failure.retryable),
                                 ('provider_rate_limited', 'none', False))
                row = self.read(e)
                self.assertEqual(row['state'], 'rejected')
                first = row['diagnostics']['first']
                self.assertEqual((first['http_status'], first['causes'][0]['code']), (429,'RateLimitReached'))
                self.assertFalse(first['allow_resubmit'])
                self.assertEqual(self.step(e).receipt.reason, 'provider_failed')
                self.assertEqual(self.read(e)['credit'], 'released')
                with tx() as cur:
                    self.assertIsNone(provider_capacity.blocked(cur,'image'))

    @provider_evidence(calls=4, submits=2, jobs=2)
    def test_known_rejections_apply_to_images_and_videos_without_message_matching(self):
        for route, message in [('ark-image','different locale'), ('ark-video','另一类参数')]:
            e = self.fixture(route)
            result = self.step(e, dict(error=dict(code='InvalidParameter', message=message)), 400)
            self.assertEqual(result.attempt.incident.failure().side_effect_state,'none')
            self.assertEqual(self.step(e).receipt.reason, 'provider_failed')
            self.assertEqual(self.read(e)['state'], 'rejected')
            self.assertNotIn(message, json.dumps(self.progress_rows(e), ensure_ascii=False))

    @provider_evidence(calls=10, submits=5, jobs=5)
    def test_new_codes_http_status_and_rejection_text_alone_remain_unknown(self):
        errors = [(400,dict(code='UNRECOGNIZED_NEW_CODE')),
                  (429,dict(code='UPSTREAM_ERROR',message='queue full')),
                  (400,dict(code='UPSTREAM_ERROR',message='视频任务排队已满，请等待已有任务完成后再试')),
                  (503,dict(code='UPSTREAM_ERROR',details=dict(backend_code='VIDEO_QUEUE_FULL'))),
                  (502,dict(code='InvalidParameter'))]
        for status, error in errors:
            e = self.fixture()
            self.assertEqual(self.step(e,dict(error=error),status).attempt.state, 'unknown')
            self.assertIsNone(self.step(e).receipt)
            row = self.read(e)
            self.assertEqual((row['state'],row['credit']), ('unknown','frozen'))
            self.assertEqual(row['diagnostics']['first']['causes'][0]['code'], error['code'])
            self.assertEqual([r['stage'] for r in self.progress_rows(e)],
                             ['provider_submitting','provider_unconfirmed'])

    @provider_evidence(calls=6, submits=3, jobs=3)
    def test_untrusted_conflicting_acceptance_never_polls_or_replays(self):
        for conflict in (dict(task_id='different'), dict(task_id=[]), dict(video_id=False)):
            e = self.fixture()
            response = dict(id='original', credits_charged=70, **INVALID, **conflict)
            self.assertEqual(self.step(e,response,400).attempt.state, 'unknown')
            self.assertIsNone(self.step(e).receipt)
            row = self.read(e)
            self.assertIsNone(row['task_id'])
            self.assertEqual(row['state'],'unknown')
            self.assertNotIn('credits_charged',json.dumps(row))

    @provider_evidence(calls=3, submits=1, polls=2)
    def test_original_task_receipt_wins_over_rejection_metadata(self):
        e = self.fixture()
        self.step(e, dict(id='original-owned'))
        pending = self.step(e, dict(id='original-owned', **BUSY), 429, phase='status')
        self.assertEqual(pending.attempt.incident.failure().side_effect_state,'accepted')
        self.step(e, dict(id='original-owned',status='running'))
        row = self.read(e)
        self.assertEqual((row['state'],row['task_id'],row['credit']), ('accepted','original-owned','frozen'))

    @provider_evidence(calls=1, submits=1)
    def test_late_rejection_settles_only_original_request_after_parent_lease_loss(self):
        e = self.fixture()
        replacements = []

        def change():
            with tx() as cur:
                replacements.append(takeover(cur,e))

        self.step(e, INVALID, 400, during=change)
        self.assertEqual(self.read(e)['state'],'rejected')
        self.assertEqual([r['stage'] for r in self.progress_rows(e)], ['provider_submitting'])
        with tx() as cur:
            cur.execute('SELECT status,lease FROM media_jobs WHERE id=%s',(e.job_id,))
            self.assertEqual(cur.fetchone(),dict(status='running',lease=replacements[0].lease))
            self.assertTrue(host.settle(cur,replacements[0],evidence='after-takeover').posted)
        self.assertEqual(self.read(e)['credit'],'released')

    @provider_evidence(calls=2, submits=1, operations=['direct_generation.advance','direct_execution.observe'])
    def test_late_reconciliation_cannot_reopen_definitively_rejected_request(self):
        e = self.fixture()
        self.step(e, INVALID, 400)
        before = self.read(e)
        with tx() as cur:
            stale = self.call('direct_execution.observe', e, lambda:host.observe(cur,e,Result('unknown')))
        self.assertEqual(stale.state,'rejected')
        self.assertEqual(self.read(e),before)

    @provider_evidence(calls=1, submits=1)
    def test_refusal_after_forced_release_keeps_release_state_and_adds_original_evidence(self):
        e = self.fixture('openai-image')

        def release():
            with tx() as cur:
                cur.execute('UPDATE provider_attempts SET unconfirmed_until=NOW(6) WHERE job_id=%s',(e.job_id,))
                _, rows = host.expire_occupancy(cur)
                self.assertEqual([r['request_key'] for r in rows], [e.request])

        self.step(e, BUSY, 429, during=release)
        row = self.read(e)
        self.assertEqual(row['state'], 'expired_unknown')
        self.assertEqual(row['receipt']['late_reconciliation']['status'], 'rejected')
        self.assertEqual(row['diagnostics']['first']['causes'][0]['code'], 'RateLimitReached')


if __name__ == '__main__':
    unittest.main(verbosity=2)
