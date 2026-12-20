"""Owned MySQL lifecycle tests; no paid model calls or production mutations."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
import json
import subprocess
import sys
from threading import Barrier
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from shared import db, director_model_requests as ledger


class DirectorModelLifecycle(unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture

    def scope(self):
        job,_=self.fixture(state='completed')
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='running' WHERE id=%s",(job['turn_id'],))
            cur.execute('UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s '
                        'WHERE id=%s',(job['lease'],job['turn_id'],job['conversation_id']))
        return job['conversation_id'],job['lease'],job['turn_id']

    def reserve(self,scope,payload='first'):
        return ledger.reserve(*scope,sha256(payload.encode()).hexdigest())

    def test_original_unknown_blocks_changed_payload_and_new_lease(self):
        scope=self.scope();request=self.reserve(scope)
        ledger.finish(request['request_id'],'unknown','director_model_outcome_unknown')
        with self.assertRaises(ledger.Rejected):self.reserve(scope,'changed')
        newer=db.ident()
        with db.tx() as cur:cur.execute('UPDATE conversations SET lease=%s WHERE id=%s',(newer,scope[0]))
        with self.assertRaises(ledger.Rejected):self.reserve((scope[0],newer,scope[2]),'changed')
        self.assertEqual(ledger.unresolved_failure(scope[2]).side_effect_state,'unknown')

    def test_two_connections_reserve_original_request_once(self):
        scope=self.scope();barrier=Barrier(2)
        def call():
            barrier.wait(timeout=5)
            try:return self.reserve(scope)
            except ledger.Rejected:return None
        with ThreadPoolExecutor(max_workers=2) as pool:rows=list(pool.map(lambda _:call(),range(2)))
        self.assertEqual(sum(row is not None for row in rows),1)

    def test_global_unknown_occupancy_survives_archive_and_releases_for_next_user(self):
        first,second=self.scope(),self.scope()
        with patch.dict(os.environ,{'XIAOBAI_DSH_MODEL_INFLIGHT_LIMIT':'1'}):
            request=self.reserve(first)
            with db.tx() as cur:
                cur.execute('UPDATE director_model_requests SET is_deleted=1 WHERE request_id=%s',(request['request_id'],))
            with self.assertRaises(ledger.Rejected) as error:self.reserve(second)
            self.assertEqual(error.exception.code,'director_model_capacity')
            with db.tx() as cur:
                cur.execute('UPDATE director_model_requests SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(request['request_id'],))
            self.assertTrue(ledger.expire_one());self.assertIsNotNone(self.reserve(second))
        ledger.record_identity(request['request_id'],'late-provider-id')
        ledger.finish(request['request_id'],'completed')
        with db.tx() as cur:
            cur.execute('SELECT state,is_deleted,provider_request_id,review_at FROM director_model_requests WHERE request_id=%s',(request['request_id'],))
            row=cur.fetchone();self.assertEqual(row['state'],'expired_unknown');self.assertEqual(row['is_deleted'],1)
            self.assertEqual(row['provider_request_id'],'late-provider-id');self.assertIsNotNone(row['review_at'])
        with self.assertRaises(ledger.Rejected):self.reserve(first,'changed')

    def test_cancelled_stale_or_cross_session_scope_never_creates_intent(self):
        scope=self.scope()
        for invalid in ((db.ident(),scope[1],scope[2]),(scope[0],db.ident(),scope[2]),(scope[0],scope[1],db.ident())):
            with self.assertRaises(ledger.Rejected):self.reserve(invalid)
        with db.tx() as cur:cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s',(scope[2],))
        with self.assertRaises(ledger.Rejected):self.reserve(scope)
        with db.tx() as cur:
            cur.execute('SELECT id FROM director_model_requests LIMIT 1');self.assertIsNone(cur.fetchone())

    def test_native_append_uses_actual_input_and_keeps_parent_lease(self):
        scope=self.scope();request=self.reserve(scope);ledger.finish(request['request_id'],'completed')
        appended=db.ident()
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM conversations WHERE id=%s',(scope[0],));owner=cur.fetchone()['owner_id']
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,origin_turn_id) "
                        "VALUES(%s,%s,%s,%s,'user','{}','running',%s)",(appended,scope[0],owner,appended,scope[2]))
        new=self.reserve((scope[0],scope[1],appended),'new input')
        self.assertEqual(new['turn_id'],appended)
        with db.tx() as cur:
            cur.execute('SELECT lease,director_turn_id FROM conversations WHERE id=%s',(scope[0],))
            self.assertEqual(cur.fetchone(),{'lease':scope[1],'director_turn_id':scope[2]})

    def test_known_rejection_allows_retry_but_completed_original_does_not(self):
        scope=self.scope();one=self.reserve(scope);ledger.finish(one['request_id'],'rejected','director_model_throttled')
        two=self.reserve(scope);ledger.finish(two['request_id'],'completed')
        ledger.finish(two['request_id'],'unknown')
        with self.assertRaises(ledger.Rejected) as error:self.reserve(scope)
        self.assertEqual(error.exception.code,'director_model_duplicate')
        self.assertIsNotNone(self.reserve(scope,'following model step'))

    def test_per_input_budget_cannot_be_bypassed_by_rejected_retries(self):
        scope=self.scope()
        with patch.dict(os.environ,{'XIAOBAI_DSH_MODEL_REQUEST_LIMIT':'2'}):
            for _ in range(2):
                request=self.reserve(scope);ledger.finish(request['request_id'],'rejected')
            with self.assertRaises(ledger.Rejected) as error:self.reserve(scope)
            self.assertEqual(error.exception.code,'director_model_budget_exhausted')

    def test_expiry_review_is_bounded_and_never_changes_parent(self):
        from scripts.observe_external_reviews import page
        scopes=[self.scope(),self.scope(),self.scope()]
        for scope in scopes:
            request=self.reserve(scope)
            with db.tx() as cur:
                cur.execute('UPDATE director_model_requests SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(request['request_id'],))
            self.assertTrue(ledger.expire_one())
        first=page(resource='director_model',limit=2)
        last=page(resource='director_model',limit=2,after=first['next'],through=first['through'])
        self.assertEqual(len(first['records']),2);self.assertEqual(len(last['records']),1);self.assertIsNone(last['next'])
        with db.tx() as cur:
            cur.execute('SELECT status FROM turns WHERE id IN %s',(tuple(s[2] for s in scopes),))
            self.assertTrue(all(r['status']=='running' for r in cur.fetchall()))

    def test_two_os_processes_share_global_capacity(self):
        scopes=[self.scope(),self.scope()]
        script="""import json,sys
from hashlib import sha256
from shared import director_model_requests as ledger
scope=json.loads(sys.argv[1]);print('ready',flush=True);sys.stdin.readline()
try:result=ledger.reserve(*scope,sha256(b'owned').hexdigest())
except ledger.Rejected as error:result={'code':error.code}
print(json.dumps(result),flush=True)
"""
        env={**os.environ,'XIAOBAI_DSH_MODEL_INFLIGHT_LIMIT':'1'}
        children=[subprocess.Popen([sys.executable,'-c',script,json.dumps(scope)],env=env,
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for scope in scopes]
        try:
            # Both processes start before the gate opens; the SQL row is cluster authority.
            for child in children:child.stdin.write('go\n');child.stdin.flush()
            results=[]
            for child in children:
                output,error=child.communicate(timeout=10);self.assertEqual(child.returncode,0,error)
                results.append(json.loads(output.splitlines()[-1]))
            self.assertEqual(sum('request_id' in row for row in results),1)
            self.assertEqual(sum(row.get('code')=='director_model_capacity' for row in results),1)
        finally:
            for child in children:
                if child.poll() is None:child.kill();child.communicate(timeout=5)

    def test_execution_failure_reports_actual_append_and_ignores_new_lease(self):
        scope=self.scope();request=self.reserve(scope)
        self.assertIsNotNone(ledger.execution_failure(scope[0],scope[1]))
        self.assertIsNone(ledger.execution_failure(scope[0],db.ident()))
        ledger.finish(request['request_id'],'completed')
        self.assertIsNone(ledger.execution_failure(scope[0],scope[1]))

    def test_migration_repeat_preserves_data_and_rejects_schema_drift(self):
        from shared import maintenance
        from scripts.migrate_director_model_requests import apply
        self.reserve(self.scope())
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            apply();apply()
            after=maintenance.data_fingerprints(columns={k:v['columns'] for k,v in before.items()},order_by={k:v['order'] for k,v in before.items()})
            self.assertEqual(before,after)
            with db.connect(autocommit=True) as c,c.cursor() as q:
                q.execute('ALTER TABLE director_model_requests MODIFY error_code VARCHAR(63)')
            with self.assertRaisesRegex(RuntimeError,'schema drift'):apply()


if __name__ == '__main__':
    from background_case_capture import install
    install(DirectorModelLifecycle)
    unittest.main(verbosity=2)
