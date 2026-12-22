"""Isolated SQL proof of model identity, occupancy and once-only budget settlement."""
from hashlib import sha256
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from shared import db, model_requests


class GatewayLifecycle(unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture

    def scope(self):
        job,_=self.fixture(state=None,running=True)
        execution=db.ident();digest=sha256(b'fixture-capability').hexdigest()
        with db.tx() as cur:
            cur.execute('INSERT INTO sandbox_agent_jobs(job_id,conversation_id,execution_id,capability_hash,'
                        'auth_harness,auth_model,auth_expires_at,requests_left,tokens_left) '
                        "VALUES(%s,%s,%s,%s,'deepseek','fixture',UNIX_TIMESTAMP()+3600,70,100000)",
                        (job['id'],job['conversation_id'],execution,digest))
        return job['id'],execution,digest

    def reserve(self,scope,payload='same'):
        return model_requests.reserve(*scope,10,100,harness='deepseek',request_hash=sha256(payload.encode()).hexdigest())

    def test_unknown_blocks_original_and_changed_payload_without_extra_budget(self):
        scope=self.scope();attempt=self.reserve(scope)
        model_requests.finish(attempt['request_id'],state='unknown')
        for payload in ('same','changed'):
            with self.assertRaises(model_requests.Rejected) as error:self.reserve(scope,payload)
            self.assertEqual(error.exception.code,'model_outcome_unknown')
        with db.tx() as cur:
            cur.execute('SELECT requests_left,tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',(scope[0],))
            self.assertEqual(cur.fetchone(),{'requests_left':69,'tokens_left':99890})

    def test_timeout_cause_scoped_to_original_execution_through_release(self):
        scope = self.scope()
        attempt = self.reserve(scope)
        self.assertIsNone(model_requests.unknown_cause(*scope[:2]))
        model_requests.finish(attempt['request_id'], state='unknown', error_code='model_response_timeout')
        self.assertEqual(model_requests.unknown_cause(*scope[:2]), 'model_response_timeout')
        self.assertIsNone(model_requests.unknown_cause(scope[0], db.ident()))
        self.assertIsNone(model_requests.unknown_cause(db.ident(), scope[1]))
        with db.tx() as cur:
            cur.execute("UPDATE model_gateway_requests SET unconfirmed_until=NOW(6) WHERE request_id=%s",
                        (attempt['request_id'],))
        self.assertTrue(model_requests.expire_one())
        model_requests.finish(attempt['request_id'], state='completed', actual_tokens=15)
        self.assertEqual(model_requests.unknown_cause(*scope[:2]), 'model_response_timeout')
        with self.assertRaises(model_requests.Rejected):
            self.reserve(scope, 'changed')

    def test_same_request_concurrently_submits_once(self):
        scope=self.scope();barrier=Barrier(2)
        def claim():
            barrier.wait(timeout=5)
            try:return self.reserve(scope)
            except model_requests.Rejected:return None
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:claim(),range(2)))
        self.assertEqual(sum(value is not None for value in results),1)

    def test_deadline_release_retains_identity_and_late_usage_cannot_refund_or_replay(self):
        scope=self.scope();attempt=self.reserve(scope)
        with db.tx() as cur:
            cur.execute('UPDATE model_gateway_requests SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(attempt['request_id'],))
        self.assertTrue(model_requests.expire_one())
        model_requests.finish(attempt['request_id'],state='completed',actual_tokens=15)
        with db.tx() as cur:
            cur.execute('SELECT state,actual_tokens,review_at FROM model_gateway_requests WHERE request_id=%s',(attempt['request_id'],))
            row=cur.fetchone();self.assertEqual(row['state'],'expired_unknown');self.assertEqual(row['actual_tokens'],15)
            self.assertIsNotNone(row['review_at'])
            cur.execute('SELECT tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',(scope[0],))
            self.assertEqual(cur.fetchone()['tokens_left'],99890)
        with self.assertRaises(model_requests.Rejected):self.reserve(scope,'changed')

    def test_known_usage_settles_once_across_new_execution_revision(self):
        scope=self.scope();attempt=self.reserve(scope)
        model_requests.finish(attempt['request_id'],state='completed',actual_tokens=None)
        with db.tx() as cur:
            cur.execute('SELECT tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',(scope[0],))
            self.assertEqual(cur.fetchone()['tokens_left'],99890)
            cur.execute('UPDATE sandbox_agent_jobs SET execution_id=%s WHERE job_id=%s',(db.ident(),scope[0]))
        model_requests.finish(attempt['request_id'],state='completed',actual_tokens=15)
        model_requests.finish(attempt['request_id'],state='completed',actual_tokens=15)
        with db.tx() as cur:
            cur.execute('SELECT tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',(scope[0],))
            self.assertEqual(cur.fetchone()['tokens_left'],99985)

    def test_global_pending_limit_is_shared_and_expiry_admits_next_job(self):
        one,two=self.scope(),self.scope()
        with patch.dict(os.environ,{'XIAOBAI_GATEWAY_INFLIGHT_LIMIT':'1'}):
            original=self.reserve(one)
            with self.assertRaises(model_requests.Rejected) as blocked:self.reserve(two)
            self.assertEqual(blocked.exception.code,'model_capacity')
            with db.tx() as cur:
                cur.execute('UPDATE model_gateway_requests SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(original['request_id'],))
            model_requests.expire_one()
            self.assertIsNotNone(self.reserve(two))

    def test_new_execution_cannot_bypass_original_unknown(self):
        job,execution,digest=self.scope();attempt=self.reserve((job,execution,digest))
        model_requests.finish(attempt['request_id'],state='unknown')
        newer=db.ident()
        with db.tx() as cur:cur.execute('UPDATE sandbox_agent_jobs SET execution_id=%s WHERE job_id=%s',(newer,job))
        with self.assertRaises(model_requests.Rejected):self.reserve((job,newer,digest),'changed')

    def test_process_exit_started_intent_blocks_resubmit_and_archive_retains_occupancy(self):
        scope=self.scope();attempt=self.reserve(scope)
        with self.assertRaises(model_requests.Rejected):self.reserve(scope,'changed')
        with db.tx() as cur:
            cur.execute('UPDATE model_gateway_requests SET is_deleted=1,unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(attempt['request_id'],))
        self.assertTrue(model_requests.expire_one())
        with db.tx() as cur:
            cur.execute('SELECT state,is_deleted FROM model_gateway_requests WHERE request_id=%s',(attempt['request_id'],))
            self.assertEqual(cur.fetchone(),{'state':'expired_unknown','is_deleted':1})

    def test_review_page_has_fixed_cutoff_and_bounded_cursor(self):
        from scripts.observe_external_reviews import page
        for _ in range(3):
            attempt=self.reserve(self.scope())
            with db.tx() as cur:
                cur.execute('UPDATE model_gateway_requests SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(attempt['request_id'],))
            model_requests.expire_one()
        first=page(resource='model',limit=2);second=page(resource='model',limit=2,after=first['next'],through=first['through'])
        self.assertEqual(len(first['records']),2);self.assertEqual(len(second['records']),1)
        self.assertIsNone(second['next'])
        with self.assertRaises(ValueError):page(resource='model',limit=101)

    def test_migration_repeat_preserves_original_data_and_rejects_drift(self):
        from shared import maintenance
        from scripts.migrate_model_requests import apply
        self.reserve(self.scope())
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            apply();apply()
            after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                                order_by={name:row['order'] for name,row in before.items()})
            self.assertEqual(before,after)
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE model_gateway_requests MODIFY error_code VARCHAR(63)')
            with self.assertRaisesRegex(RuntimeError,'schema drift'):apply()


if __name__ == '__main__':
    from background_case_capture import install
    install(GatewayLifecycle)
    unittest.main(verbosity=2)
