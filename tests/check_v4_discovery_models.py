"""Actual MySQL fencing; remote calls are controlled substitutes, not live models."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
import unittest

import check_v4_discovery_queue as queue_cases
from shared import db, discovery_models as models, media, conversation_deletion, telemetry
from shared.errors import Cancelled, Failure, OperationError
from v6_generation_process_evidence import evidence_for, call
from discovery_process_checks import tracked_sql


from v6_research_hooks import OwnedRedis


class DiscoveryModels(OwnedRedis, unittest.TestCase):
    setUp = queue_cases.DiscoveryQueue.setUp
    cleanup = queue_cases.DiscoveryQueue.cleanup
    job = queue_cases.DiscoveryQueue.job

    def reserve(self, job, kind, payload):
        key, response = self.observe('discovery.reserve', lambda:models.reserve(job, kind, payload),
            lambda pair:{'result_category':'new' if pair[0] else 'reused', 'submit_count':int(bool(pair[0]))})
        if key:
            self.assertNotIn(key, self.requests_seen)
            self.requests_seen[key] = job['id']
        return key, response

    def receipt(self, job_id, token, **values):
        self.assertEqual(self.requests_seen[token], job_id)
        return self.observe('discovery.receipt', lambda:models.receipt(job_id, token, **values))

    def invoke(self, payload, send):
        return self.observe('discovery.invoke', lambda:models.invoke('responses', payload, send))

    def running(self):
        self.job('image_search')
        return media.claim('discovery', admission=True)

    @tracked_sql(2, ['expired_unknown', 'started'], 'discovery.expire')
    def test_expiry_releases_model_slot_without_replay_or_late_parent_mutation(self):
        from shared.external_reconciliation import expire_discovery
        os.environ['XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT']='1'
        original=self.running();payload={'max_output_tokens':200}
        token,_=self.reserve(original,'responses',payload)
        with db.tx() as cur:
            cur.execute('UPDATE discovery_model_attempts SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_key=%s',(token,))
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(original['id'],));parent=cur.fetchone()
        self.assertTrue(self.observe('discovery.expire', expire_discovery))
        self.assertFalse(self.observe('discovery.expire', expire_discovery))
        self.receipt(original['id'],token,result={'late':'evidence'})
        with db.tx() as cur:
            cur.execute('SELECT state,response,error FROM discovery_model_attempts WHERE request_key=%s',(token,));row=cur.fetchone()
            self.assertEqual(row['state'],'expired_unknown');self.assertEqual(db.decode(row['response']),{'late':'evidence'})
            self.assertTrue(db.decode(row['error'])['occupancy_expiry']['local_occupancy_released'])
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(original['id'],));self.assertEqual(cur.fetchone(),parent)
        with self.assertRaises(OperationError):self.reserve(original,'responses',payload)
        with self.assertRaises(OperationError):self.reserve(original,'responses',{**payload,'input':'changed'})
        next_job=self.running();self.assertIsNotNone(self.reserve(next_job,'responses',payload)[0])

    def test_expired_original_execution_cannot_start_another_model_request(self):
        job = self.running()
        with evidence_for(self, job) as evidence:
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET started_at=NOW(6)-INTERVAL 10 MINUTE WHERE id=%s', (job['id'],))
                cur.execute('SELECT lease,status,started_at FROM media_jobs WHERE id=%s', (job['id'],))
                before = cur.fetchone()
            with self.assertRaises(OperationError) as raised:
                call(evidence, 'discovery.reserve',
                     lambda: models.reserve(job, 'responses', {'max_output_tokens':200}),
                     lambda value: {'result_category':'unexpected_reserved','submit_count':1})
            self.assertEqual(raised.exception.failure.code, 'discovery_timeout')
            self.assertEqual(raised.exception.failure.side_effect_state, 'none')
            self.assertFalse(raised.exception.failure.retryable)
            def route():
                self.assertEqual([row['name'] for row in evidence.calls], ['discovery.reserve'])
                self.assertEqual(evidence.calls[0]['outcome'], 'failed')
                return {'matched_count':len(evidence.calls),'expected_count':1}
            def no_duplicates():
                with db.tx() as cur:
                    cur.execute('SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 1', (job['id'],))
                    rows = cur.fetchall()
                self.assertEqual(len(rows), 0)
                return {'submit_count':len(rows),'expected_count':0}
            def identity():
                with db.tx() as cur:
                    cur.execute('SELECT lease,status,started_at FROM media_jobs WHERE id=%s', (job['id'],))
                    after = cur.fetchone()
                self.assertEqual(after, before)
                self.assertEqual(after['lease'], job['lease'])
                return {'matched_count':1,'expected_count':1}
            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('no_duplicate_side_effects', no_duplicates)
            evidence.assertion('original_identity_preserved', identity)

    def test_cancelled_task_keeps_original_request_until_late_receipt(self):
        job = self.running()
        payload = {'max_output_tokens':200}
        with evidence_for(self, job) as evidence:
            token, reused = call(evidence, 'discovery.reserve', lambda: models.reserve(job, 'responses', payload),
                lambda value: {'result_category':'reserved','resource_count':int(value[0] is not None)})
            self.assertIsNone(reused)
            telemetry.event('fixture.discovery.reserved', request_key=token, resource_count=1)
            def cancel():
                with db.tx() as cur:
                    media.cancel(cur, job['conversation_id'], job['id'])
            call(evidence, 'media.cancel', cancel,
                 lambda value: {'result_category':'cancellation_recorded','result_count':1})
            with self.assertRaises(Cancelled):
                call(evidence, 'discovery.reserve', lambda: models.reserve(job, 'responses', payload),
                     lambda value: {'result_category':'unexpected_reserved','submit_count':1})
            self.assertEqual(call(evidence, 'media.finish', lambda: media.finish(job, result={}),
                lambda value: {'result_category':value,'result_count':1}), 'cancelled')
            with db.tx() as cur:
                self.assertTrue(models.unresolved_for_conversation(cur, job['conversation_id']))
                cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
                original = cur.fetchone()
                cur.execute('SELECT id FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3', (job['conversation_id'],))
                original_turns = cur.fetchall()
            def late_receipt():
                models.receipt(job['id'], token, result={'late':'original response'})
                telemetry.event('fixture.discovery.receipt_returned', request_key=token, result_count=1)
            call(evidence, 'discovery.receipt', late_receipt,
                lambda value: {'result_category':'original_request_settled','result_count':1})
            def route():
                self.assertEqual([row['name'] for row in evidence.calls],
                    ['discovery.reserve','media.cancel','discovery.reserve','media.finish','discovery.receipt'])
                return {'matched_count':len(evidence.calls),'expected_count':5}
            def no_duplicates():
                with db.tx() as cur:
                    cur.execute('SELECT request_key,state,response FROM discovery_model_attempts WHERE job_id=%s LIMIT 2', (job['id'],))
                    rows = cur.fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['request_key'], token)
                self.assertEqual(rows[0]['state'], 'completed')
                self.assertEqual(db.decode(rows[0]['response']), {'late':'original response'})
                return {'resource_count':len(rows),'expected_count':1}
            def identity():
                with db.tx() as cur:
                    self.assertFalse(models.unresolved_for_conversation(cur, job['conversation_id']))
                    cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
                    self.assertEqual(cur.fetchone(), original)
                    cur.execute('SELECT id FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3', (job['conversation_id'],))
                    turns = cur.fetchall()
                self.assertEqual(turns, original_turns)
                return {'matched_count':len(turns),'expected_count':len(original_turns)}
            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('no_duplicate_side_effects', no_duplicates)
            evidence.assertion('original_identity_preserved', identity)

    @tracked_sql(1, ['completed'], 'discovery.receipt')
    def test_receipt_reuse_survives_lease_change(self):
        job = self.running()
        payload = {'model': 'test', 'max_output_tokens': 200, 'input': 'sample'}
        token, _ = self.reserve(job, 'responses', payload)
        self.receipt(job['id'], token, result={'output_text': '原始候选'})
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (job['id'],))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s', (job['id'],))
        restored = media.claim('discovery', admission=False)
        self.assertEqual(self.reserve(restored, 'responses', payload), (None, {'output_text': '原始候选'}))
        with self.assertRaises(db.LeaseLost):
            self.reserve(job, 'responses', payload)

    @tracked_sql(1, ['completed'], 'discovery.receipt')
    def test_unknown_blocks_replay_and_changed_input_until_late_receipt(self):
        job = self.running()
        payload = {'model': 'test', 'max_output_tokens': 200, 'input': 'sample'}
        token, _ = self.reserve(job, 'responses', payload)
        for request in (payload, {**payload, 'input': 'changed'}):
            with self.assertRaises(OperationError) as raised:
                self.reserve(job, 'responses', request)
            self.assertEqual(raised.exception.failure.code, 'discovery_model_unknown')
        self.receipt(job['id'], token, failure=Failure('timeout', '超时', 'execution', side_effect_state='unknown'))
        self.receipt(job['id'], token, result={'output_text': 'late'})
        self.assertEqual(self.reserve(job, 'responses', payload), (None, {'output_text': 'late'}))

    @tracked_sql(4, ['started'], 'discovery.concurrent_reserve')
    def test_concurrent_jobs_obey_global_inflight_budget(self):
        os.environ.update(XIAOBAI_CLUSTER_DISCOVERY_CONCURRENCY='4', XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT='1')
        jobs = [self.running() for _ in range(4)]
        barrier = Barrier(4)
        def reserve(job):
            barrier.wait(timeout=10)
            try:
                return models.reserve(job, 'responses', {'model': 'test', 'max_output_tokens': 200})[0]
            except OperationError as error:
                self.assertEqual(error.failure.code, 'discovery_model_busy')
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            tokens = self.observe('discovery.concurrent_reserve', lambda:list(pool.map(reserve, jobs)),
                lambda results:{'result_category':'original_reservations', 'submit_count':len(results),
                                'result_count':sum(bool(key) for key in results),
                                'failure':{'error_code':'discovery_model_busy', 'error_phase':'admission',
                                           'reason':'concurrent_reservation_rejections'} if results.count(None) else {}})
        self.assertEqual(tokens.count(None), 3)
        self.requests_seen.update((key, job['id']) for key, job in zip(tokens, jobs, strict=True) if key)
        self.assertEqual(sum(token is not None for token in tokens), 1)

    @tracked_sql(2, ['unknown'], 'discovery.reserve')
    def test_completed_calls_still_consume_rate_and_archived_unknown_consumes_capacity(self):
        os.environ['XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE'] = '1'
        first = self.running()
        payload = {'model': 'test', 'max_output_tokens': 200}
        token, _ = self.reserve(first, 'responses', payload)
        self.receipt(first['id'], token, result={'ok': True})
        second = self.running()
        with self.assertRaises(OperationError) as raised:
            self.reserve(second, 'responses', payload)
        self.assertEqual(raised.exception.failure.code, 'discovery_model_rate_limit')
        os.environ.update(XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE='12', XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT='1')
        with db.tx() as cur:
            cur.execute("UPDATE discovery_model_attempts SET state='unknown',is_deleted=1 WHERE request_key=%s", (token,))
        with self.assertRaises(OperationError) as raised:
            self.reserve(second, 'responses', payload)
        self.assertEqual(raised.exception.failure.code, 'discovery_model_busy')

    @tracked_sql(1, ['completed', 'completed', 'completed'], 'discovery.invoke')
    def test_invoker_does_not_resend_completed_call_or_exceed_task_budget(self):
        job = self.running()
        os.environ.update(XIAOBAI_MEDIA_JOB_ID=job['id'], XIAOBAI_MEDIA_JOB_LEASE=job['lease'])
        sent = []
        def send(request_key):
            self.assertNotIn(request_key, self.requests_seen)
            self.requests_seen[request_key] = job['id']
            sent.append(request_key)
            return {'output_text': 'valid'}
        payload = {'model': 'test', 'max_output_tokens': 200}
        self.assertEqual(self.invoke(payload, send), {'output_text': 'valid'})
        self.assertEqual(self.invoke(payload, send), {'output_text': 'valid'})
        self.assertEqual(len(sent), 1)
        for i in (1, 2):
            self.invoke({**payload, 'input': str(i)}, send)
        with self.assertRaises(OperationError) as raised:
            self.invoke({**payload, 'input': '3'}, send)
        self.assertEqual(raised.exception.failure.code, 'discovery_model_budget')
        self.assertEqual(len(sent), 3)

    @tracked_sql(1, ['completed'], 'conversation_deletion.process_one')
    def test_delete_waits_for_original_request_and_late_receipt_never_publishes_job(self):
        job = self.running()
        token, _ = self.reserve(job, 'responses', {'model':'test','max_output_tokens':200})
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s', (job['conversation_id'],))
            conversation_deletion.enqueue(cur, job['conversation_id'])
        self.assertTrue(self.observe('conversation_deletion.process_one', conversation_deletion.process_one))
        with db.tx() as cur:
            cur.execute('SELECT table_name,error FROM conversation_deletion_jobs WHERE conversation_id=%s', (job['conversation_id'],))
            self.assertEqual(cur.fetchone(), {'table_name': None, 'error':'provider_reconciliation_pending'})
            self.assertTrue(models.unresolved_for_conversation(cur, job['conversation_id']))
        self.receipt(job['id'], token, result={'late':True})
        with db.tx() as cur:
            self.assertFalse(models.unresolved_for_conversation(cur, job['conversation_id']))
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
            self.assertEqual(cur.fetchone(), {'status':'running','result':None})
            cur.execute('UPDATE conversation_deletion_jobs SET next_at=NOW(6) WHERE conversation_id=%s', (job['conversation_id'],))
        self.assertTrue(self.observe('conversation_deletion.process_one', conversation_deletion.process_one))
        with db.tx() as cur:
            cur.execute('SELECT error FROM conversation_deletion_jobs WHERE conversation_id=%s', (job['conversation_id'],))
            self.assertIsNone(cur.fetchone()['error'])

    @tracked_sql(1, ['completed'], 'discovery.receipt')
    def test_archived_original_receipt_can_settle_but_cannot_reopen_terminal(self):
        job = self.running(); payload={'model':'test','max_output_tokens':200}
        token, _ = self.reserve(job, 'responses', payload)
        with db.tx() as cur:
            cur.execute("UPDATE discovery_model_attempts SET is_deleted=1,state='unknown' WHERE request_key=%s", (token,))
        self.receipt(job['id'], token, result={'late':'completed'})
        self.receipt(job['id'], token, failure=Failure('timeout','迟到超时','execution',side_effect_state='unknown'))
        with db.tx() as cur:
            cur.execute('SELECT state,is_deleted FROM discovery_model_attempts WHERE request_key=%s', (token,))
            self.assertEqual(cur.fetchone(), {'state':'completed','is_deleted':1})


if __name__ == '__main__':
    unittest.main(verbosity=2)
