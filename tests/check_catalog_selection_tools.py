"""Actual CLI, frozen preview, SQL click and guarded plan/writer entry points."""
import json
import os
from unittest.mock import patch

from todos_adoption_evidence import adoption

import check_real_machine_expansion as lab
import check_v4_preview_tools as preview
import check_post_audio_tools as plans
from shared import db, interactions, library_paths, catalog_selection
from shared.workspace import read_state
from v6_research_hooks import OwnedRedis


class CatalogSelectionTools(OwnedRedis,lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        lab.RealMySQL.setUpClass.__func__(cls)
        try:OwnedRedis.setUpClass.__func__(cls)
        except BaseException:
            lab.RealMySQL.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        try:OwnedRedis.tearDownClass.__func__(cls)
        finally:lab.RealMySQL.tearDownClass.__func__(cls)

    tool=plans.PostAudioTools.tool
    workspace=plans.PostAudioTools.workspace
    card=preview.PreviewTools.create_preview_card

    def setUp(self):
        preview.PreviewTools.prepare_preview(self)
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_REDIS_URL':self.redis_url,
                          'XIAOBAI_REDIS_PREFIX':'catalog-tool:'+db.ident()+':','XIAOBAI_QUEUE_OWNER_LIMIT':'16'}))
        from core.loader import load_adapter_policy
        (self.templates/'platform/model_adapter_policy.json').write_text(json.dumps(load_adapter_policy()))
        manifest=self.templates/'characters/char_test/manifest.json'
        content=json.loads(manifest.read_text())
        content['style_variants']=[{'variant_id':'winter','label':'冬装','variant_type':'服装',
            'visual_domain':'二维动漫','views':[{'role_tag':'冬装正面','path':'art.png'}]}]
        manifest.write_text(json.dumps(content))
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s',(self.tid,self.cid))

    def choose(self,token='char:char_test'):
        card=self.card(token,title='选择参考 '+db.ident())
        with db.tx() as cur:
            interactions.respond(cur,self.cid,self.uid,card['id'],{'request_id':db.ident(),
                'revision':card['revision'],'action':'select','selected_ids':['a']})
        return card

    @adoption('script_writer_a2a', decisions=0)
    def test_writer_rejects_unconfirmed_library_cast_before_intent_and_cli(self):
        tool=self.tool('unconfirmed-writer')
        before=self.workspace()
        with library_paths.bound(self.templates),patch.object(tool,'cli',side_effect=AssertionError('must not run CLI')):
            with self.assertRaisesRegex(ValueError,'确认'):
                tool.call('script_writer_a2a',{'action':'create','brief':{'production_mode':'script',
                    'topic':'相遇','cast_assets':[{'slot_id':'A','ref_token':'char:char_test'}]}})
        self.assertEqual(self.workspace(),before)
        with db.tx() as cur:
            cur.execute('SELECT id FROM scriptwriter_operations WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT id FROM director_model_requests WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())

    @adoption('ask_user script_writer_a2a script_writer_a2a', decisions=1, models=1)
    def test_confirmed_writer_uses_exact_cast_and_one_original_model_request(self):
        import check_scriptwriter_tools as writer_case
        from shared import director_model_requests as ledger
        self.choose()
        def complete(messages,*,request_id,configuration,check,observation,role,progress=None):
            check()
            self.assertEqual(role,'script_writer')
            self.assertIn('char:char_test',json.dumps(messages,ensure_ascii=False))
            ledger.finish(request_id,'completed')
            observation.update(side_effect_state='completed')
            return json.dumps(writer_case.WriterTools.response(self),ensure_ascii=False)
        args={'action':'create','brief':{'production_mode':'script','topic':'道别',
            'cast_assets':[{'slot_id':'A','name':'小安','ref_token':'char:char_test'}]}}
        with library_paths.bound(self.templates),patch('scriptwriter.ObjectStore.attachments',return_value=self.store), \
                patch('scriptwriter.transport.settings',return_value=('hy4-flash',None,'injected')), \
                patch('scriptwriter.transport.complete',side_effect=complete) as model:
            tool=self.tool('confirmed-writer')
            result=tool.call('script_writer_a2a',args)
            self.assertEqual(tool.call('script_writer_a2a',args),result)
            self.assertEqual(result['artifact_version'],1)
            self.assertEqual(model.call_count,1)

    @adoption('plan_init ask_user plan_init', decisions=1)
    def test_alias_resolution_cannot_publish_without_actual_click(self):
        before=self.workspace()
        with library_paths.bound(self.templates):
            with self.assertRaisesRegex(ValueError,'确认'):
                self.tool('alias-denied').call('plan_init',{'blueprint':'free_create','topic':'相遇',
                    'slots':{'A':'测试角色'}})
        self.assertEqual(self.workspace(),before)
        self.choose()
        with library_paths.bound(self.templates):
            tool=self.tool('alias-selected')
            result=tool.call('plan_init',{'blueprint':'free_create','topic':'相遇','slots':{'A':'测试角色'}})
            rid=result.get('run_id') or result['view']['run_id']
            state=read_state(tool.root,rid)
            self.assertIn('char:char_test#default',catalog_selection.compiled_tokens(state))

    @adoption('plan_init plan_patch plan_patch', decisions=0)
    def test_uploaded_character_is_not_misclassified_as_a_catalog_package(self):
        uploaded=self.media_fixture.execute('''
from core.uploads import register_upload_file
print(json.dumps(register_upload_file(args['image'], conversation_id=args['cid'])))
''',image=str(self.art),cid=self.cid)
        preview.PreviewTools.publish_workspace(self)
        with library_paths.bound(self.templates):
            tool=self.tool('uploaded-character')
            result=tool.call('plan_init',{'blueprint':'free_create','topic':'雨后相遇',
                'slots':{'A':'upload:'+uploaded['upload_id']},
                'script_shots':[{'prompt':'角色站在门口。','present_slots':['A']}]})
            rid=result.get('run_id') or result['view']['run_id']
            state=read_state(tool.root,rid)
        self.assertEqual(catalog_selection.compiled_tokens(state),[])
        self.assertTrue(state['bound_characters'])
        self.assertTrue(all(row['catalog_ref_token'] is None for row in state['bound_characters']))
        self.assertEqual(state['bound_characters'][0]['selected_view_id'],'view_'+uploaded['upload_id'])
        self.assertTrue(any(ref.get('upload_id')==uploaded['upload_id']
            for item in [*state['video_shots'],*state.get('design_image_stage',[])]
            for ref in item.get('ref_images',[])),
            {'selected':state['bound_characters'][0]['selected_view_local'],
             'root':str(tool.root),'slots':state.get('slots'),
             'shots':[(item.get('id') or item.get('shot_id'),item.get('ref_images',[]))
                for item in [*state['video_shots'],*state.get('design_image_stage',[])]]})
        with db.tx() as cur:
            cur.execute('SELECT id FROM catalog_character_selections WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())
        with library_paths.bound(self.templates):
            cold=self.tool('uploaded-character-cold-patch')
            cold.call('plan_patch',{'run_id':rid,'stage':'subtitles',
                      'payload':{'subtitles':[],'hook_title':'雨后的相遇'}})
            revised=read_state(cold.root,rid)
        self.assertEqual(revised['video_shots'][0]['prompt'],state['video_shots'][0]['prompt'])
        self.assertIn('[参考图1]',state['video_shots'][0]['prompt'])
        with library_paths.bound(self.templates):
            changed=self.tool('uploaded-character-cold-script')
            changed.call('plan_patch',{'run_id':rid,'stage':'script','payload':{'items':[
                {'shot_id':'shot_01','prompt':'角色在门口回头微笑。'}]}})
            changed_state=read_state(changed.root,rid)
        self.assertIn('[参考图1]',changed_state['video_shots'][0]['prompt'])

    @adoption('plan_init', decisions=0)
    def test_catalog_manifest_cannot_impersonate_an_upload_by_raw_flags(self):
        manifest=self.templates/'characters/char_test/manifest.json'
        content=json.loads(manifest.read_text())
        content.update(is_user_upload=True,is_research_image=True,is_adhoc=True)
        manifest.write_text(json.dumps(content))
        before=self.workspace()
        with library_paths.bound(self.templates),self.assertRaisesRegex(ValueError,'确认'):
            self.tool('catalog-flags-denied').call('plan_init',{
                'blueprint':'free_create','topic':'角色相遇','slots':{'A':'测试角色'}})
        self.assertEqual(self.workspace(),before)

    @adoption('ask_user plan_init plan_patch plan_patch plan_patch', decisions=1)
    def test_subtitles_and_nonbinding_batch_do_not_require_reconfirming_existing_cast(self):
        self.choose()
        with library_paths.bound(self.templates):
            created=self.tool('before-nonbinding').call('plan_init',{
                'blueprint':'free_create','topic':'相遇','slots':{'A':'char:char_test'}})
            rid=created.get('run_id') or created['view']['run_id']
        # Model an old plan whose original adoption predates the new projection.
        # Keeping an existing cast cannot manufacture a new adoption receipt.
        with db.tx() as cur:
            cur.execute("UPDATE catalog_character_selections SET state='handled',confirmed_variants='[]' "
                        'WHERE conversation_id=%s',(self.cid,))
        with library_paths.bound(self.templates):
            first=self.tool('subtitle-only')
            first.call('plan_patch',{'run_id':rid,'stage':'subtitles',
                       'payload':{'subtitles':[],'hook_title':'char:char_test#winter'}})
            self.assertEqual(read_state(first.root,rid)['hook_title'],'char:char_test#winter')
            second=self.tool('nonbinding-batch')
            second.call('plan_patch',{'run_id':rid,'stage':'batch','payload':{'operations':[
                {'stage':'subtitles','payload':{'subtitles':[],'hook_title':'更新标题'}}]}})
            self.assertEqual(read_state(second.root,rid)['hook_title'],'更新标题')
            before=self.workspace()
            with self.assertRaisesRegex(ValueError,'确认'):
                self.tool('mixed-binding-batch').call('plan_patch',{'run_id':rid,'stage':'batch',
                    'payload':{'operations':[
                        {'stage':'subtitles','payload':{'subtitles':[]}},
                        {'stage':'character_view','payload':{'pack_id':'char_test','variant_id':'winter'}}]}})
            self.assertEqual(self.workspace(),before)
        with db.tx() as cur:
            cur.execute('SELECT state,confirmed_variants FROM catalog_character_selections '
                        'WHERE conversation_id=%s LIMIT 1',(self.cid,))
            row=cur.fetchone()
            self.assertEqual(row['state'],'handled')
            self.assertEqual(db.decode(row['confirmed_variants']),[])

    @adoption('ask_user plan_init plan_patch ask_user plan_patch', decisions=2)
    def test_per_shot_variant_switch_requires_exact_second_click(self):
        self.choose()
        with library_paths.bound(self.templates):
            tool=self.tool('original-plan')
            result=tool.call('plan_init',{'blueprint':'free_create','topic':'相遇',
                'slots':{'A':'char:char_test'},'script_shots':[{'prompt':'角色站在门口。','present_slots':['A']}]})
            rid=result.get('run_id') or result['view']['run_id']
            before=self.workspace()
            args={'run_id':rid,'stage':'character_view','payload':{'pack_id':'char_test','variant_id':'winter','shot_ids':['shot_01']}}
            with self.assertRaisesRegex(ValueError,'确认'):
                self.tool('unconfirmed-variant').call('plan_patch',args)
            self.assertEqual(self.workspace(),before)
        self.choose('char:char_test#winter')
        with library_paths.bound(self.templates):
            tool=self.tool('confirmed-variant')
            tool.call('plan_patch',args)
            state=read_state(tool.root,rid)
            self.assertIn('char:char_test#winter',catalog_selection.compiled_tokens(state))

    @adoption('ask_user plan_init plan_patch plan_patch plan_patch', decisions=1)
    def test_reused_locked_variant_is_checked_instead_of_unselected_default(self):
        self.choose('char:char_test#winter')
        with library_paths.bound(self.templates):
            tool=self.tool('winter-only-plan')
            result=tool.call('plan_init',{'blueprint':'free_create','topic':'相遇',
                'slots':{'A':'char:char_test#winter'},
                'script_shots':[{'prompt':'角色站在门口。','present_slots':['A']}]})
            rid=result.get('run_id') or result['view']['run_id']
            for spec in ('测试角色','char:char_test'):
                changed=self.tool('reuse-winter-'+db.ident())
                changed.call('plan_patch',{'run_id':rid,'stage':'shot_refs',
                    'payload':{'shot_id':'shot_01','add_characters':[spec]}})
                state=read_state(changed.root,rid)
                self.assertEqual(state['bound_characters'][0]['selected_variant_id'],'winter')
                self.assertTrue(all(ref.get('variant_id')=='winter' for ref in
                    state['video_shots'][0]['ref_images'] if ref.get('pack_id')=='char_test'))
                self.assertNotIn('catalog_adoptions',state)
            changed=self.tool('reuse-winter-image')
            changed.call('plan_patch',{'run_id':rid,'stage':'shot_refs',
                'payload':{'shot_id':'shot_01','add_refs':['char:char_test']}})

    @adoption('ask_user plan_init plan_patch ask_user plan_patch', decisions=2)
    def test_automatic_visual_style_requires_selected_variant_not_default(self):
        from shared.workspace_projection import replace
        manifest=self.templates/'characters/char_test/manifest.json'
        content=json.loads(manifest.read_text())
        content['style_variants'][0].update(variant_type='画风变体',visual_domain='像素风')
        manifest.write_text(json.dumps(content))
        self.choose()
        with library_paths.bound(self.templates):
            tool=self.tool('style-plan')
            result=tool.call('plan_init',{'blueprint':'free_create','topic':'相遇',
                'slots':{'A':'adhoc:旅人——穿着斗篷'},
                'script_shots':[{'prompt':'旅人站在门口。','present_slots':['A']}]})
            rid=result.get('run_id') or result['view']['run_id']
            state=read_state(tool.root,rid)
            state.setdefault('world_anchor',{})['base_visual_style']='像素风'
            (tool.root/'runs'/rid/'run_state.json').write_text(json.dumps(state,ensure_ascii=False))
            frozen=self.store.snapshot(tool.root,portable=True,previous=self.workspace())
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(frozen),self.cid))
            replace(cur,self.cid,frozen)
        args={'run_id':rid,'stage':'shot_refs',
            'payload':{'shot_id':'shot_01','add_characters':['测试角色']}}
        with library_paths.bound(self.templates):
            with self.assertRaisesRegex(ValueError,'确认'):
                self.tool('unconfirmed-automatic-style').call('plan_patch',args)
        self.assertEqual(self.workspace(),frozen)
        self.choose('char:char_test#winter')
        with library_paths.bound(self.templates):
            changed=self.tool('confirmed-automatic-style')
            changed.call('plan_patch',args)
            rows=read_state(changed.root,rid)['bound_characters']
            self.assertEqual(next(row for row in rows if row['pack_id']=='char_test')['selected_variant_id'],'winter')

    @adoption('ask_user plan_init plan_patch plan_patch ask_user plan_patch plan_patch', decisions=2)
    def test_role_tag_and_variant_precedence_check_actual_compiler_selection(self):
        self.choose()
        with library_paths.bound(self.templates):
            tool=self.tool('selector-plan')
            result=tool.call('plan_init',{'blueprint':'free_create','topic':'相遇',
                'slots':{'A':'char:char_test'},
                'script_shots':[{'prompt':'角色站在门口。','present_slots':['A']}]})
            rid=result.get('run_id') or result['view']['run_id']
            before=self.workspace()
            selectors=({'role_tag':'冬装正面'}, {'variant_id':'winter','variant':'default'})
            for selector in selectors:
                with self.assertRaisesRegex(ValueError,'确认'):
                    self.tool('unconfirmed-selector-'+db.ident()).call('plan_patch',
                        {'run_id':rid,'stage':'character_view','payload':{'pack_id':'char_test',**selector}})
                self.assertEqual(self.workspace(),before)
        self.choose('char:char_test#winter')
        with library_paths.bound(self.templates):
            for selector in selectors:
                changed=self.tool('confirmed-selector-'+db.ident())
                changed.call('plan_patch',{'run_id':rid,'stage':'character_view',
                    'payload':{'pack_id':'char_test',**selector}})
                self.assertEqual(read_state(changed.root,rid)['bound_characters'][0]['selected_variant_id'],'winter')

    @adoption('ask_user plan_init plan_patch plan_patch plan_patch ask_user plan_patch', decisions=2)
    def test_historical_plan_edits_and_removal_need_no_invented_origin_or_consent(self):
        from shared.workspace_projection import replace
        self.choose()
        with library_paths.bound(self.templates):
            initial=self.tool('legacy-source')
            result=initial.call('plan_init',{'blueprint':'free_create','topic':'旧方案',
                'slots':{'A':'char:char_test'},'script_shots':[{'prompt':'角色站在门口。','present_slots':['A']}]})
            rid=result.get('run_id') or result['view']['run_id']
            state=read_state(initial.root,rid)
            for row in state['bound_characters']:row.pop('catalog_ref_token',None)
            path=initial.root/'runs'/rid/'run_state.json'
            path.write_text(json.dumps(state,ensure_ascii=False))
            manifest=self.store.snapshot(initial.root,portable=True,previous=self.workspace())
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),self.cid))
            replace(cur,self.cid,manifest)
            cur.execute("UPDATE catalog_character_selections SET state='handled',confirmed_variants='[]' "
                        'WHERE conversation_id=%s',(self.cid,))
        original_ref=manifest[f'runs/{rid}/run_state.json']
        original_object=self.store.local/self.store.key(original_ref)
        original_bytes=original_object.read_bytes()
        with library_paths.bound(self.templates):
            changed=self.tool('legacy-script-edit')
            changed.call('plan_patch',{'run_id':rid,'stage':'script','payload':{'items':[
                {'shot_id':'shot_01','prompt':'角色看向远方。'}]}})
            self.assertNotIn('catalog_ref_token',read_state(changed.root,rid)['bound_characters'][0])
            before=self.workspace()
            # Reusing an old actor via an alias is still a new explicit adoption.
            with self.assertRaisesRegex(ValueError,'确认'):
                self.tool('legacy-alias-adoption').call('plan_patch',{'run_id':rid,'stage':'replace_slot',
                    'payload':{'slot_id':'A','characters':['测试角色'],'mode':'replace_cast'}})
            self.assertEqual(self.workspace(),before)
            removed=self.tool('legacy-remove-reference')
            removed.call('plan_patch',{'run_id':rid,'stage':'shot_refs',
                'payload':{'shot_id':'shot_01','remove_refs':['char:char_test']}})
            self.assertFalse(read_state(removed.root,rid)['video_shots'][0]['ref_images'])
        self.assertEqual(original_object.read_bytes(),original_bytes)
        with db.tx() as cur:
            cur.execute('SELECT state,confirmed_variants FROM catalog_character_selections '
                        'WHERE conversation_id=%s LIMIT 1',(self.cid,))
            row=cur.fetchone()
            self.assertEqual((row['state'],db.decode(row['confirmed_variants'])),('handled',[]))
        self.choose()
        with library_paths.bound(self.templates):
            accepted=self.tool('legacy-confirmed-adoption')
            accepted.call('plan_patch',{'run_id':rid,'stage':'replace_slot',
                'payload':{'slot_id':'A','characters':['测试角色'],'mode':'replace_cast'}})
            self.assertTrue(any(ref.get('pack_id')=='char_test' for ref in
                read_state(accepted.root,rid)['video_shots'][0]['ref_images']))
        self.assertEqual(original_object.read_bytes(),original_bytes)

    @adoption('plan_patch', decisions=0)
    def test_missing_cli_adoption_receipt_cannot_publish_even_for_nonbinding_patch(self):
        before=self.workspace()
        tool=self.tool('missing-adoption-result')
        original=tool.cli
        def lose_result(*args,**kwargs):
            result=original(*args,**kwargs)
            result.pop('catalog_adoptions',None)
            return result
        with library_paths.bound(self.templates),patch.object(tool,'cli',side_effect=lose_result):
            with self.assertRaisesRegex(ValueError,'采用校验'):
                tool.call('plan_patch',{'run_id':self.run,'stage':'subtitles','payload':{'subtitles':[]}})
        self.assertEqual(self.workspace(),before)


if __name__ == '__main__':
    import unittest
    unittest.main()
