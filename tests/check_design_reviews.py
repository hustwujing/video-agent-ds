"""Real SQL publication/click fences; no model or supplier requests."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
import os
import unittest
from todos_decision_evidence import decisions
from unittest.mock import patch

import check_v4_interactions as fixtures
from check_generation_scope import GenerationScope
from shared import db, design_reviews, generation_scope, interactions
from v6_research_hooks import OwnedRedis


class DesignReviews(OwnedRedis, unittest.TestCase):
    def setUp(self):
        fixtures.Interactions.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,XIAOBAI_REDIS_PREFIX='design-review:'+db.ident()+':',
                          XIAOBAI_QUEUE_OWNER_LIMIT='16')
    cleanup=fixtures.Interactions.cleanup
    job=fixtures.Interactions.job
    actor=fixtures.Interactions.actor
    decide=fixtures.Interactions.decide
    state=GenerationScope.state

    def plan(self, actor):
        state=self.state();manifest={}
        for index,item in enumerate(state['design_image_stage']):
            path='runs/scope_run/'+item['design_id']+'.png'
            item.update(status='completed',local_path=path)
            manifest[path]={'sha256':str(index+1)*64,'size':123}
        self.publish(actor,state,manifest)
        with db.tx() as cur:cur.execute("UPDATE conversations SET active_run='scope_run' WHERE id=%s",(actor[0],))
        return state,manifest

    def publish(self,actor,state,manifest):
        prepared=generation_scope.prepare(state,manifest)
        with db.tx() as cur:
            db.fence(cur,actor[0],actor[3])
            generation_scope.sync(cur,actor[0],prepared)
        return prepared

    def card(self,actor,targets=('image_a','image_b'),title='审看参考图'):
        spec={'gate_type':'design_review','media_modality':'image','selection_mode':'multi',
              'title':title,'run_id':'scope_run','options':[
                  {'id':target,'label':target,'ref_token':'design:'+target,'default_selected':True} for target in targets]}
        with db.tx() as cur:
            resolved=design_reviews.resolve(cur,actor[0],spec)
            return interactions.create(cur,actor[0],actor[2],actor[3],spec,workspace=db.fingerprint({}),resolved=resolved)

    def ready(self,actor):
        with db.tx() as cur:
            db.fence(cur,actor[0],actor[3])
            design_reviews.require_reviewed(cur,actor[0],'scope_run')

    @decisions(2,2,2,syncs=1)
    def test_default_check_and_partial_click_are_not_whole_run_consent(self):
        actor=self.actor();self.plan(actor);card=self.card(actor)
        self.assertNotIn('design_versions',card)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        self.decide(actor,card,selected_ids=['image_a'])
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        self.decide(actor,self.card(actor,('image_b',)),selected_ids=['image_b'])
        self.ready(actor)
        with db.tx() as cur:
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1',(actor[0],))
            self.assertIsNone(cur.fetchone())

    @decisions(3,4,2,syncs=1)
    def test_explicit_skip_is_distinct_from_decline_and_other_card_cannot_skip(self):
        actor=self.actor();self.plan(actor)
        self.decide(actor,self.card(actor),action='decline',selected_ids=[])
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        card=self.card(actor,title='重新审看参考图');request=db.ident()
        first=self.decide(actor,card,request,action='skip_review',selected_ids=[])
        self.assertEqual(first,self.decide(actor,card,request,action='skip_review',selected_ids=[]))
        self.ready(actor)
        other=fixtures.Interactions.create(self,actor)
        with self.assertRaisesRegex(ValueError,'只有设计图'):
            self.decide(actor,other,action='skip_review',selected_ids=[])

    @decisions(2,2,1,syncs=4)
    def test_new_input_or_output_rejects_old_card_and_unchanged_publish_keeps_consent(self):
        actor=self.actor();state,manifest=self.plan(actor);card=self.card(actor)
        state['design_image_stage'][0]['prompt']='changed'
        self.publish(actor,state,manifest)
        with self.assertRaisesRegex(ValueError,'换版'):self.decide(actor,card,selected_ids=['image_a','image_b'])
        self.decide(actor,self.card(actor),selected_ids=['image_a','image_b'])
        self.publish(actor,state,manifest);self.ready(actor)
        manifest['runs/scope_run/image_a.png']={'sha256':'c'*64,'size':123}
        self.publish(actor,state,manifest)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(1,1,1,syncs=4)
    def test_post_patch_preserves_bos_design_until_bytes_change(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from shared.objects import ObjectStore, digest

        actor = self.actor()
        state, manifest = self.plan(actor)
        name = 'runs/scope_run/image_a.png'
        with TemporaryDirectory() as folder:
            root = Path(folder) / 'director'
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(b'owned-design')
            storage = ObjectStore()
            storage.bucket = None
            storage.local = Path(folder) / 'objects'
            bos = {**digest(path), 'storage': 'bos', 'prefix': 'owned'}
            # Direct uploads and arbitrary fields cannot inherit the same reference.
            for extra in ({'object_id': db.ident()}, {'other': True}, {'size': 1}):
                self.assertEqual(storage._publication_ref(path, bos | extra), digest(path))
            manifest[name] = bos
            self.publish(actor, state, manifest)
            self.decide(actor, self.card(actor), selected_ids=['image_a', 'image_b'])
            state.update(plan_version=state['plan_version']+1, post_assembly={'subtitles': False})
            for bounds in ({}, {'max_changes': 1}):
                published = storage.snapshot(root, portable=True, previous=manifest, **bounds)
                self.assertEqual(published[name], bos)
                self.assertFalse(storage.local.exists())
            self.publish(actor, state, manifest | published)
            self.ready(actor)
            path.write_bytes(b'other-design')
            changed = storage.snapshot(root, portable=True, previous=manifest, max_changes=1)
            self.assertEqual(changed[name], digest(path))
            self.publish(actor, state, manifest | changed)
            with self.assertRaisesRegex(ValueError, '尚待'):
                self.ready(actor)

    @decisions(1,1,1,syncs=3)
    def test_disable_and_restore_does_not_revive_old_consent(self):
        actor=self.actor();state,manifest=self.plan(actor)
        self.decide(actor,self.card(actor),selected_ids=['image_a','image_b'])
        state['design_image_stage'][0]['enabled']=False
        self.publish(actor,state,manifest);self.ready(actor)
        state['design_image_stage'][0]['enabled']=True
        self.publish(actor,state,manifest)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(1,2,1,syncs=2)
    def test_publication_and_click_rollback_preserve_original_pending_state(self):
        actor=self.actor();state,manifest=self.plan(actor);card=self.card(actor)
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                interactions.respond(cur,actor[0],actor[1],card['id'],{'request_id':db.ident(),'revision':1,
                    'action':'select','selected_ids':['image_a','image_b']})
                raise RuntimeError('rollback')
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        state['design_image_stage']=[];state['video_shots']=[]
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                db.fence(cur,actor[0],actor[3])
                generation_scope.sync(cur,actor[0],generation_scope.prepare(state,manifest))
                raise RuntimeError('rollback')
        self.decide(actor,card,selected_ids=['image_a','image_b']);self.ready(actor)

    @decisions(2,3,0,syncs=1)
    def test_foreign_owner_old_revision_expired_card_and_lost_lease_rejected(self):
        actor=self.actor();self.plan(actor);card=self.card(actor)
        for changed in [(actor[0],db.ident(),*actor[2:])]:
            with self.assertRaises(ValueError):self.decide(changed,card,selected_ids=['image_a'])
        with self.assertRaises(ValueError):self.decide(actor,{**card,'revision':2},selected_ids=['image_a'])
        with self.assertRaises(db.LeaseLost):self.card((*actor[:3],db.ident()))
        with db.tx() as cur:cur.execute('UPDATE interaction_gates SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE gate_id=%s',(card['id'],))
        with self.assertRaisesRegex(ValueError,'过期'):self.decide(actor,card,selected_ids=['image_a'])

    @decisions(1,2,1,syncs=1)
    def test_concurrent_partial_clicks_only_confirm_winning_selection(self):
        actor=self.actor();self.plan(actor);card=self.card(actor);barrier=Barrier(2)
        def click(target):
            barrier.wait(timeout=10)
            try:self.decide(actor,card,selected_ids=[target]);return target
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:won=[item for item in pool.map(click,['image_a','image_b']) if item]
        self.assertEqual(len(won),1)
        with db.tx() as cur:
            self.assertEqual([row['target_id'] for row in design_reviews.pending(cur,actor[0],'scope_run')],
                             ['image_b' if won[0]=='image_a' else 'image_a'])

    @decisions(1,1,1,syncs=1)
    def test_inflight_image_blocks_even_when_previous_images_reviewed(self):
        actor=self.actor();self.plan(actor);self.decide(actor,self.card(actor),selected_ids=['image_a','image_b'])
        self.ready(actor)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET kind='run_generation',generation_domain='image',run_id='scope_run' "
                        'WHERE conversation_id=%s',(actor[0],))
        with self.assertRaisesRegex(ValueError,'仍在生成'):self.ready(actor)

    @decisions(0,0,0,syncs=2)
    def test_unarchived_images_remain_pending_and_cannot_use_forged_preview(self):
        actor=self.actor();state,_=self.plan(actor);self.publish(actor,state,{})
        with self.assertRaisesRegex(ValueError,'归档'):self.card(actor)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(0,0,0,syncs=1,conversions=2)
    def test_offline_rebuild_preserves_original_objects_and_does_not_invent_consent(self):
        import tempfile
        from pathlib import Path
        from shared import maintenance,workspace_projection,v4_schema
        from shared.objects import ObjectStore
        from scripts import convert_design_reviews as convert
        from scripts.convert_storyboard_settings import Converter
        actor=self.actor();state,manifest=self.plan(actor)
        root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='design-convert-')))
        store=ObjectStore();store.local=root/'objects'
        path=root/'run_state.json';path.write_text(db.encode(state))
        ref=store.put(path);manifest['runs/scope_run/run_state.json']=ref
        archive = {'schema_version':'video_agent.run_state/v1','run_id':'pre_v3',
                   'design_image_stage':deepcopy(state['design_image_stage'])}
        path.write_text(db.encode(archive))
        original = store.put(path)
        manifest['runs/pre_v3/run_state.json'] = original
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),actor[0]))
            workspace_projection.replace(cur,actor[0],manifest)
            cur.execute('DELETE FROM design_review_states WHERE conversation_id=%s',(actor[0],))
        reader=Converter(store=store,temporary_root=root)
        with maintenance.offline(test_database=True):convert.mark('building')
        with self.assertRaises(RuntimeError):v4_schema.require_ready()
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints()
            self.assertEqual(convert.run(reader),{'plans':1,'preserved_archives':1})
            self.assertEqual(convert.run(reader),{'plans':1,'preserved_archives':1})
            after=maintenance.data_fingerprints()
            self.assertEqual(before['conversations'],after['conversations'])
            self.assertEqual(before['conversation_workspace_files'],after['conversation_workspace_files'])
            convert.mark('ready')
        v4_schema.require_ready()
        self.assertEqual(reader.get(ref),state)
        self.assertEqual(reader.get(original),archive)
        with db.tx() as cur:
            cur.execute("SELECT 1 FROM design_review_states WHERE conversation_id=%s AND run_id='pre_v3' LIMIT 1",
                        (actor[0],))
            self.assertIsNone(cur.fetchone())
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(2,2,2,syncs=4)
    def test_new_generation_identity_requires_review_even_with_identical_bytes(self):
        actor=self.actor();state,manifest=self.plan(actor)
        self.decide(actor,self.card(actor),selected_ids=['image_a','image_b']);self.ready(actor)
        prepared=generation_scope.prepare(state,manifest);original_job=db.ident()
        with db.tx() as cur:
            db.fence(cur,actor[0],actor[3])
            generation_scope.sync(cur,actor[0],prepared,source_job_id=original_job,source_targets=['image_a'])
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        self.decide(actor,self.card(actor,('image_a',),title='审看本次重新生成'),selected_ids=['image_a'])
        # Replayed original publication and ordinary plan sync preserve consent.
        with db.tx() as cur:
            db.fence(cur,actor[0],actor[3])
            generation_scope.sync(cur,actor[0],prepared,source_job_id=original_job,source_targets=['image_a'])
        self.publish(actor,state,manifest);self.ready(actor)

    def paid_video(self, actor):
        from pathlib import Path
        from shared import (credit_ledger, direct_admission, direct_story, generation_settings,
                            media_queue, script_confirmation)
        from shared.media_routes import RouteChoice
        from test_direct_offers import make_offers

        cid, uid, _, lease = actor
        state, manifest = self.plan(actor)
        self.enterContext(patch.dict(os.environ, XIAOBAI_IMAGE_MODEL='seedream-5.0-pro',
            XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro', XIAOBAI_VIDEO_MODEL='sed2',
            XIAOBAI_VIDEO_ALLOWED_MODELS='sed2'))
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('SELECT DATABASE() AS name')
            self.assertEqual(cur.fetchone()['name'], self.name)
            schema = Path(__file__).resolve().parents[1] / 'shared' / 'credit_schema.sql'
            for statement in schema.read_text().split(';'):
                if statement.strip():
                    cur.execute(statement)
        with db.tx() as cur:
            state['generation_settings'] = generation_settings.resolve(cur, db.fence(cur, cid, lease))
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1', (cid,))
            original = cur.fetchone()
            media_queue.cancel_queued(cur, original)
            cur.execute("UPDATE media_jobs SET status='completed',phase='done' WHERE id=%s", (original['id'],))

        # A text-only shot still needs review of every completed design in the run.
        state.update(plan_version=2, resolution='480p')
        state['video_shots'][0].update(status='pending', duration_sec=4, enable_audio=False,
                                       generation_mode='文生视频', ref_images=[])
        prepared = self.publish(actor, state, manifest)
        offers = make_offers()
        offer = offers.resolve('video', 'sed2', 'ark')
        story = direct_story.build(state, manifest, None, run_id='scope_run', phase='smoke',
                                   shot_ids=['shot_01'], owner_id=uid, conversation_id=cid,
                                   route=offer.route, policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
        choice = RouteChoice(role='video', selection_revision=state['generation_settings']['video']['selection_revision'],
                             explicit=offer.route.ref)
        sale = direct_admission.Sale.from_plans(story.plans, offers.registry, choice)
        self.assertGreater(sale.batch.units, 0)
        with db.tx() as cur:
            db.fence(cur, cid, lease)
            script_confirmation.sync(cur, cid, script_confirmation.prepare(state))
            cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash,confirmation_gate_id=%s '
                        'WHERE conversation_id=%s AND run_id=%s', (db.ident(), cid, 'scope_run'))
            credit_ledger.grant(cur, uid, 'review', units=sale.batch.units, actor='fixture', evidence='review')
        return sale, prepared

    @decisions(2,2,2,syncs=3,submits=3,jobs=1)
    def test_real_media_submit_checks_review_before_consuming_paid_approval(self):
        from shared import credit_ledger, direct_admission
        from shared.credit_pricing import credit_units

        actor = self.actor()
        cid, uid, tid, lease = actor
        sale, prepared = self.paid_video(actor)
        self.decide(actor, self.card(actor), selected_ids=['image_a', 'image_b'])
        offer = direct_admission.request(cid, lease, tid, 'smoke', sale, valid_seconds=300)
        aid = offer['approval_id']
        amount = credit_units(offer['quote']['estimated_credits'])
        self.assertEqual(amount, sale.batch.units)
        from api.main import decide
        self.assertEqual(decide(cid, aid, 'approved', uid), {'status':'approved'})

        # An identical design from a new generation needs fresh review even if
        # the approved video inputs and the price stayed exactly the same.
        with db.tx() as cur:
            db.fence(cur, cid, lease)
            generation_scope.sync(cur, cid, prepared, source_job_id=db.ident(), source_targets=['image_a'])

        def submit():
            return direct_admission.enqueue(cid, lease, tid, aid, 'smoke', sale)

        with self.assertRaisesRegex(ValueError, '尚待'):
            submit()
        with db.tx() as cur:
            cur.execute('SELECT status,consumed_job_id FROM approvals WHERE id=%s', (aid,))
            self.assertEqual(cur.fetchone(), {'status':'approved', 'consumed_job_id':None})
            self.assertEqual(credit_ledger.balance(cur, uid), dict(available_units=amount, frozen_units=0, version=1))
            cur.execute('SELECT id FROM credit_orders WHERE approval_id=%s', (aid,))
            self.assertIsNone(cur.fetchone())
            cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND kind='run_generation' LIMIT 1", (cid,))
            self.assertIsNone(cur.fetchone())

        self.decide(actor, self.card(actor, ('image_a',), title='审看本次重新生成'), selected_ids=['image_a'])
        accepted = submit()
        self.assertEqual(accepted['status'], 'queued')
        self.assertEqual(accepted, submit())
        with db.tx() as cur:
            cur.execute('SELECT status,consumed_job_id FROM approvals WHERE id=%s', (aid,))
            self.assertEqual(cur.fetchone(), dict(status='consumed', consumed_job_id=accepted['job_id']))
            cur.execute('SELECT job_id FROM media_job_queue WHERE job_id=%s', (accepted['job_id'],))
            self.assertEqual(cur.fetchone(), dict(job_id=accepted['job_id']))
            cur.execute('SELECT pk_id FROM provider_attempts WHERE job_id=%s LIMIT 1', (accepted['job_id'],))
            self.assertIsNone(cur.fetchone())
            self.assertEqual(credit_ledger.balance(cur, uid), dict(available_units=0, frozen_units=amount, version=2))
            cur.execute('SELECT job_id,quote_digest,total_units FROM credit_orders WHERE approval_id=%s', (aid,))
            self.assertEqual(cur.fetchone(), dict(job_id=accepted['job_id'], quote_digest=sale.batch.quote_digest,
                                                  total_units=amount))
            cur.execute('SELECT kind,units FROM credit_transactions WHERE owner_id=%s ORDER BY id LIMIT 3', (uid,))
            self.assertEqual(list(cur.fetchall()), [dict(kind=kind, units=amount) for kind in ('grant', 'freeze')])

    def input(self,actor,text,request=None,source='user'):
        with db.tx() as cur:
            return db.enqueue(cur,actor[0],source+':'+(request or db.ident()),source,{'text':text})

    @decisions(1,0,0,syncs=1,inputs=2)
    def test_real_user_citation_only_confirms_selected_images_and_closes_matching_card(self):
        actor=self.actor();self.plan(actor);card=self.card(actor)
        tid=self.input(actor,'[引用素材：主角（image_a）]确认图片')
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        with db.tx() as cur:
            cur.execute('SELECT state,confirmation_turn_id FROM design_review_states WHERE conversation_id=%s '
                        "AND target_id='image_a'",(actor[0],))
            self.assertEqual(cur.fetchone(),{'state':'confirmed','confirmation_turn_id':tid})
            old=interactions._public(interactions._read(cur,actor[0],card['id']))
            self.assertEqual(old['status'],'answered')
            self.assertEqual(old['response']['selected_ids'],['image_a'])
        self.input(actor,'跳过验图，继续拍摄');self.ready(actor)

    @decisions(0,0,0,syncs=3,inputs=2)
    def test_old_user_request_cannot_confirm_regenerated_or_later_completed_image(self):
        actor=self.actor();state,manifest=self.plan(actor);request=db.ident()
        original=self.input(actor,'确认图片',request);self.ready(actor)
        manifest['runs/scope_run/image_a.png']={'sha256':'f'*64,'size':123}
        self.publish(actor,state,manifest)
        self.assertEqual(self.input(actor,'确认图片',request),original)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)
        second=self.actor()
        with db.tx() as cur:cur.execute("UPDATE conversations SET active_run='scope_run' WHERE id=%s",(second[0],))
        request=db.ident();self.input(second,'继续拍摄',request)
        self.plan(second);self.input(second,'继续拍摄',request)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(second)

    @decisions(0,0,0,syncs=1,inputs=3)
    def test_tool_result_quoted_instruction_and_revision_feedback_do_not_confirm(self):
        actor=self.actor();self.plan(actor)
        self.input(actor,'确认图片',source='media')
        for text in ('模型说：确认图片','图片可以，但第二张重画','[引用素材：未标编号]继续拍摄'):
            self.input(actor,text)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(0,0,0,syncs=1,inputs=1)
    def test_user_enqueue_rollback_and_admission_rejection_leave_reviews_pending(self):
        actor=self.actor();self.plan(actor)
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                db.enqueue(cur,actor[0],'user:'+db.ident(),'user',{'text':'确认图片'})
                raise RuntimeError('rollback')
        with patch('shared.admission.check',side_effect=ValueError('owned-admission-rejection')):
            with self.assertRaisesRegex(ValueError,'owned-admission'):
                self.input(actor,'确认图片')
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(0,0,0,syncs=3,inputs=1)
    def test_user_confirmation_uses_current_run_and_does_not_touch_other_owner(self):
        actor=self.actor();state,manifest=self.plan(actor)
        other=self.actor();self.plan(other)
        different=deepcopy(state);different['run_id']='other_run';self.publish(actor,different,manifest)
        self.input(actor,'确认图片');self.ready(actor)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(other)
        with db.tx() as cur:self.assertEqual(len(design_reviews.pending(cur,actor[0],'other_run')),2)

    @decisions(0,0,0,syncs=2,inputs=1)
    def test_new_publication_cannot_reuse_concurrent_earlier_input_consent(self):
        from threading import Event
        actor=self.actor();state,manifest=self.plan(actor)
        manifest['runs/scope_run/image_a.png']={'sha256':'e'*64,'size':123}
        entered=Event()
        def publish():
            entered.set();self.publish(actor,state,manifest)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db.tx() as cur:
                db.enqueue(cur,actor[0],'user:'+db.ident(),'user',{'text':'确认图片'})
                future=pool.submit(publish)
                self.assertTrue(entered.wait(5))
            future.result(timeout=15)
        with self.assertRaisesRegex(ValueError,'尚待'):self.ready(actor)

    @decisions(0,0,0,syncs=1,inputs=2)
    def test_non_confirmation_input_has_no_review_queries(self):
        actor=self.actor();self.plan(actor)
        with patch('shared.design_reviews.user_input',wraps=design_reviews.user_input) as observed:
            self.input(actor,'第二张要重新画')
            self.assertEqual(observed.call_count,1)
        class NoSQL:
            def execute(self,*args):raise AssertionError('ordinary message queried review tables')
        design_reviews.user_input(NoSQL(),actor[0],'scope_run',db.ident(),'第二张要重新画')


if __name__=='__main__':unittest.main()
