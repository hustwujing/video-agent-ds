"""Bounded loopback transport for direct image/video capacity canaries."""
import asyncio
from dataclasses import replace
import os
from pathlib import Path
import re
import sys
from unittest.mock import patch

import httpx

from shared import credit_ledger, db, direct_admission, direct_execution, direct_story, direct_takes, media
from shared.direct_media_http import Response
from shared.media_routes import RouteChoice
from shared.objects import ObjectStore
from test_direct_offers import make_offers
from test_direct_story import state as plan_fixture


def plan(kind, cid, shot):
    state = plan_fixture()
    state.update(run_id='ultimate', conversation_id=cid, plan_version=1, mode='free_create',
                 blueprint_id='free_create', blueprint_title='受控容量验收计划', bound_characters=[],
                 post_assembly={}, script_doc={'title':'压力测试已确认剧本',
                     'shots_outline':[{'shot_id':shot, 'dialogue':'', 'visual':'蓝色色块'}]})
    design, video = state['design_image_stage'][0], state['video_shots'][0]
    design.update(design_id=shot, prompt='蓝色色块', title='容量验收图片', takes=[])
    video.update(shot_id=shot, index=1, title='容量验收视频', visual='蓝色色块', prompt='蓝色色块', takes=[])
    video.pop('adapter_routes')
    state['design_image_stage' if kind=='video' else 'video_shots'] = []
    return state


def approve(conversation, turn, kind, phase, shot, state, manifest, workspace):
    cid, uid, lease = (conversation[k] for k in ('id', 'owner_id', 'lease'))
    offers = make_offers()
    settings = state['generation_settings'][kind]
    offer = offers.resolve(kind, settings['model'], settings.get('provider'))
    story = direct_story.build(state, manifest, workspace, run_id='ultimate', phase=phase,
                               shot_ids=[shot], owner_id=uid, conversation_id=cid,
                               route=offer.route, policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
    choice = RouteChoice(role=kind, selection_revision=settings['selection_revision'], explicit=offer.route.ref)
    sale = replace(direct_admission.Sale.from_plans(story.plans, offers.registry, choice),
                   workspace_digest=db.fingerprint(manifest), expected_scope=db.fingerprint(story.frozen))
    response = direct_admission.request(cid, lease, turn['id'], phase, sale, valid_seconds=offer.valid_seconds)
    aid = response['approval_id']
    # Explicit consent only for this exact pending lab quote. Keep the original
    # director lease so that there are still exactly three admitted user turns.
    with db.tx() as cur:
        cur.execute('SELECT DATABASE() AS name')
        assert cur.fetchone()['name']=='xiaobai_claim_check_ultimate_'+os.environ['ULTIMATE_EXECUTION_ID']
        db.fence(cur, cid, lease)
        credit_ledger.grant(cur, uid, 'capacity', units=100_000, actor='fixture', evidence='isolated')
        cur.execute("UPDATE approvals SET status='approved' WHERE id=%s AND conversation_id=%s "
                    "AND status='pending' AND is_deleted=0", (aid, cid))
        assert cur.rowcount==1
    return sale, aid


class Runtime:
    def __init__(self, sale, job, directory):
        self.sale = sale
        self.routes = {sale.batch.route.ref:sale.batch.route}
        self.store, self.root = ObjectStore(), directory
        self.key = direct_execution.request_key(job['id'], sale.batch.targets[0])
        self.origin = os.environ['ULTIMATE_PROVIDER_URL']
        assert re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}', self.origin)
        self.calls = []

    def resources(self, route, *, deadline):
        return dict(transport=self, registry=self.sale.registry, store=self.store, root=self.root,
                    allowed_hosts=frozenset({'output.invalid'}), deadline=deadline)

    async def send(self, route, request):
        assert route==self.sale.batch.route and request.path.startswith('/')
        self.calls.append((request.method, request.path))
        async with httpx.AsyncClient(trust_env=False,timeout=5) as client:
            result = await client.request(request.method, self.origin+request.path, content=request.body,
                                          headers={'Content-Type':request.content_type, 'X-Fixture-Key':self.key})
            assert len(result.content)<=request.response_limit
            return Response(result.status_code, result.content)

    async def download(self, url, deadline, *, on_headers, on_chunk):
        path = '/fixture/'+self.sale.batch.domain
        assert url=='https://output.invalid'+path
        self.calls.append(('GET', path))
        async with asyncio.timeout_at(deadline), httpx.AsyncClient(trust_env=False,timeout=15) as client:
            async with client.stream('GET', self.origin+path, headers={'X-Fixture-Key':self.key}) as result:
                on_headers(result.status_code, [(name.lower(), value) for name, value in result.headers.raw])
                async for block in result.aiter_bytes(65536):
                    await on_chunk(block)


def execute(job, sale, directory, claim):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'edit-worker'))
    import direct_dispatch
    runtime = Runtime(sale, job, directory)
    kind = sale.batch.domain
    aid = direct_takes.asset_id(job['id'], sale.batch.targets[0])
    with patch('shared.direct_outputs.download', runtime.download):
        for step in range(5):
            assert media.is_direct(job)
            asyncio.run(direct_dispatch.execute(job,runtime))
            with db.tx() as cur:
                cur.execute("SELECT status,result FROM media_jobs WHERE id=%s", (job['id'],))
                row = cur.fetchone()
                if row['status']=='completed':
                    result = db.decode(row['result'])
                    assert result['delivered']==list(sale.batch.targets) and not result['released']
                    assert result.get('plan_update')!='unavailable'
                    cur.execute('SELECT name,object_ref FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                                (aid, job['conversation_id']))
                    asset = cur.fetchone()
                    balance = credit_ledger.balance(cur,job['owner_id'])
                    assert balance['frozen_units']==0 and balance['available_units']==(90_000 if kind=='image' else 60_000)
                    cur.execute('SELECT kind,units FROM credit_transactions WHERE owner_id=%s AND order_key=%s ORDER BY id LIMIT 3',
                                (job['owner_id'], db.decode(job['payload'])['_direct_order']))
                    freeze, settle = cur.fetchall()
                    assert (freeze['kind'], settle['kind'])==('freeze','settle') and freeze['units']==settle['units']
                    break
                assert row['status']=='running'
            next_job = claim()
            assert next_job['id']==job['id'] and next_job['lease']!=job['lease']
            job = next_job
        else:
            raise AssertionError('Direct canary did not reach delivery')
    expected = [('POST','/images/generations')] if kind=='image' else [
        ('POST','/contents/generations/tasks'), ('GET','/contents/generations/tasks/ultimate-'+runtime.key[:24])]
    assert runtime.calls==expected+[('GET','/fixture/'+kind)], runtime.calls
    return {'job_id':job['id'],'kind':kind,'ref':db.decode(asset['object_ref']),'file':asset['name'],
            'cleanup':None,'request_key':runtime.key,'http_operations':runtime.calls,'steps':step+1}
