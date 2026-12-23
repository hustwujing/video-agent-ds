"""Direct original inputs, SQL and archive recovery. No remote or paid requests.

Selectors are retained for the original Case IDs. The immutable direct snapshot
replaces the former provider-side input upload and dual prompt archive. A missing
snapshot now fails closed. Attachment bytes are needed only before submission.
"""
import asyncio
import base64
import json
import subprocess
from dataclasses import replace
from time import monotonic
import unittest
from unittest.mock import patch

from provider_outcome_evidence import DirectOutcomes, ROOT, plans, provider_evidence, tx
from check_direct_execution import takeover
from check_direct_generation import finalize
from direct_generation import advance_original
from shared import credit_ledger, direct_references
from shared import db, direct_inputs, direct_snapshot, direct_takes
from shared.errors import OperationError
from test_direct_media_adapters import adapter, intents
from test_direct_outputs import generated, response, HOSTS, URL, digest
from test_direct_story import state, build


EXPECTED_ERRORS = {
    'test_z_jpeg_requote_and_takeover_preserve_original': [],
    'test_z_jpeg_changed_after_quote_rejected_under_lock': [{
        'code':'direct_input_changed','phase':'input_validation',
        'injection_point':'test_z_jpeg_changed_after_quote_rejected_under_lock',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_z_mov_and_flac_recover_approved_wire_bytes': [],
    'test_poll_ignores_conflicting_nested_receipts_and_preserves_original': [{
        'code':'provider_task_pending', 'phase':'status',
        'injection_point':'test_poll_ignores_conflicting_nested_receipts_and_preserves_original',
        'min_count':3,'max_count':3,'expected_data':{'result_count':0}}],
    'test_executor_recovers_original_video_and_inputs_after_plan_edit': [],
    'test_completed_input_survives_parameter_edit_and_cold_collection': [],
    'test_cancel_after_upload_cannot_create_intent': [],
    'test_concurrent_freezes_submit_once_and_keep_winning_input': [],
    'test_historical_missing_input_is_explicit_and_never_uses_current_plan': [{
        'code':'invalid_input','phase':'input_validation',
        'injection_point':'test_historical_missing_input_is_explicit_and_never_uses_current_plan',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_unknown_never_reads_changed_input_or_resubmits': [{
        'code':'provider_submission_unknown','phase':'submission',
        'injection_point':'test_unknown_never_reads_changed_input_or_resubmits',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_lease_expiry_after_upload_cannot_create_intent': [{
        'code':'lease_lost','phase':'ownership',
        'injection_point':'test_lease_expiry_after_upload_cannot_create_intent',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference': [{
        'code':'invalid_input','phase':'input_validation',
        'injection_point':'test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_invalid_input_and_storage_failure_leave_no_paid_intent': [{
        'code':'invalid_input','phase':'input_validation',
        'injection_point':'test_invalid_input_and_storage_failure_leave_no_paid_intent',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}, {
        'code':'direct_input_read','phase':'input_validation',
        'injection_point':'test_invalid_input_and_storage_failure_leave_no_paid_intent',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}, {
        'code':'stored_file_missing','phase':'plan_upload',
        'injection_point':'test_invalid_input_and_storage_failure_leave_no_paid_intent',
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
}

TASK = 'owned-original-task'
COMPLETED = dict(id=TASK, status='succeeded', content=dict(video_url=URL))
ADVANCE = 'direct_generation.advance_original'


def history(calls, submits=1, polls=0, *, extra=()):
    return provider_evidence(calls=calls, submits=submits, polls=polls,
                             operations=[ADVANCE]*(calls-len(extra)) + list(extra))


def classify(error):
    if isinstance(error, db.LeaseLost):
        code, phase = 'lease_lost', 'ownership'
    elif isinstance(error, OperationError):
        code, phase = error.failure.code, error.failure.phase
    elif isinstance(error, ValueError):
        code, phase = 'invalid_input', 'input_validation'
    else:
        raise error
    return dict(error_code=code,error_phase=phase,side_effect_state='none',
                reason='controlled_input_boundary',data=dict(result_count=0))


class GenerationInputHistory(DirectOutcomes):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(db, 'tx', tx))
        self.enterContext(patch.object(direct_inputs, 'DATA', self.root))
        self.download = self.enterContext(patch('shared.direct_outputs.download', side_effect=AssertionError))
        schema = (ROOT / 'shared/schema.sql').read_text()
        with tx() as cur:
            cur.execute(next(s for s in schema.split(';') if 'CREATE TABLE IF NOT EXISTS assets (' in s))

    def edit(self):
        base = plans()[0]
        png = self.root/'ref.png'
        png.write_bytes(generated('png'))
        ref = self.store.put(png)
        self.source = self.store.local / self.store.key(ref)
        self.asset_id = db.ident()
        scope = direct_inputs.InputScope.from_parent(dict(owner_id=base.owner_id,id=base.conversation_id),
                                                     owner_id=base.owner_id,conversation_id=base.conversation_id)
        original = scope.asset(dict(id=self.asset_id, conversation_id=base.conversation_id,
                                    object_ref=ref,media_type='image/png'),kind='image')
        self.reference = asyncio.run(scope.async_load(original, max_bytes=1_316_572, store=self.store,
                                                       deadline=monotonic()+10))
        intent = next(i for i in intents('ark-image') if i.mode=='edit_image')
        e = self.bind_inputs([replace(base,route=adapter('ark-image').route,
                                    intent=replace(intent,reference_png=None),reference=self.reference)])
        with tx() as cur:
            cur.execute("""INSERT INTO assets(id,conversation_id,name,media_type,object_ref)
                           VALUES (%s,%s,'ref.png','image/png',%s)""",
                        (self.asset_id,e.conversation_id,db.encode(ref)))
        self.assertNotIn('base64', str(self.snapshot(e)))
        return e

    def advance(self, e, body=None, *, status=200, phase='submission', snapshot=None):
        source = self.snapshot(e) if snapshot is None else snapshot
        transport = self.transport(e,body,status)
        return self.call(ADVANCE,e,lambda:asyncio.run(advance_original(
            e,source,authority=lambda cur, current:(self.choice,e.approved.quote),
            registry=self.registry,transport=transport,store=self.store,root=self.root,
            deadline=monotonic()+15,allowed_hosts=HOSTS,transaction=tx,finalize=finalize)),
            phase=phase,failure=classify)

    def collect_video(self, e):
        raw = generated('mp4','864x496',frames=96)
        response(self.download,raw,'video/mp4')
        self.assertTrue(self.advance(e).receipt.can_publish)
        self.download.assert_awaited_once()
        self.assertEqual(self.download.await_args.args[0],URL)
        with tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(e.job_id,))
            ref = db.decode(cur.fetchone()['result'])['ref']
        self.assertEqual(ref,dict(size=len(raw),sha256=digest(raw)))
        self.assertEqual((self.store.local/self.store.key(ref)).read_bytes(), raw)
        self.assertEqual(self.read(e)['credit'],'settled')
        return ref

    @history(3, polls=1)
    def test_completed_input_survives_parameter_edit_and_cold_collection(self):
        e = self.fixture()
        self.advance(e,dict(id=TASK))
        saved = self.snapshot(e)
        first = self.advance(e,COMPLETED).attempt
        self.assertEqual(first.state,'completed')
        self.assertTrue(first.result_ref)
        with tx() as cur:
            e = takeover(cur,e)
        self.plans.clear()
        self.collect_video(e)
        self.assertEqual(self.snapshot(e),saved)
        wire = self.sent[e.job_id,e.request][1]
        original = self.original(e)
        self.assertEqual((wire['model'],wire['ratio'],wire['content'][0]['text']),
                         (original.route.upstream_id,'16:9',original.intent.prompt))

    @history(2)
    def test_unknown_never_reads_changed_input_or_resubmits(self):
        e = self.edit()
        result = self.advance(e,dict(error=dict(code='unknown')),status=503)
        self.assertEqual(result.attempt.state,'unknown')
        saved = self.snapshot(e)
        self.source.unlink()
        self.plans.clear()
        with patch.object(direct_inputs.InputScope,'async_load',side_effect=AssertionError) as load:
            self.assertEqual(self.advance(e).attempt.state,'unknown')
            load.assert_not_awaited()
        self.assertEqual(self.read(e)['credit'],'frozen')
        self.assertEqual(self.snapshot(e),saved)

    def after_fetch(self, action):
        real = direct_inputs.InputScope.async_load

        async def fetch(scope,*args,**kwargs):
            original = await real(scope,*args,**kwargs)
            await asyncio.to_thread(action)
            return original

        return patch.object(direct_inputs.InputScope,'async_load',fetch)

    @history(1, submits=0)
    def test_cancel_after_upload_cannot_create_intent(self):
        e = self.edit()

        def cancel():
            with tx() as cur:
                cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s',(e.job_id,))

        with self.after_fetch(cancel):
            self.assertEqual(self.advance(e).receipt.reason,'cancelled_before_send')
        self.assertFalse(list(self.root.glob('direct-input-*')))

    @history(1, submits=0)
    def test_lease_expiry_after_upload_cannot_create_intent(self):
        e = self.edit()

        def expire():
            with tx() as cur:
                cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(e.job_id,))

        with self.after_fetch(expire), self.assertRaises(db.LeaseLost):
            self.advance(e)
        self.assertFalse(list(self.root.glob('direct-input-*')))

    @history(2)
    def test_concurrent_freezes_submit_once_and_keep_winning_input(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context
        from threading import Barrier
        e = self.edit()
        original = self.original(e)
        other = replace(original,intent=replace(original.intent,prompt='other contender'))
        with self.assertRaises(ValueError):
            direct_snapshot.recover_one(direct_snapshot.encode([other]),target=e.target,
                                        expected_quote_digest=e.batch_digest)
        # Both workers can now load only the approved winner. Race at the
        # final read before the parent lock creates the unique SQL intent.
        barrier = Barrier(2,timeout=8)
        body = dict(data=[dict(url=URL,size=original.intent.resolution,output_format='jpeg')])
        with self.after_fetch(barrier.wait),ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(copy_context().run,self.advance,e,body) for _ in range(2)]
            results = [t.result(timeout=20) for t in tasks]
        self.assertTrue(any(r.attempt.state=='completed' for r in results))
        self.assertEqual(self.sent[e.job_id,e.request][1]['prompt'],original.intent.prompt)
        self.assertFalse(list(self.root.glob('direct-input-*')))

    @history(3)
    def test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference(self):
        e = self.edit()
        submitted = self.advance(e,dict(data=[dict(url=URL,size=self.original(e).intent.resolution,
                                                  output_format='jpeg')]))
        self.assertEqual(submitted.attempt.state,'completed')
        corrupt = self.snapshot(e)
        corrupt['profiles'][0]['intent']['prompt'] = 'changed after approval'
        with self.assertRaises(ValueError):
            self.advance(e,snapshot=corrupt)
        with tx() as cur:
            cur.execute('UPDATE assets SET is_deleted=1 WHERE id=%s',(self.asset_id,))
        self.assertEqual(self.read(e)['state'],'completed')
        self.assertEqual(self.snapshot(e)['plans'][0]['reference']['asset_id'],self.asset_id)
        raw = generated('mjpeg',self.original(e).intent.resolution)
        response(self.download,raw)
        with patch.object(direct_inputs.InputScope,'async_load',side_effect=AssertionError) as load:
            self.assertTrue(self.advance(e).receipt.can_publish)
            load.assert_not_awaited()
        self.assertEqual(self.source.read_bytes(),self.reference.data)
        self.assertEqual(self.read(e)['credit'],'settled')

    @history(2)
    def test_historical_missing_input_is_explicit_and_never_uses_current_plan(self):
        e = self.fixture()
        self.advance(e,dict(id=TASK))
        self.plans[0] = replace(self.plans[0],intent=replace(self.plans[0].intent,prompt='changed draft'))
        with self.assertRaises(ValueError):
            self.advance(e,snapshot={})
        self.assertEqual(self.read(e)['task_id'],TASK)
        self.assertEqual(self.read(e)['state'],'accepted')
        self.download.assert_not_awaited()

    @history(2,submits=0)
    def test_invalid_input_and_storage_failure_leave_no_paid_intent(self):
        e = self.edit()
        invalid = self.snapshot(e)
        invalid['plans'][0]['reference']['asset_id'] = db.ident()
        with self.assertRaises(ValueError):
            self.advance(e,snapshot=invalid)
        self.source.unlink()
        with self.assertRaises(OperationError) as failed:
            self.advance(e)
        self.assertEqual(failed.exception.failure.code,'direct_input_read')
        self.assertEqual(failed.exception.failure.side_effect_state,'none')
        self.assertFalse(list(self.root.glob('direct-input-*')))

    @history(5,polls=4)
    def test_poll_ignores_conflicting_nested_receipts_and_preserves_original(self):
        e = self.fixture()
        self.advance(e,dict(id=TASK))
        for status in ('succeeded','failed','cancelled'):
            result = self.advance(e,dict(id=TASK,task_id='foreign',status=status,
                                         content=dict(video_url=URL),usage=dict(total_tokens=123)),phase='status')
            self.assertEqual(result.attempt.state,'accepted')
            row = self.read(e)
            self.assertEqual(row['task_id'],TASK)
            self.assertNotIn('provider_reported', row['diagnostics'])
            self.assertNotIn(URL,str(row))
        self.assertEqual(self.advance(e,COMPLETED).attempt.state,'completed')

    @history(4,polls=1,extra=('direct_takes.apply',))
    def test_executor_recovers_original_video_and_inputs_after_plan_edit(self):
        data = state()
        story = build(data,'ark-video')
        e = self.bind_inputs(list(story.plans))
        self.advance(e,dict(id=TASK))
        with tx() as cur:
            e = takeover(cur,e)
        self.advance(e,COMPLETED)
        ref = self.collect_video(e)
        args = dict(shot_ids=[e.target],phase='batch',_generation_settings=data['generation_settings']['video'],
                    _direct_snapshot=self.snapshot(e),quote_digest=e.batch_digest,approval_id=e.approved.approval_id,
                    _direct_order='direct.'+e.approved.approval_id)
        job = dict(id=e.job_id,owner_id=e.owner_id,conversation_id=e.conversation_id,kind='run_generation',
                   run_id=data['run_id'],generation_domain='video',payload=db.encode(args))
        aid = direct_takes.asset_id(e.job_id,e.target)
        items = {e.target:dict(id=aid,name=f'{aid}-{e.target}.mp4',media_type='video/mp4',object_ref=ref)}
        previous = dict(version=1,take_id='s_v1',prompt='previous take')
        shot = data['video_shots'][0]
        shot.update(status='pending_repair',takes=[previous],active_take_index=0)
        original = shot['prompt']
        shot['prompt'] = 'different draft'
        with self.assertRaises(ValueError):
            direct_takes.apply(data,{},self.root,job,items)
        self.assertEqual(shot['takes'],[previous])
        shot['prompt'] = original
        updated, files = self.call('direct_takes.apply',e,lambda:direct_takes.apply(data,{},self.root,job,items))
        row = updated['video_shots'][0]
        self.assertEqual(row['takes'][0],previous)
        take = row['takes'][1]
        self.assertEqual((take['version'],take['prompt'],take['model']),(2,original,e.route.model))
        self.assertEqual(take['task_id'],e.request)
        self.assertEqual(files['runs/run/generated/s_v2.mp4'],ref)


    def seed_files(self, base, files):
        rows = []
        for path, mime in files:
            ref = self.store.put(path)
            rows.append((db.ident(), base.conversation_id, path.name, mime, db.encode(ref)))
        with tx() as cur:
            cur.execute("INSERT INTO accounts (id,username,password_hash) VALUES (%s,%s,'unused')",
                        (base.owner_id, base.owner_id))
            cur.execute("INSERT INTO conversations (id,owner_id,title,session_id) VALUES (%s,%s,'test',%s)",
                        (base.conversation_id, base.owner_id, base.conversation_id))
            credit_ledger.grant(cur, base.owner_id, 'grant', units=100_000, actor='test', evidence='fixture')
            cur.executemany("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)",
                            rows)
        return [r[0] for r in rows]

    def converted_edit(self):
        source = self.root / 'search-preview.jpg'
        raw = generated('mjpeg','320x480')
        source.write_bytes(raw)
        intent = next(i for i in intents('ark-image') if i.mode == 'edit_image')
        base = replace(plans()[0], route=adapter('ark-image').route, intent=replace(intent, reference_png=None))
        aid, = self.seed_files(base, [(source,'image/jpeg')])
        def prepare():
            return asyncio.run(direct_references.prepare_edit(
                base, aid, store=self.store, deadline=monotonic()+15))
        plan = prepare()
        self.reference = plan.reference
        identity = self.reference.identity()
        self.assertEqual(identity['asset_id'], aid)
        self.assertEqual(identity['original'], dict(sha256=digest(raw),size=len(raw),media_type='image/jpeg'))
        self.assertEqual(identity['media_type'], 'image/png')
        self.assertEqual(identity['sha256'], digest(self.reference.data))
        self.assertEqual(prepare().compile().quote, plan.compile().quote)
        e = self.bind_inputs([plan], order_key='converted')
        self.assertEqual(self.snapshot(e)['plans'][0]['reference'], identity)
        return e

    @history(1)
    def test_z_jpeg_requote_and_takeover_preserve_original(self):
        e = self.converted_edit()
        with tx() as cur:
            e = takeover(cur, e)
        self.plans.clear()
        result = self.advance(e, dict(data=[dict(url=URL, size=self.original(e).intent.resolution,
                                                  output_format='jpeg')]))
        self.assertEqual(result.attempt.state, 'completed')
        wire = self.sent[e.job_id,e.request][1]['image']
        self.assertEqual(wire,'data:image/png;base64,' + base64.b64encode(self.reference.data).decode())
        self.assertFalse(list(self.root.glob('direct-input-*')))

    @history(1, submits=0, extra=('direct_references.verify',))
    def test_z_jpeg_changed_after_quote_rejected_under_lock(self):
        e = self.converted_edit()
        refs = direct_snapshot.reference_identities(self.snapshot(e),expected_quote_digest=e.batch_digest)
        def verify():
            with tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s FOR UPDATE',
                            (e.conversation_id,e.owner_id))
                self.assertEqual(cur.fetchone()['id'],e.conversation_id)
                return direct_references.verify(cur,e.owner_id,e.conversation_id,refs)
        self.assertTrue(verify())
        with tx() as cur:
            cur.execute("UPDATE assets SET object_ref=JSON_SET(object_ref,'$.sha256',%s) "
                        "WHERE conversation_id=%s AND id=%s",
                        ('0'*64,e.conversation_id,refs[e.target]['asset_id']))
            self.assertEqual(cur.rowcount,1)
        with self.assertRaises(OperationError) as raised:
            self.call('direct_references.verify',e,verify,phase='input_validation',failure=classify)
        self.assertEqual(raised.exception.failure.code,'direct_input_changed')

    @history(1, submits=0, extra=('direct_snapshot.decode_one',))
    def test_z_mov_and_flac_recover_approved_wire_bytes(self):
        movie, sound = self.root/'clip.mov', self.root/'sound.flac'
        for path, source, codec in [(movie,'color=s=320x240:r=24:d=2','libx264'),
                                    (sound,'sine=frequency=440:sample_rate=44100:duration=2','flac')]:
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',source,'-threads','1',
                            '-c',codec,str(path)],check=True,timeout=10)
        api = adapter('happywan')
        intent = replace(next(intents('happywan')),mode='reference_to_video',enable_audio=True,duration_sec=2)
        base = replace(plans()[0],route=api.route,intent=intent)
        files = [(movie,'video/quicktime'), (sound,'audio/flac')]
        ids = self.seed_files(base, files)
        def load(refs=None):
            with tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s FOR UPDATE',
                            (base.conversation_id,base.owner_id))
                self.assertEqual(cur.fetchone()['id'],base.conversation_id)
                scope, bound = (direct_references.sources(cur,base.owner_id,base.conversation_id,ids) if refs is None
                                else direct_references.verify(cur,base.owner_id,base.conversation_id,refs))
            return tuple(asyncio.run(scope.async_load(bound[aid],store=self.store,max_bytes=4_000_000,
                                deadline=monotonic()+15,normalize=True,clip_route='happywan')) for aid in ids)
        self.reference = load()
        for clip, (path,mime) in zip(self.reference,files,strict=True):
            raw = path.read_bytes()
            self.assertEqual(clip.identity()['original'],dict(media_type=mime,sha256=digest(raw),size=len(raw)))
        e = self.bind_inputs([replace(base,reference=self.reference)],order_key='converted')
        snap = self.snapshot(e)
        refs = direct_snapshot.reference_identities(snap,expected_quote_digest=e.batch_digest)
        restored = self.call('direct_snapshot.decode_one',e,lambda:direct_snapshot.decode_one(
            snap,expected_quote_digest=e.batch_digest,target=e.target,reference=load(refs)))
        self.assertEqual(restored.compile().quote,e.approved.quote)
        request = api.prepare(intent,clips=tuple(clip.data for clip in restored.reference))
        media = json.loads(request.body)['input']['media']
        self.assertEqual([m['type'] for m in media],['reference_video','reference_audio'])
        for entry,clip,mime in zip(media,self.reference,['video/mp4','audio/wav'],strict=True):
            self.assertEqual(entry['url'],'data:'+mime+';base64,'+base64.b64encode(clip.data).decode())


if __name__ == '__main__':
    unittest.main(verbosity=2)
