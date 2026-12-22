"""Exercise HTTP cancellation and original direct receipts in a disposable SQL database."""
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
from fastapi.testclient import TestClient

import check_direct_dispatch as fixture
import direct_dispatch as dispatch
from api.main import app
from shared import accounts, db, media_errors, telemetry as obs, turns
from shared.direct_media import Response
from test_direct_media_adapters import URL, fake
from test_direct_outputs import generated, response
from v6_research_hooks import OwnedRedis


class Controls(OwnedRedis, unittest.TestCase):
    for method in ('setUp','close_database','start','offer','approve','submit','setup_job','claim','resources','inspect'):
        locals()[method] = getattr(fixture.Dispatch,method)

    def test_cancel_and_reconcile(self):
        self.enterContext(patch.dict(os.environ,XIAOBAI_VIDEO_MODEL='paiwo-v7',XIAOBAI_VIDEO_ALLOWED_MODELS='paiwo-v7'))
        self.setup_job(3,role='video')
        account = dict(username=self.uid,password=db.ident())
        salt = os.urandom(16)
        stored = salt.hex() + ':' + accounts.password_hash(account['password'],salt)
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET password_hash=%s WHERE id=%s',(stored,self.uid))
        client = TestClient(app)
        self.addCleanup(client.close)
        self.assertEqual(client.post('/api/login',json=account).status_code,200)
        stop = client.post(f"/api/conversations/{self.cid}/turns/{self.turn['id']}/cancel")
        self.assertEqual(stop.json()['status'],'cancelling')
        self.assertTrue(stop.headers['x-trace-id'])
        self.assertEqual(turns.finish(self.conv,self.turn,checkpoint={'discard':'yes'}),'cancelled')
        with db.tx() as cur:
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(self.cid,))
            self.assertIsNone(cur.fetchone()['checkpoint'])

        self.transport = fake({})
        def receipt(**fields):
            return Response(200,json.dumps(dict(ErrCode=0,Resp=fields)).encode())
        self.transport.send.side_effect = [
            receipt(video_id=123), TimeoutError(), receipt(video_id=456), Response(200,b'[]'),
            receipt(id=456,status=7), receipt(id=123,status=1,url=URL,credits=24)]
        response(self.download,generated('mp4','854x480',frames=72),'video/mp4')
        job = self.claim()
        args = db.decode(job['payload'])
        batch = dispatch._batch(job,args)

        def step(target):
            e = dispatch._execution(job,args,batch,target)
            return asyncio.run(dispatch.advance_original(e,args['_direct_snapshot'],
                authority=partial(dispatch._authority,frozen=args['_generation_settings']),
                finalize=dispatch._finalize,**self.resources(e.route,deadline=monotonic()+12)))

        self.assertEqual(step('target0').attempt.state,'accepted')
        pending = step('target0').attempt
        self.assertEqual((pending.state,pending.incident.transport_issue),('accepted','timeout'))
        self.assertEqual(step('target1').attempt.state,'accepted')
        malformed = step('target1').attempt
        self.assertEqual((malformed.state,malformed.incident.failure().code),('accepted','provider_task_pending'))
        failed = step('target1').attempt
        self.assertEqual(failed.state,'failed')
        self.assertEqual((failed.incident.phase,failed.incident.failure().side_effect_state),('execution','accepted'))
        # A terminal status alone is not a policy diagnosis. Explicit rejection codes are mapped separately.
        self.assertEqual(failed.incident.failure().code,'provider_unclassified_error')
        policy = media_errors.capture(failed.scope,phase='execution',outcome='failed',
            body=dict(ErrCode=500054,ErrMsg='fixture policy detail'),http_status=200)
        self.assertEqual(policy.public()['code'],'provider_content_rejected')
        self.assertNotIn('fixture policy detail',str(policy.public()))
        self.assertTrue(step('target1').receipt.posted)
        self.assertTrue(step('target1').receipt.replayed)
        self.assertEqual(self.transport.send.await_count,5)

        url = f'/api/conversations/{self.cid}/jobs/{self.jid}/cancel'
        self.assertEqual(client.post(url).json()['status'],'cancelling')
        cancelled = step('target2')
        self.assertIsNone(cancelled.attempt)
        self.assertEqual(cancelled.receipt.reason,'cancelled_before_send')
        self.assertEqual(step('target0').receipt.reason,'cannot_cancel')
        self.assertTrue(step('target0').receipt.can_publish)
        self.assertIsNone(dispatch._select(job,args,batch))
        self.assertEqual(self.inspect(),('failed',1,70_000,0))
        calls = [c.args[1] for c in self.transport.send.await_args_list]
        self.assertEqual([r.method for r in calls],['POST','GET','POST','GET','GET','GET'])
        self.assertEqual([r.path for r in calls if r.method=='GET'],
                         ['/video/result/'+tid for tid in ('123','456','456','123')])
        with db.tx() as cur:
            cur.execute('SELECT item_id,task_id,state FROM provider_attempts WHERE job_id=%s ORDER BY item_id LIMIT 4',
                        (self.jid,))
            self.assertEqual(list(cur.fetchall()),[dict(item_id='target0',task_id='123',state='completed'),
                                                   dict(item_id='target1',task_id='456',state='failed')])
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
            result = db.decode(cur.fetchone()['result'])
            self.assertEqual(result['delivered'],['target0'])
            self.assertEqual(result['released'],['target1','target2'])
            self.assertNotIn('456',str(result['message']))
        error = client.post('/api/register',json={'username':'','password':'invalid'}).json()['error']
        self.assertEqual(error['code'],'invalid_input')
        self.assertTrue(error['reference'])
        self.assertEqual(obs.scrub({'Authorization':'opaque','prompt':'ok'})['Authorization'],'[REDACTED]')
        self.assertEqual(obs.scrub(['--api-key','opaque'])[1],'[REDACTED]')


def main():
    unittest.main()


if __name__ == '__main__':
    main()
