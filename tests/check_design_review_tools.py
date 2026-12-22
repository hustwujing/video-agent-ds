"""DSH card, actual frozen HTTP preview and user response API; owned resources."""
import os
from unittest.mock import patch

from todos_adoption_evidence import adoption

import check_catalog_selection_tools as fixture
import check_v4_preview_tools as preview
import check_real_machine_expansion as lab
from check_generation_scope import GenerationScope
from shared import db, design_reviews, generation_scope, interactions, library_paths
from shared.workspace import read_state
from v6_research_hooks import OwnedRedis


class DesignReviewTools(OwnedRedis,lab.RealMySQL):
    setUpClass=classmethod(fixture.CatalogSelectionTools.setUpClass.__func__)
    tearDownClass=classmethod(fixture.CatalogSelectionTools.tearDownClass.__func__)
    setUp=fixture.CatalogSelectionTools.setUp
    tool=fixture.CatalogSelectionTools.tool
    verify_bytes=preview.PreviewTools.check_preview_bytes

    def prepared(self):
        state=GenerationScope.state(self);state['run_id']=self.run
        ref=self.store.put(self.art)
        state['design_image_stage'][0].update(status='completed',local_path='runs/'+self.run+'/design.png')
        with db.tx() as cur:
            db.fence(cur,self.cid,self.lease)
            generation_scope.sync(cur,self.cid,generation_scope.prepare(state,{'runs/'+self.run+'/design.png':ref}))
        return state

    def card(self):
        tool=self.tool(db.ident())
        with patch.object(tool,'cli',side_effect=AssertionError('SQL original image must not invoke CLI')):
            return tool.call('ask_user',{'gate_type':'design_review','media_modality':'image','selection_mode':'multi',
                'run_id':self.run,'title':'审看参考图','options':[{'id':'a','label':'参考图','ref_token':'design:image_a'}]})

    @adoption('ask_user', decisions=0)
    def test_actual_tool_and_http_preview_return_exact_original_bytes(self):
        self.prepared();original=self.art.read_bytes();card=self.card()
        self.assertNotIn('design_versions',card)
        self.art.write_bytes(b'changed')
        self.verify_bytes(card,original)
        with db.tx() as cur:
            with self.assertRaisesRegex(ValueError,'尚待'):design_reviews.require_reviewed(cur,self.cid,self.run)

    @adoption('ask_user', decisions=1)
    def test_actual_response_api_accepts_only_owned_exact_skip_and_replays_request(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.interactions import router
        self.prepared();card=self.card()
        app=FastAPI();app.include_router(router);app.dependency_overrides[owner]=lambda:self.uid
        path='/api/conversations/'+self.cid+'/interactions/'+card['id']+'/responses'
        body={'request_id':db.ident(),'revision':card['revision'],'action':'skip_review'}
        with TestClient(app) as client:
            app.dependency_overrides[owner]=lambda:db.ident()
            self.assertEqual(client.post(path,json=body).status_code,404)
            app.dependency_overrides[owner]=lambda:self.uid
            response=client.post(path,json=body)
            self.assertEqual(response.status_code,202,response.text)
            self.assertEqual(client.post(path,json=body).json(),response.json())
        with db.tx() as cur:
            design_reviews.require_reviewed(cur,self.cid,self.run)
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())

    @adoption('plan_init plan_patch ask_user request_approval ask_user request_approval', decisions=2, approvals=1)
    def test_actual_approval_tool_blocks_until_user_reviews_and_keeps_fee_separate(self):
        from shared import direct_channel, script_confirmation, workspace_projection
        from test_direct_offers import make_offers
        self.enterContext(patch.dict(os.environ, XIAOBAI_IMAGE_MODEL='seedream-5.0-pro',
            XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro', XIAOBAI_VIDEO_MODEL='sed2',
            XIAOBAI_VIDEO_ALLOWED_MODELS='sed2'))
        self.enterContext(patch.object(direct_channel, 'current', return_value=make_offers()))
        with library_paths.bound(self.templates):
            tool=self.tool('compiled-review-plan')
            created=tool.call('plan_init',{'blueprint':'free_create','topic':'窗前',
                'resolution':'480p','aspect_ratio':'16:9','enable_audio':False,
                'script_shots':[{'prompt':'窗前的人抬头。','dialogue':'','dialogue_mode':'none',
                                 'duration_sec':4,'enable_audio':False}]})
            rid=created.get('run_id') or created['view']['run_id']
            tool.call('plan_patch',{'run_id':rid,'stage':'add_ref_image',
                'payload':{'title':'窗边花瓶','prompt':'blue vase'}})
            state=read_state(tool.root,rid)
            target=state['design_image_stage'][-1]['design_id']
            path='runs/'+rid+'/owned-design.png'
            (tool.root/path).write_bytes(self.art.read_bytes())
            state['design_image_stage'][-1].update(status='completed',local_path=str(tool.root/path))
            (tool.root/'runs'/rid/'run_state.json').write_text(db.encode(state))
            manifest=self.store.snapshot(tool.root,portable=True)
            with db.tx() as cur:
                db.fence(cur,self.cid,self.lease)
                cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),self.cid))
                workspace_projection.replace(cur,self.cid,manifest)
                generation_scope.sync(cur,self.cid,generation_scope.prepare(state,manifest,tool.root))
                script_confirmation.sync(cur,self.cid,script_confirmation.prepare(state))
            script=self.tool('script-card').call('ask_user',{'gate_type':'script_confirm','media_modality':'script',
                'selection_mode':'confirm','run_id':rid,'title':'确认剧本','options':[]})
            with db.tx() as cur:
                interactions.respond(cur,self.cid,self.uid,script['id'],{'request_id':db.ident(),
                    'revision':script['revision'],'action':'confirm','selected_ids':[]})
            args={'run_id':rid,'phase':'smoke','shot_ids':['shot_01'],'summary':'首镜试拍'}
            with self.assertRaisesRegex(ValueError,'尚待用户确认'):
                self.tool('approval-before-review').call('request_approval',args)
            with db.tx() as cur:
                cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1',(self.cid,))
                self.assertIsNone(cur.fetchone())
            review=self.tool('image-card').call('ask_user',{'gate_type':'design_review','media_modality':'image',
                'selection_mode':'multi','run_id':rid,'title':'审看参考图',
                'options':[{'id':'a','label':'花瓶','ref_token':'design:'+target}]})
            with db.tx() as cur:
                interactions.respond(cur,self.cid,self.uid,review['id'],{'request_id':db.ident(),
                    'revision':review['revision'],'action':'select','selected_ids':['a']})
            approved=self.tool('approval-after-review').call('request_approval',args)
            self.assertEqual(approved['status'],'pending')
            quote=approved['quote']
            self.assertIs(quote['direct'],True)
            self.assertEqual((quote['domain'],quote['model'],quote['estimated_credits']),('video','sed2','4.0000'))
            self.assertEqual([i['id'] for i in quote['items']],['shot_01'])
            with db.tx() as cur:
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1',(self.cid,))
                self.assertIsNone(cur.fetchone())


if __name__ == '__main__':
    import unittest
    unittest.main()
