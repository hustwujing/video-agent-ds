"""Actual SQL scope publication and consent fencing, without cloud submissions."""
import asyncio
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import check_v4_discovery_queue as fixtures
sys.path.insert(0, str(fixtures.ROOT/'edit-worker'))
import direct_dispatch as dispatch
from shared import db, direct_execution, generation_scope
from shared.errors import OperationError
from v6_scope_dependency_hooks import scope_evidence, admission_evidence, release_evidence


from v6_research_hooks import OwnedRedis


class GenerationScope(OwnedRedis, unittest.TestCase):
    setUp = fixtures.DiscoveryQueue.setUp
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def state(self):
        from test_generation_settings import settings
        return {'schema_version':generation_scope.RUN_STATE_SCHEMA,'shooting_ruleset':generation_scope.SHOOTING_RULESET,
                'generation_settings':settings(),
                'run_id':'scope_run','plan_version':1,'aspect_ratio':'16:9','resolution':'720p',
                'design_image_stage':[{'design_id':'image_a','prompt':'blue room'},
                                      {'design_id':'image_b','prompt':'red room'}],
                'video_shots':[{'shot_id':'shot_01','shot_state':'generate','duration_sec':6,
                                'prompt':'walk','ref_images':[{'stage_ref':'design:image_a'}]}],
                'post_assembly':{},'script_doc':{'title':'walk','shots_outline':[]}}

    def context(self):
        jid=self.job('run_generation')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s',(jid,))
            return cur.fetchone()['conversation_id']

    def test_raw_binding_diagnostics_are_not_new_authored_input(self):
        state = self.state()
        shot = state['video_shots'][0]
        shot.update(raw_prompt='原始动作', raw_prompt_binding={'concrete_img_count': 0})
        frozen = generation_scope.freeze(generation_scope.prepare(state, {}), 'video', 'smoke', ['shot_01'])
        shot['raw_prompt_binding'] = {'concrete_img_count': 1, 'appended_guardrails': ['绑定说明']}
        self.assertTrue(generation_scope.matches(generation_scope.prepare(state, {}), frozen))
        shot['raw_prompt'] = '不同动作'
        self.assertFalse(generation_scope.matches(generation_scope.prepare(state, {}), frozen))
        shot['raw_prompt'] = '原始动作'
        shot['prompt'] = '不同的实际提交正文'
        self.assertFalse(generation_scope.matches(generation_scope.prepare(state, {}), frozen))

    def test_unrelated_domain_edits_preserve_scope_but_dependencies_invalidate(self):
        from shared import generation_scope as scope
        original=self.state()
        first=scope.prepare(original,{})
        frozen=scope.freeze(first,'video','smoke',['shot_01'])
        updated=deepcopy(original);updated['design_image_stage'][1]['prompt']='green room';updated['plan_version']=2
        second=scope.prepare(updated,{})
        self.assertTrue(scope.matches(second,frozen))
        updated['design_image_stage'][0]['prompt']='green room'
        self.assertFalse(scope.matches(scope.prepare(updated,{}),frozen))
        image=scope.freeze(first,'image','design',['image_a'])
        updated=deepcopy(original);updated['video_shots'][0]['duration_sec']=9
        self.assertTrue(scope.matches(scope.prepare(updated,{}),image))

    def test_empty_unknown_mixed_targets_and_cycles_fail_before_authorization(self):
        from shared import generation_scope as scope
        prepared=scope.prepare(self.state(),{})
        for domain,phase,ids in [('image','design',[]),('image','design',['missing']),
                                 ('video','smoke',['image_a']),('image','repair',['image_a','shot_01'])]:
            with self.subTest(ids=ids),self.assertRaises(ValueError):scope.freeze(prepared,domain,phase,ids)
        cyclic=self.state()
        cyclic['design_image_stage'][0]['ref_images']=[{'stage_ref':'design:image_b'}]
        cyclic['design_image_stage'][1]['ref_images']=[{'stage_ref':'design:image_a'}]
        with self.assertRaisesRegex(ValueError,'循环'):scope.prepare(cyclic,{})

    def test_same_batch_image_dependency_output_preserves_consent_but_external_change_does_not(self):
        from shared import generation_scope as scope
        state=self.state()
        state['design_image_stage'][1]['ref_images']=[{'stage_ref':'design:image_a'}]
        prepared=scope.prepare(state,{})
        batch=scope.freeze(prepared,'image','design',['image_a','image_b'])
        dependent=scope.freeze(prepared,'image','design',['image_b'])
        state['design_image_stage'][0].update(status='completed',result_url='https://example.org/a.png')
        self.assertTrue(scope.matches(scope.prepare(state,{}),batch))
        self.assertFalse(scope.matches(scope.prepare(state,{}),dependent))
        state['design_image_stage'][0]['prompt']='unapproved new input'
        self.assertFalse(scope.matches(scope.prepare(state,{}),batch))

    def test_explicit_dependency_ids_are_authoritative_even_without_reference_image(self):
        from shared import generation_scope as scope
        state=self.state();state['video_shots'][0]['ref_images']=[]
        state['video_shots'][0]['depends_on_design_ids']=['image_b']
        frozen=scope.freeze(scope.prepare(state,{}),'video','smoke',['shot_01'])
        state['design_image_stage'][1]['prompt']='changed explicit dependency'
        self.assertFalse(scope.matches(scope.prepare(state,{}),frozen))
        state['video_shots'][0]['depends_on_design_ids']=['missing']
        with self.assertRaisesRegex(ValueError,'缺少'):scope.prepare(state,{})

    @scope_evidence()
    def test_per_target_invalidation_preserves_original_approval_history(self):
        from shared import generation_scope as scope
        cid=self.context();first=scope.prepare(self.state(),{})
        frozen=scope.freeze(first,'image','design',['image_b'])
        aid=db.ident()
        with db.tx() as cur:
            scope.sync(cur,cid,first)
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope) "
                        "VALUES(%s,%s,'scope_run','design',%s,'owned scope',%s)",(aid,cid,aid,db.encode(frozen)))
        updated=self.state();updated['design_image_stage'][0]['prompt']='other input'
        with db.tx() as cur:
            scope.sync(cur,cid,scope.prepare(updated,{}))
            self.assertTrue(scope.require_current(cur,cid,'scope_run',frozen))
            cur.execute('SELECT status FROM approvals WHERE id=%s',(aid,));self.assertEqual(cur.fetchone()['status'],'pending')
        from fastapi.testclient import TestClient
        from api.main import app
        from api.auth import COOKIE
        from shared.accounts import create_session
        token=db.ident()
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM conversations WHERE id=%s',(cid,))
            create_session(cur,cur.fetchone()['owner_id'],token)
        client=TestClient(app);client.cookies.set(COOKIE,token)
        def post(url):
            import time
            deadline=time.monotonic()+5
            while True:
                response=client.post(url)
                if response.status_code!=503 or time.monotonic()>=deadline:return response
                time.sleep(.25)
        url=f'/api/conversations/{cid}/approvals/{aid}/approved'
        self.assertEqual(post(url).status_code,200)
        self.assertEqual(post(url).status_code,200)
        with db.tx() as cur:
            cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND source='approval' ORDER BY sequence_id LIMIT 3",(cid,))
            self.assertEqual(len(cur.fetchall()),1)
        updated['design_image_stage'][1]['prompt']='actual changed input'
        with db.tx() as cur:
            scope.sync(cur,cid,scope.prepare(updated,{}))
            cur.execute('SELECT status,scope,is_deleted FROM approvals WHERE id=%s',(aid,));row=cur.fetchone()
            self.assertEqual((row['status'],row['is_deleted']),('invalidated',0))
            self.assertEqual(db.decode(row['scope']),frozen)
            with self.assertRaises(ValueError):scope.require_current(cur,cid,'scope_run',frozen)
        self.assertEqual(post(url).status_code,409)
        # Even an injected stale pending card must not bypass the HTTP scope gate.
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET status='pending' WHERE id=%s",(aid,))
        response=post(url)
        self.assertEqual(response.status_code,409)
        self.assertIn('方案已变化',response.text)
        with db.tx() as cur:
            cur.execute('SELECT status FROM approvals WHERE id=%s',(aid,))
            self.assertEqual(cur.fetchone()['status'],'pending')

    def test_full_revision_invalidates_unconsumed_confirmations_atomically(self):
        from shared import materials
        from check_material_refs import descriptor
        cid=self.context();prepared=generation_scope.prepare(self.state(),{})
        frozen=generation_scope.freeze(prepared,'image','design',['image_a'])
        ids={status:db.ident() for status in ('pending','approved','consumed')}
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1'}):
            with db.tx() as cur:
                cur.execute('SELECT owner_id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                owner=cur.fetchone()['owner_id']
                generation_scope.sync(cur,cid,prepared)
                revision=materials.lock_state(cur)+1
                item=materials.publish_item(descriptor('revision_'+db.ident(),'revision fixture'),owner,
                                            cur=cur,revision=revision)
                materials.record_release(cur,revision)
                cur.execute('SELECT id FROM material_items WHERE item_key=%s',(item['id'],))
                item_id=cur.fetchone()['id']
                for status,aid in ids.items():
                    cur.execute('INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) '
                                "VALUES(%s,%s,'scope_run','design',%s,'owned consent',%s,%s)",
                                (aid,cid,aid,db.encode(frozen),status))
                    materials.pin_current(cur,cid,'approval',aid,item_id)
            with self.assertRaisesRegex(RuntimeError,'rollback revision'),db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                generation_scope.sync(cur,cid,prepared,invalidate_all=True)
                raise RuntimeError('rollback revision')
            with db.tx() as cur:
                cur.execute('SELECT id,status FROM approvals WHERE conversation_id=%s ORDER BY id',(cid,))
                self.assertEqual({row['id']:row['status'] for row in cur.fetchall()},
                                 {aid:status for status,aid in ids.items()})
                cur.execute('SELECT active_count FROM material_version_usage WHERE item_id=%s',(item_id,))
                self.assertEqual(cur.fetchone()['active_count'],3)
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                generation_scope.sync(cur,cid,prepared,invalidate_all=True)
            with db.tx() as cur:
                cur.execute('SELECT id,status,scope FROM approvals WHERE conversation_id=%s ORDER BY id',(cid,))
                rows=cur.fetchall()
                self.assertEqual({r['id']:r['status'] for r in rows},
                                 {aid:'consumed' if status=='consumed' else 'invalidated' for status,aid in ids.items()})
                self.assertTrue(all(db.decode(r['scope'])==frozen for r in rows))
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s',(item_id,))
                self.assertEqual(cur.fetchone(),{'active_count':1,'retained_count':1})
                cur.execute("SELECT task_id,active FROM material_task_refs WHERE conversation_id=%s AND ref_type='approval'",(cid,))
                self.assertEqual({r['task_id']:r['active'] for r in cur.fetchall()},
                                 {aid:int(status=='consumed') for status,aid in ids.items()})
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='approval.invalidated'",(cid,))
                self.assertEqual({db.decode(r['payload'])['id'] for r in cur.fetchall()},
                                 {ids['pending'],ids['approved']})

    def test_progress_and_revision_do_not_change_target_content_identity(self):
        from shared import generation_scope as scope
        first=self.state();frozen=scope.freeze(scope.prepare(first,{}),'image','design',['image_a'])
        changed=deepcopy(first);changed['plan_version']=8
        changed['design_image_stage'][0].update(status='completed',result_url='https://example.org/done.png',
                                               takes=[{'version':1,'task_id':'original'}],active_task_id='original')
        self.assertTrue(scope.matches(scope.prepare(changed,{}),frozen))
        video=scope.freeze(scope.prepare(first,{}),'video','smoke',['shot_01'])
        self.assertFalse(scope.matches(scope.prepare(changed,{}),video))
        # Approval may read portable metadata; workers restore the same exact
        # material in different task views. Cache addresses are not new content.
        from shared import library_paths
        from shared.objects import REPOSITORY, WORKSPACE, rewrite
        from shared.settings import ROOT
        portable=self.state()
        portable['video_shots'][0]['source_clip_local']=REPOSITORY+'/templates/blueprints/owned/source.mp4'
        portable['video_shots'][0]['ref_images']=[{'local_path':REPOSITORY+'/templates/characters/owned/front.png'}]
        portable['video_shots'][0]['prompt']='Use '+WORKSPACE+'/uploads/ref.png'
        manifest={'uploads/ref.png':{'sha256':'a'*64,'size':12}}
        frozen=scope.freeze(scope.prepare(portable,manifest),'video','smoke',['shot_01'])
        cid=self.context()
        with db.tx() as cur:scope.sync(cur,cid,scope.prepare(portable,manifest))
        with tempfile.TemporaryDirectory() as folder:
            for name in ('director','worker-a','worker-b'):
                root=Path(folder)/name;view=root/'materials';view.mkdir(parents=True)
                with library_paths.bound(view):
                    restored=json.loads(rewrite(json.dumps(portable),WORKSPACE,str(root),REPOSITORY,str(ROOT)))
                    actual=scope.prepare(restored,manifest,root)
                    self.assertTrue(scope.matches(actual,frozen))
                    with db.tx() as cur:self.assertTrue(scope.require_current(cur,cid,'scope_run',frozen))
                    restored['video_shots'][0]['ref_images'][0]['local_path']=str(view/'characters/owned/other.png')
                    self.assertFalse(scope.matches(scope.prepare(restored,manifest,root),frozen))
                    changed_manifest={'uploads/ref.png':{'sha256':'b'*64,'size':12}}
                    # Exact workspace input bytes still invalidate consent.
                    restored['video_shots'][0]['ref_images']=deepcopy(portable['video_shots'][0]['ref_images'])
                    restored['video_shots'][0]['ref_images'].append({'local_path':str(root/'uploads/ref.png')})
                    with_ref=scope.freeze(scope.prepare(restored,manifest,root),'video','smoke',['shot_01'])
                    self.assertFalse(scope.matches(scope.prepare(restored,changed_manifest,root),with_ref))

    def approval_context(self, domain='image', *, pair=False):
        import check_v4_interactions
        from shared import credit_ledger, direct_admission, direct_story, generation_settings, media_queue
        from shared.credit_pricing import CreditPolicy
        from shared.media_reconciliation import direct_reader
        from shared.media_routes import RouteAccess, RouteChoice, RouteRegistry
        from test_direct_media_adapters import adapter
        from test_direct_story import state as plan
        from v6_provider_deletion_hooks import DIRECT_SCHEMA

        if not hasattr(self, 'sales'):
            self.sales, self.states = {}, {}
            self.enterContext(patch.dict(os.environ, XIAOBAI_IMAGE_MODEL='seedream-5.0-pro',
                XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro', XIAOBAI_VIDEO_MODEL='paiwo-v7',
                XIAOBAI_VIDEO_ALLOWED_MODELS='paiwo-v7'))
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('SELECT DATABASE() AS db')
                self.assertEqual(cur.fetchone()['db'], self.name)
                for filename in DIRECT_SCHEMA:
                    for statement in (fixtures.ROOT / filename).read_text().split(';'):
                        if statement.strip():
                            cur.execute(statement)
        actor = check_v4_interactions.Interactions.actor(self)
        cid, uid, _, _ = actor
        phase = 'design' if domain == 'image' else 'batch' if pair else 'smoke'
        names = ['image_a'] if domain == 'image' else ['shot_01','shot_02'] if pair else ['shot_01']
        route = adapter('ark-image' if domain == 'image' else 'pixverse-v7').route
        registry = RouteRegistry(adapters=(route.adapter,),routes=(route,),limit=1,
            access=(RouteAccess(route,'probe',True,True,True),),reconcilers=(direct_reader(route),))
        state = plan(video='paiwo-v7')
        with db.tx() as cur:
            settings = generation_settings.resolve(cur,dict(id=cid,owner_id=uid))
        state.update(run_id='scope_run',plan_version=1,generation_settings=settings,
                     script_doc={'title':'walk','shots_outline':[]})
        state['design_image_stage'][0]['design_id']='image_a'
        state['design_image_stage'].append(dict(deepcopy(state['design_image_stage'][0]),design_id='image_b'))
        shot = state['video_shots'][0]
        shot.pop('adapter_routes')
        shot.update(shot_id='shot_01',duration_sec=3)
        if pair:
            state['video_shots'].append(dict(deepcopy(shot),shot_id='shot_02'))
        policy = CreditPolicy(unit_weight=1,reference_weight=0,minimum=0)
        story = direct_story.build(state, {}, fixtures.ROOT, run_id='scope_run', phase=phase, shot_ids=names,
            owner_id=uid,conversation_id=cid,route=route,policy_for=lambda intent,reference_images: policy,ttl_seconds=120)
        choice = RouteChoice(role=domain,selection_revision=settings[domain]['selection_revision'],explicit=route.ref)
        sale = direct_admission.Sale.from_plans(story.plans,registry,choice)
        self.sales[cid], self.states[cid] = sale, state
        aid = db.ident()
        prepared = generation_scope.prepare(state,{})
        with db.tx() as cur:
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1',(cid,))
            old=cur.fetchone();media_queue.cancel_queued(cur,old)
            cur.execute("UPDATE media_jobs SET status='completed',phase='done' WHERE id=%s",(old['id'],))
            generation_scope.sync(cur,cid,prepared)
            if pair:
                from shared import script_confirmation
                script_confirmation.sync(cur,cid,script_confirmation.prepare(state))
                cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s',(cid,))
            credit_ledger.grant(cur,uid,'fixture',units=100_000,actor='fixture',evidence='owned_scope')
            frozen = dict(story.frozen,**sale.batch.scope(),direct_plan_version=1,
                          direct_expires_us=credit_ledger._clock(cur)+300_000_000)
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) "
                        "VALUES(%s,%s,'scope_run',%s,%s,'explicit fixture consent',%s,'approved')",
                        (aid,cid,phase,aid,db.encode(frozen)))
        return actor,dict(phase=phase,shot_ids=names,approval_id=aid)

    def submit(self,actor,args):
        from shared import media
        return media.submit(actor[0],actor[3],actor[2],'run_generation','scope_run',args,direct=self.sales[actor[0]])

    @scope_evidence(concurrent=True)
    def test_image_before_script_consent_and_duplicate_concurrent_submit_consumes_once(self):
        actor,args=self.approval_context();barrier=Barrier(2)
        def submit():barrier.wait(timeout=10);return self.submit(actor,args)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(submit) for _ in range(2)]
            rows=[future.result(timeout=20) for future in futures]
        self.assertEqual(rows[0],rows[1])
        with db.tx() as cur:
            cur.execute('SELECT status,consumed_job_id FROM approvals WHERE id=%s',(args['approval_id'],))
            self.assertEqual(cur.fetchone(),{'status':'consumed','consumed_job_id':rows[0]['job_id']})
            cur.execute('SELECT admission_category FROM media_jobs WHERE id=%s',(rows[0]['job_id'],))
            self.assertEqual(cur.fetchone()['admission_category'],'image_generation')

    @admission_evidence('submit', 'submit', jobs=0)
    def test_video_requires_script_consent_and_bad_scope_never_consumes(self):
        actor,args=self.approval_context('video')
        with self.assertRaises(OperationError) as mismatch:
            self.submit(actor,{**args,'shot_ids':['image_a']})
        self.assertEqual(mismatch.exception.failure.code,'generation_reconfirmation_required')
        with self.assertRaisesRegex(ValueError,'剧本'):
            self.submit(actor,args)
        with db.tx() as cur:
            cur.execute('SELECT status,consumed_job_id FROM approvals WHERE id=%s',(args['approval_id'],))
            self.assertEqual(cur.fetchone(),{'status':'approved','consumed_job_id':None})

    @admission_evidence('submit', 'submit', 'submit', jobs=2)
    def test_full_image_queue_rolls_back_consumption_then_accepts_after_release(self):
        from shared import admission, credit_ledger, media
        first,first_args=self.approval_context();second,args=self.approval_context()
        with patch.dict(os.environ,{'XIAOBAI_QUEUE_IMAGE_GENERATION_LIMIT':'1'}):
            original=self.submit(first,first_args)
            with self.assertRaises(admission.Overloaded):self.submit(second,args)
            with db.tx() as cur:
                cur.execute('SELECT status,consumed_job_id FROM approvals WHERE id=%s',(args['approval_id'],))
                self.assertEqual(cur.fetchone(),{'status':'approved','consumed_job_id':None})
                self.assertEqual(credit_ledger.balance(cur,second[1])['frozen_units'],0)
                self.assertEqual(media.cancel(cur,first[0],original['job_id']),'cancelled')
                self.assertEqual(credit_ledger.balance(cur,first[1])['frozen_units'],0)
            self.assertEqual(self.submit(second,args)['status'],'queued')

    @admission_evidence('submit', '_authority', '_authority', '_authority', jobs=1)
    def test_private_execution_projection_ignores_forged_json_and_survives_progress(self):
        from shared import media
        actor,args = self.approval_context()
        state = self.states[actor[0]]
        state['generation_auth'] = {'scope':'batch','approved_shot_ids':['foreign']}
        state['generation_execution'] = {'domain':'video','shot_ids':['foreign']}
        submitted = self.submit(actor,args)
        job = media.claim('image_generation',admission=True)
        self.assertEqual(job['id'],submitted['job_id'])
        payload = db.decode(job['payload'])
        batch = dispatch._batch(job,payload)
        self.assertEqual((batch.domain,batch.targets),('image',('image_a',)))
        self.assertNotIn('foreign',str(payload))
        original = dispatch._execution(job,payload,batch,'image_a')

        def verify():
            with db.tx() as cur:
                generation_scope.sync(cur,actor[0],generation_scope.prepare(state,{}))
            with db.tx() as cur:
                choice,quote = dispatch._authority(cur,original,frozen=payload['_generation_settings'])
                self.assertEqual((choice.explicit,quote),(batch.route.ref,batch.quotes[0]))
        verify()
        state['design_image_stage'][0].update(status='running',active_task_model='provider-model',node_id='original')
        verify()
        state['design_image_stage'][0]['prompt']='new unapproved input'
        with self.assertRaisesRegex(ValueError,'生成内容'):
            verify()

    @release_evidence
    def test_batch_material_release_is_scoped_idempotent_and_transactional(self):
        from shared import materials
        from check_material_refs import descriptor
        cid=self.context();other=self.context();a,b,c=(db.ident() for _ in range(3))
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1'}):
            with db.tx() as cur:
                cur.execute('SELECT owner_id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                owner=cur.fetchone()['owner_id']
                revision=materials.lock_state(cur)+1
                created=materials.publish_item(descriptor('scope_'+db.ident(),'scope fixture'),owner,cur=cur,revision=revision)
                materials.record_release(cur,revision)
                cur.execute('SELECT id FROM material_items WHERE item_key=%s',(created['id'],))
                item=cur.fetchone()['id']
                for conversation,approval in ((cid,a),(cid,b),(other,c)):
                    materials.pin_current(cur,conversation,'approval',approval,item)
            with self.assertRaisesRegex(RuntimeError,'owned rollback'),db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                materials.release_approvals(cur,cid,[a,b,c])
                raise RuntimeError('owned rollback')
            with db.tx() as cur:
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s',(item,))
                self.assertEqual(cur.fetchone(),{'active_count':3,'retained_count':2})
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                materials.release_approvals(cur,cid,[a,b,c])
                materials.release_approvals(cur,cid,[a,b,c])
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s',(item,))
                self.assertEqual(cur.fetchone(),{'active_count':1,'retained_count':2})
                cur.execute('SELECT task_id,active,is_deleted FROM material_task_refs WHERE item_id=%s ORDER BY task_id',(item,))
                rows={row['task_id']:(row['active'],row['is_deleted']) for row in cur.fetchall()}
                self.assertEqual(rows,{a:(0,0),b:(0,0),c:(1,0)})

    @admission_evidence('submit', 'intent', 'observe', 'intent', 'observe', 'intent', 'intent', jobs=1)
    def test_provider_original_receipt_survives_scope_change_and_forbids_new_paid_target(self):
        from shared import media
        from shared.direct_media import DirectMediaAdapter, Response
        from test_direct_media_adapters import fake
        actor,args = self.approval_context('video',pair=True)
        submitted = self.submit(actor,args)
        job = media.claim('generation',admission=True)
        self.assertEqual(job['id'],submitted['job_id'])
        payload = db.decode(job['payload'])
        batch = dispatch._batch(job,payload)
        first,second = [dispatch._execution(job,payload,batch,t) for t in batch.targets]
        sale = self.sales[actor[0]]

        def authorize(cur, execution):
            choice, quote = dispatch._authority(cur,execution,frozen=payload['_generation_settings'])
            return sale.registry.authorize_submission(choice,approved=execution.approved,
                scope_digest=quote.scope_digest,quote_digest=quote.quote_digest, video_policy_key=quote.video_policy_key)

        self.transport = fake({})
        self.transport.send.side_effect = [Response(200,json.dumps(dict(ErrCode=0,Resp=row)).encode())
                                           for row in (dict(video_id=123),dict(id=123,status=5))]
        with db.tx() as cur:
            fresh = direct_execution.intent(cur,first,authorize=authorize)
        self.assertTrue(fresh.fresh)
        adapter = DirectMediaAdapter(first.route,fresh.scope)
        state = self.states[actor[0]]
        from shared.direct_story import _video
        shot = state['video_shots'][0]
        intent = _video(state,shot,shot['prompt'])
        result = asyncio.run(adapter.submit(intent,self.transport))
        self.assertEqual(result.state,'accepted')
        with db.tx() as cur:
            direct_execution.observe(cur,first,result)
            shot['prompt'] = 'changed input'
            generation_scope.sync(cur,actor[0],generation_scope.prepare(state,{}))
        with patch.dict(os.environ, XIAOBAI_GENERATION_SCOPE_TARGET_LIMIT='1'):
            with self.assertRaises(ValueError):
                generation_scope.prepare(state,{})
            self.assertEqual(len(generation_scope.prepare(state,{},retained=True)['targets']['video']),2)
            with db.tx() as cur:
                prior = direct_execution.intent(cur,first,authorize=authorize,recovery_only=True)
            self.assertFalse(prior.fresh)
            result = asyncio.run(adapter.query(prior.accepted,self.transport,prompt=intent.prompt))
            self.assertEqual(result.state,'pending')
            with db.tx() as cur:
                direct_execution.observe(cur,first,result)
        with self.assertRaisesRegex(ValueError,'生成内容'), db.tx() as cur:
            direct_execution.intent(cur,second,authorize=authorize)
        with self.assertRaises(OperationError) as refused, db.tx() as cur:
            direct_execution.intent(cur,second,authorize=authorize,recovery_only=True)
        self.assertEqual(refused.exception.failure.code,'direct_identity_conflict')
        self.assertEqual(self.transport.send.await_count,2)


if __name__=='__main__':unittest.main(verbosity=2)
