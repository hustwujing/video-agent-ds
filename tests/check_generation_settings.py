"""Owned approvals and deterministic transport. Only new intents recheck model permissions."""
import asyncio
from functools import partial
import json
import os
from pathlib import Path
import sys
from time import monotonic
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'edit-worker'))
import check_direct_dispatch as fixture
import direct_dispatch as dispatch
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, direct_execution
from shared.direct_media import Response
from shared.errors import OperationError
from test_direct_media_adapters import fake
from v6_research_hooks import OwnedRedis


class GenerationSettings(OwnedRedis, unittest.TestCase):
    for method in ('setUp','close_database','start','offer','approve','submit','setup_job','claim','resources'):
        locals()[method] = getattr(fixture.Dispatch,method)

    def begin(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_VIDEO_MODEL='paiwo-v7',
                                     XIAOBAI_VIDEO_ALLOWED_MODELS='paiwo-v7,sed2'))
        self.setup_job(2,role='video')
        self.job = self.claim()
        self.transport = fake({})
        self.transport.send.side_effect = [
            Response(200,json.dumps(dict(ErrCode=0,Resp=row)).encode())
            for row in (dict(video_id=123),dict(id=123,status=5),dict(id=123,status=5))]
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,
            {'job_id':self.jid,'conversation_id':self.cid,'turn_id':self.job['turn_id']}))

    def step(self, target):
        def run():
            with db.tx() as cur:
                cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(self.jid,))
                args = db.decode(cur.fetchone()['payload'])
            batch = dispatch._batch(self.job,args)
            e = dispatch._execution(self.job,args,batch,target)
            return asyncio.run(dispatch.advance_original(e,args['_direct_snapshot'],
                authority=partial(dispatch._authority,frozen=args.get('_generation_settings')),
                finalize=dispatch._finalize,**self.resources(e.route,deadline=monotonic()+12)))

        def classify(error):
            if isinstance(error,OperationError):
                code,phase = error.failure.code,error.failure.phase
            else:
                self.assertIsInstance(error,ValueError)
                code,phase = 'invalid_input','input_validation'
            return dict(error_code=code,error_phase=phase,reason='owned_model_drift',data=dict(result_count=0))

        return self.trace.call('direct_generation.advance_original',run,
            lambda step:dict(result_category=step.attempt.state,result_count=1),failure=classify,
            injection_point=self._testMethodName)

    def verify(self, attempts):
        calls = [c.args for c in self.transport.send.await_args_list]
        with db.tx() as cur:
            cur.execute('SELECT task_id,state,request_key FROM provider_attempts WHERE job_id=%s LIMIT 2',(self.jid,))
            rows = list(cur.fetchall())
        def routing():
            self.assertEqual([c['name'] for c in self.trace.calls],
                             ['direct_generation.advance_original'] * (5 if attempts else 2))
            self.assertEqual([req.method for _,req in calls],['POST','GET','GET'] if attempts else [])
            return dict(result_count=len(calls))
        def unique():
            self.assertEqual(len(rows),attempts)
            self.assertEqual(sum(req.method == 'POST' for _,req in calls),attempts)
            return dict(submit_count=attempts,resource_count=len(rows))
        def original():
            self.assertTrue(all(route == self.sale.batch.route for route,_ in calls))
            self.assertEqual(rows,[dict(task_id='123',state='accepted',
                request_key=direct_execution.request_key(self.jid,'target0'))] if attempts else [])
            for _,req in calls[1:]:
                self.assertEqual(req.path,'/video/result/123')
            return dict(matched_count=len(rows))
        self.trace.assertion('dedicated_tools_first',routing)
        self.trace.assertion('no_duplicate_side_effects',unique)
        self.trace.assertion('original_identity_preserved',original)

    def test_removed_model_blocks_fresh_call_but_original_receipt_is_still_read(self):
        self.begin()
        self.assertEqual(self.step('target0').attempt.state,'accepted')
        self.assertEqual(self.step('target0').attempt.state,'accepted')
        with db.tx() as cur:
            cur.execute("UPDATE agent_model_policies SET revision=1,default_model='sed2',allowed_models=%s WHERE role='video'",
                        (db.encode(['sed2']),))
            self.assertEqual(cur.rowcount,1)
        with self.assertRaises(OperationError) as removed:
            self.step('target1')
        self.assertEqual(removed.exception.failure.code,'generation_reconfirmation_required')
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET payload=JSON_SET(payload,'$._generation_settings.model','sed2') WHERE id=%s",
                        (self.jid,))
        with self.assertRaises(OperationError) as changed:
            self.step('target1')
        self.assertEqual(changed.exception.failure.code,'generation_reconfirmation_required')
        self.assertEqual(self.step('target0').attempt.state,'accepted')
        self.verify(1)

    def test_mutated_frozen_settings_and_missing_model_never_reach_provider(self):
        self.begin()
        for mutation in ("JSON_REMOVE(payload,'$._generation_settings.model')",
                         "JSON_SET(payload,'$._generation_settings.model','sed2')"):
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET payload='+mutation+' WHERE id=%s',(self.jid,))
            with self.assertRaises(OperationError) as failure:
                self.step('target0')
            self.assertEqual(failure.exception.failure.code,'generation_reconfirmation_required')
        self.verify(0)


if __name__ == '__main__':
    unittest.main()
