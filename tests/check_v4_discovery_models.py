"""Actual MySQL fencing; remote calls are controlled substitutes, not live models."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
import unittest

import check_v4_discovery_queue as queue_cases
from shared import db, discovery_models as models, media, conversation_deletion
from shared.errors import Cancelled, Failure, OperationError


class DiscoveryModels(unittest.TestCase):
    setUp = queue_cases.DiscoveryQueue.setUp
    cleanup = queue_cases.DiscoveryQueue.cleanup
    job = queue_cases.DiscoveryQueue.job

    def running(self):
        self.job('image_search')
        return media.claim('discovery', admission=True)

    def test_expiry_releases_model_slot_without_replay_or_late_parent_mutation(self):
        from shared.external_reconciliation import expire_discovery
        os.environ['XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT']='1'
        original=self.running();payload={'max_output_tokens':200}
        token,_=models.reserve(original,'responses',payload)
        with db.tx() as cur:
            cur.execute('UPDATE discovery_model_attempts SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_key=%s',(token,))
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(original['id'],));parent=cur.fetchone()
        self.assertTrue(expire_discovery());self.assertFalse(expire_discovery())
        models.receipt(original['id'],token,result={'late':'evidence'})
        with db.tx() as cur:
            cur.execute('SELECT state,response,error FROM discovery_model_attempts WHERE request_key=%s',(token,));row=cur.fetchone()
            self.assertEqual(row['state'],'expired_unknown');self.assertEqual(db.decode(row['response']),{'late':'evidence'})
            self.assertTrue(db.decode(row['error'])['occupancy_expiry']['local_occupancy_released'])
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(original['id'],));self.assertEqual(cur.fetchone(),parent)
        with self.assertRaises(OperationError):models.reserve(original,'responses',payload)
        with self.assertRaises(OperationError):models.reserve(original,'responses',{**payload,'input':'changed'})
        next_job=self.running();self.assertIsNotNone(models.reserve(next_job,'responses',payload)[0])

    def test_expired_original_execution_cannot_start_another_model_request(self):
        job = self.running()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET started_at=NOW(6)-INTERVAL 10 MINUTE WHERE id=%s', (job['id'],))
        with self.assertRaises(OperationError) as raised:
            models.reserve(job, 'responses', {'max_output_tokens':200})
        self.assertEqual(raised.exception.failure.code, 'discovery_timeout')
        with db.tx() as cur:
            cur.execute('SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 1', (job['id'],))
            self.assertIsNone(cur.fetchone())

    def test_cancelled_task_keeps_original_request_until_late_receipt(self):
        job = self.running()
        payload = {'max_output_tokens':200}
        token, _ = models.reserve(job, 'responses', payload)
        with db.tx() as cur:
            media.cancel(cur, job['conversation_id'], job['id'])
        with self.assertRaises(Cancelled): models.reserve(job, 'responses', payload)
        self.assertEqual(media.finish(job, result={}), 'cancelled')
        with db.tx() as cur:
            self.assertTrue(models.unresolved_for_conversation(cur, job['conversation_id']))
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
            original = cur.fetchone()
            cur.execute('SELECT id FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3', (job['conversation_id'],))
            original_turns = cur.fetchall()
        models.receipt(job['id'], token, result={'late':'original response'})
        with db.tx() as cur:
            self.assertFalse(models.unresolved_for_conversation(cur, job['conversation_id']))
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
            self.assertEqual(cur.fetchone(), original)
            cur.execute('SELECT id FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3', (job['conversation_id'],))
            self.assertEqual(cur.fetchall(), original_turns)

    def test_receipt_reuse_survives_lease_change(self):
        job = self.running()
        payload = {'model': 'test', 'max_output_tokens': 200, 'input': 'sample'}
        token, _ = models.reserve(job, 'responses', payload)
        models.receipt(job['id'], token, result={'output_text': '原始候选'})
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (job['id'],))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s', (job['id'],))
        restored = media.claim('discovery', admission=False)
        self.assertEqual(models.reserve(restored, 'responses', payload), (None, {'output_text': '原始候选'}))
        with self.assertRaises(db.LeaseLost):
            models.reserve(job, 'responses', payload)

    def test_unknown_blocks_replay_and_changed_input_until_late_receipt(self):
        job = self.running()
        payload = {'model': 'test', 'max_output_tokens': 200, 'input': 'sample'}
        token, _ = models.reserve(job, 'responses', payload)
        for request in (payload, {**payload, 'input': 'changed'}):
            with self.assertRaises(OperationError) as raised:
                models.reserve(job, 'responses', request)
            self.assertEqual(raised.exception.failure.code, 'discovery_model_unknown')
        models.receipt(job['id'], token, failure=Failure('timeout', '超时', 'execution', side_effect_state='unknown'))
        models.receipt(job['id'], token, result={'output_text': 'late'})
        self.assertEqual(models.reserve(job, 'responses', payload), (None, {'output_text': 'late'}))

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
            tokens = list(pool.map(reserve, jobs))
        self.assertEqual(sum(token is not None for token in tokens), 1)

    def test_completed_calls_still_consume_rate_and_archived_unknown_consumes_capacity(self):
        os.environ['XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE'] = '1'
        first = self.running()
        payload = {'model': 'test', 'max_output_tokens': 200}
        token, _ = models.reserve(first, 'responses', payload)
        models.receipt(first['id'], token, result={'ok': True})
        second = self.running()
        with self.assertRaises(OperationError) as raised:
            models.reserve(second, 'responses', payload)
        self.assertEqual(raised.exception.failure.code, 'discovery_model_rate_limit')
        os.environ.update(XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE='12', XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT='1')
        with db.tx() as cur:
            cur.execute("UPDATE discovery_model_attempts SET state='unknown',is_deleted=1 WHERE request_key=%s", (token,))
        with self.assertRaises(OperationError) as raised:
            models.reserve(second, 'responses', payload)
        self.assertEqual(raised.exception.failure.code, 'discovery_model_busy')

    def test_invoker_does_not_resend_completed_call_or_exceed_task_budget(self):
        job = self.running()
        os.environ.update(XIAOBAI_MEDIA_JOB_ID=job['id'], XIAOBAI_MEDIA_JOB_LEASE=job['lease'])
        sent = []
        def send(request_key):
            sent.append(request_key)
            return {'ok': True}
        payload = {'model': 'test', 'max_output_tokens': 200}
        self.assertEqual(models.invoke('responses', payload, send), {'ok': True})
        self.assertEqual(models.invoke('responses', payload, send), {'ok': True})
        self.assertEqual(len(sent), 1)
        for i in (1, 2):
            models.invoke('responses', {**payload, 'input': str(i)}, send)
        with self.assertRaises(OperationError) as raised:
            models.invoke('responses', {**payload, 'input': '3'}, send)
        self.assertEqual(raised.exception.failure.code, 'discovery_model_budget')
        self.assertEqual(len(sent), 3)

    def test_delete_waits_for_original_request_and_late_receipt_never_publishes_job(self):
        job = self.running()
        token, _ = models.reserve(job, 'responses', {'model':'test','max_output_tokens':200})
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s', (job['conversation_id'],))
            conversation_deletion.enqueue(cur, job['conversation_id'])
        self.assertTrue(conversation_deletion.process_one())
        with db.tx() as cur:
            cur.execute('SELECT table_name,error FROM conversation_deletion_jobs WHERE conversation_id=%s', (job['conversation_id'],))
            self.assertEqual(cur.fetchone(), {'table_name': None, 'error':'provider_reconciliation_pending'})
            self.assertTrue(models.unresolved_for_conversation(cur, job['conversation_id']))
        models.receipt(job['id'], token, result={'late':True})
        with db.tx() as cur:
            self.assertFalse(models.unresolved_for_conversation(cur, job['conversation_id']))
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
            self.assertEqual(cur.fetchone(), {'status':'running','result':None})
            cur.execute('UPDATE conversation_deletion_jobs SET next_at=NOW(6) WHERE conversation_id=%s', (job['conversation_id'],))
        self.assertTrue(conversation_deletion.process_one())
        with db.tx() as cur:
            cur.execute('SELECT error FROM conversation_deletion_jobs WHERE conversation_id=%s', (job['conversation_id'],))
            self.assertIsNone(cur.fetchone()['error'])

    def test_archived_original_receipt_can_settle_but_cannot_reopen_terminal(self):
        job = self.running(); payload={'model':'test','max_output_tokens':200}
        token, _ = models.reserve(job, 'responses', payload)
        with db.tx() as cur:
            cur.execute("UPDATE discovery_model_attempts SET is_deleted=1,state='unknown' WHERE request_key=%s", (token,))
        models.receipt(job['id'], token, result={'late':'completed'})
        models.receipt(job['id'], token, failure=Failure('timeout','迟到超时','execution',side_effect_state='unknown'))
        with db.tx() as cur:
            cur.execute('SELECT state,is_deleted FROM discovery_model_attempts WHERE request_key=%s', (token,))
            self.assertEqual(cur.fetchone(), {'state':'completed','is_deleted':1})


if __name__ == '__main__':
    unittest.main(verbosity=2)
