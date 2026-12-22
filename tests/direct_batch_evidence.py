"""Disposable, fully leased approvals and batch dispatch with bounded HTTP fixtures."""
import asyncio
from collections import Counter
from functools import wraps
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'edit-worker'), str(ROOT/'experiments/video-agent')]
import check_direct_dispatch as dispatch
import direct_dispatch as worker
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, direct_execution, direct_snapshot, media, telemetry
from shared.direct_local import run_sql
from shared.direct_media_http import Response
from test_direct_media_adapters import PROMPT, URL
from test_direct_outputs import generated, response
from v6_generation_process_evidence import failure


class DirectBatchCase(unittest.TestCase):
    """Run the actual queue, SQL authority, lease, one-target cursor and ledger."""
    for method in ('close_database','offer','approve','submit','claim','inspect','_edit',
                   'resources','setup_job','delete_input'):
        locals()[method] = getattr(dispatch.Dispatch,method)

    def setUp(self):
        from run_pagination_check import owned_redis
        self.enterContext(owned_redis())
        self.redis_url = os.environ['XIAOBAI_REDIS_URL']
        dispatch.Dispatch.setUp(self)

    def start(self, **kwargs):
        dispatch.Dispatch.start(self, units=1_000_000, **kwargs)

    def order(self, role, count, *, edit=False):
        self.enterContext(patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT='20',
                                     XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE='40',
                                     XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='10',
                                     XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE='20',
                                     XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='10',
                                     XIAOBAI_PROVIDER_VIDEO_REQUESTS_PER_MINUTE='20'))
        self.role = role
        self.setup_job(count,role,edit=edit)
        self.targets = self.sale.batch.targets
        self.posts, self.polls, self.leases, self.events = [], [], [], []
        self.transport.send.side_effect = self.send
        self.mode = 'accept'
        self.inflight = self.peak = 0
        if role == 'video':
            response(self.download,generated('mp4','854x480',frames=72),'video/mp4')

    def rows(self):
        with db.tx() as cur:
            cur.execute("""SELECT p.state,p.item_id,p.media_kind,p.task_id,p.request_key,p.conversation_id,
                                  b.binding,b.diagnostics,b.result_ref
                           FROM provider_attempts p JOIN direct_execution_bindings b ON p.pk_id=b.attempt_id
                           WHERE p.job_id=%s ORDER BY p.item_id LIMIT 101""",(self.jid,))
            return {row['item_id']:row for row in cur.fetchall()}

    def result(self):
        with db.tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
            return db.decode(cur.fetchone()['result'])

    def cancel(self):
        with db.tx() as cur:
            for _ in range(2):
                self.assertEqual(media.cancel(cur,self.cid,self.jid),'cancelling')

    async def send(self, route, request):
        self.assertEqual(route,self.sale.batch.route)
        self.inflight += 1
        self.peak = max(self.peak,self.inflight)
        try:
            rows = await run_sql(self.rows)
            if request.method == 'POST':
                fresh = [target for target,row in rows.items() if row['state']=='submitting']
                self.assertEqual(len(fresh),1)
                target, = fresh
                self.assertIn(target,self.targets)
                self.assertNotIn(target,self.posts)
                self.posts.append(target)
                self.assertIn(PROMPT,request.body.decode())
                if self.mode=='unknown':
                    body = dict(error=dict(code='UPSTREAM_ERROR',message='nested cause token=PRIVATE_TOKEN'),
                                billing=dict(credits_charged=2),prompt='private input')
                    return Response(503,json.dumps(body).encode())
                if self.mode=='cancel_during_submit':
                    await run_sql(self.cancel)
                if self.role=='video':
                    body = dict(ErrCode=0,Resp=dict(video_id=1000+self.targets.index(target)))
                elif self.mode=='fatal' and target==self.targets[0]:
                    return Response(400,b'{"error":{"code":"InvalidParameter"}}')
                else:
                    body = dict(data=[dict(url=URL+'&target='+target,size='2048x2048',output_format='jpeg')])
            else:
                self.assertEqual((request.method,self.role),('GET','video'))
                number = int(request.path.split('/')[-1])
                target = self.targets[number-1000]
                self.assertEqual((request.path,rows[target]['task_id']),('/video/result/'+str(number),str(number)))
                self.assertEqual(rows[target]['state'],'accepted')
                self.polls.append(target)
                item = dict(id=number,status=5)
                if self.mode=='success':
                    item.update(status=1,url=URL+'&target='+target)
                elif self.mode=='fatal' and target==self.targets[0]:
                    item.update(status=7)
                body = dict(ErrCode=0,Resp=item)
            return Response(200,json.dumps(body).encode())
        finally:
            self.inflight -= 1

    def call(self,operation,invoke,*,phase='submission'):
        with telemetry.bind(job_id=self.jid,conversation_id=self.cid,result_count=0,
                            reason='controlled_direct_batch',error_phase=phase):
            return self.trace.call(operation,invoke,lambda value:dict(
                result_category=operation+'_returned',result_count=int(bool(value))),
                injection_point=self._testMethodName,failure=failure)

    def dispatch(self, *, stale=None, interrupt=False):
        job = stale or self.claim()
        self.assertEqual(job['id'],self.jid)
        if not stale:
            self.assertNotIn(job['lease'], self.leases)
            self.leases.append(job['lease'])
        before = (len(self.posts),len(self.polls),self.download.await_count)

        def invoke():
            if interrupt:
                normal = self.download.side_effect
                try:
                    self.download.side_effect = asyncio.CancelledError
                    with self.assertRaises(asyncio.CancelledError):
                        asyncio.run(worker.execute(job,self))
                finally:
                    self.download.side_effect = normal
                media.pause(job,0,'await_provider')
            else:
                asyncio.run(worker.execute(job,self))
            return self.inspect()

        result = self.call('direct_dispatch.execute',invoke,phase='execution' if self.role=='video'
                           and self.mode=='fatal' else 'submission')
        after = (len(self.posts),len(self.polls),self.download.await_count)
        self.assertLessEqual(sum(after)-sum(before),0 if stale else 1)
        self.events.append(result)
        return job

    def round(self):
        for _ in self.targets:
            self.dispatch()

    def verify_batch(self, *, submits, polls, downloads, operations):
        rows = self.rows()
        with db.tx() as cur:
            cur.execute('SELECT payload,conversation_id,owner_id FROM media_jobs WHERE id=%s',(self.jid,))
            job = cur.fetchone()
            cur.execute("""SELECT kind,target FROM credit_transactions WHERE owner_id=%s
                           AND order_key=%s ORDER BY id LIMIT 102""",(self.uid,'direct.'+self.aid))
            movements = list(cur.fetchall())
            cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 101',(self.jid,))
            attempts = list(cur.fetchall())

        def routing():
            self.assertEqual([c['name'] for c in self.trace.calls],operations)
            self.assertEqual(self.transport.send.await_count,submits+polls)
            self.assertEqual(self.download.await_count,downloads)
            self.assertEqual(self.inflight,0)
            self.assertEqual(self.peak,int(bool(submits)))
            return dict(result_count=len(self.trace.calls),expected_count=len(operations))

        def duplicates():
            self.assertEqual(Counter(self.posts),Counter(self.targets[:submits]))
            self.assertEqual((len(rows),len(attempts),len(self.polls)),(submits,submits,polls))
            self.assertEqual([m['kind'] for m in movements].count('freeze'),1)
            targets = [m['target'] for m in movements if m['kind'] in ('settle','release')]
            self.assertEqual(len(targets),len(set(targets)))
            self.assertTrue(set(targets)<=set(self.targets))
            return dict(submit_count=len(self.posts),resource_count=len(rows))

        def identities():
            self.assertEqual((job['conversation_id'],job['owner_id']),(self.cid,self.uid))
            args = db.decode(job['payload'])
            self.assertEqual(direct_snapshot.batch_manifest(args['_direct_snapshot'],
                             expected_quote_digest=args['quote_digest']),self.sale.batch)
            self.assertEqual(set(rows),set(self.posts))
            for target,row in rows.items():
                self.assertEqual((row['media_kind'],row['conversation_id']),(self.role,self.cid))
                self.assertEqual(row['request_key'],direct_execution.request_key(self.jid,target))
                e = self.sale.batch.execution(target,job_id=self.jid,lease='f'*32,
                                              order_key='direct.'+self.aid,approval_id=self.aid)
                self.assertEqual(db.decode(row['binding']),db.decode(db.encode(e.binding())))
                if self.role=='video' and row['state']!='unknown':
                    self.assertEqual(row['task_id'],str(1000+self.targets.index(target)))
                self.assertNotIn('PRIVATE_TOKEN',str(row))
            return dict(matched_count=len(rows),expected_count=submits)

        self.trace.assertion('dedicated_tools_first',routing)
        self.trace.assertion('no_duplicate_side_effects',duplicates)
        self.trace.assertion('original_identity_preserved',identities)


def batch_case(role, count, *, steps, submits=None, polls=0, downloads=0, edit=False, extra=()):
    def decorate(method):
        @wraps(method)
        def run(case):
            case.order(role,count,edit=edit)
            with DirectToolEvidence(case._testMethodName,dict(job_id=case.jid,conversation_id=case.cid)) as trace:
                case.trace = trace
                method(case)
                case.verify_batch(submits=count if submits is None else submits,polls=polls,downloads=downloads,
                                  operations=['direct_dispatch.execute']*steps+list(extra))
        return run
    return decorate
