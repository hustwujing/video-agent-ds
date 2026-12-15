"""Actual isolated SQL, owned images and CLI; no model/provider requests."""
import json
import subprocess
import unittest

import check_real_machine_expansion as lab
import check_source_plan_tools as source
from shared import db, library_paths, research_selection as research
from shared.workspace_projection import replace
from v6_research_hooks import research_evidence


FIRST='research_img:111111111111'
SECOND='research_img:222222222222'


class ResearchDesignGuard(lab.RealMySQL):
    setUp=source.SourcePlanTools.setUp
    tool=source.SourcePlanTools.tool
    workspace=source.SourcePlanTools.workspace
    init=source.SourcePlanTools.init

    def select(self,tokens=(FIRST,SECOND)):
        with db.tx() as cur:
            group=research.record_completion(cur,{'id':db.ident(),'conversation_id':self.cid,'turn_id':self.tid,
                'kind':'image_search','payload':{'task_type':'character_art'}},
                {'images':[{'ref_token':token} for token in tokens]})['research_groups'][0]['group_id']
            research.decide(cur,self.cid,{'research_group_id':group,
                'options':[{'id':str(i),'ref_token':token} for i,token in enumerate(tokens)]},
                'select',[str(i) for i in range(len(tokens))],db.ident(),1)

    def prepare(self):
        rid=self.init();self.select()
        root=self.folder/('research-seed-'+db.ident())
        self.store.hydrate(self.workspace(),root,portable=True)
        cache=root/'runs/_research/cache';cache.mkdir(parents=True,exist_ok=True)
        records={}
        for token,color in ((FIRST,'blue'),(SECOND,'red')):
            identifier=token.split(':')[1];image=cache/(identifier+'.png')
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=c='+color+':s=32x32',
                            '-frames:v','1','-threads','1',str(image)],check=True,timeout=10)
            records[identifier]={'image_id':identifier,'ref_token':token,'local_path':str(image),
                                'title':'独立测试参考','character_name':'测试角色'}
        (cache/'images_index.json').write_text(json.dumps(records))
        manifest=self.store.snapshot(root,portable=True,previous=self.workspace())
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),self.cid))
            replace(cur,self.cid,manifest)
        return rid

    def add(self,rid):
        return self.tool('add-'+db.ident()).call('plan_patch',{'run_id':rid,'stage':'add_design_image',
            'payload':{'design_id':'locked','prompt':'参考原角色保持脸型，改变服装','source_refs':[FIRST]}})

    def state(self,rid):
        root=self.folder/('read-'+db.ident());self.store.hydrate(self.workspace(),root,portable=True)
        return json.loads((root/'runs'/rid/'run_state.json').read_text())

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':2})
    def test_selected_unbound_character_rejects_fake_pack_and_accepts_exact_source(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.prepare();before=self.workspace()
            with self.assertRaisesRegex(ValueError,'未知pack'):
                self.tool('fake-pack').call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                    'payload':{'replaces_pack_id':'adhoc_fake','prompt':'盲画角色'}})
            self.assertEqual(self.workspace(),before)
            self.add(rid)
            self.assertIn(FIRST,research.plan_tokens(self.state(rid)['design_image_stage'][0]['ref_images']))

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':5})
    def test_update_repair_and_batch_cannot_erase_original_character_source(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.prepare();self.add(rid);before=self.workspace()
            changes=[('update_ref_image',{'design_id':'locked','source_refs':[]}),
                ('qc_repair',{'design_id':'locked','issue':'保持原角色','source_refs':[]}),
                ('batch',{'operations':[{'stage':'update_ref_image','payload':{
                    'design_id':'locked','layer_role':'scene','replaces_pack_id':'adhoc_fake','source_refs':[]}}]})]
            for stage,payload in changes:
                with self.assertRaisesRegex(ValueError,'原研究参考来源'):
                    self.tool('reject-'+db.ident()).call('plan_patch',{'run_id':rid,'stage':stage,'payload':payload})
                self.assertEqual(self.workspace(),before)
            self.tool('valid-prompt').call('plan_patch',{'run_id':rid,'stage':'update_ref_image',
                'payload':{'design_id':'locked','prompt':'保持原角色脸型，换蓝色外套'}})
            self.assertIn(FIRST,research.plan_tokens(self.state(rid)['design_image_stage'][0]['ref_images']))

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':3})
    def test_explicit_selected_replacement_keeps_exact_new_source_and_allows_removal(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.prepare();self.add(rid)
            self.tool('replace').call('plan_patch',{'run_id':rid,'stage':'update_ref_image',
                'payload':{'design_id':'locked','replaces_pack_id':'research_222222222222','source_refs':[SECOND]}})
            design=self.state(rid)['design_image_stage'][0]
            self.assertEqual(design['replaces_pack_id'],'research_222222222222')
            self.assertEqual(research.plan_tokens(design['ref_images']),{SECOND})
            self.tool('remove').call('plan_patch',{'run_id':rid,'stage':'remove_ref_image','payload':{'design_id':'locked'}})
            self.assertFalse(self.state(rid)['design_image_stage'])

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':1})
    def test_batch_new_character_then_clear_cannot_publish(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.prepare();before=self.workspace()
            with self.assertRaisesRegex(ValueError,'原研究参考来源'):
                self.tool('batch-clear').call('plan_patch',{'run_id':rid,'stage':'batch','payload':{'operations':[
                    {'stage':'add_design_image','payload':{'design_id':'locked','prompt':'角色定妆',
                        'replaces_pack_id':'research_111111111111','source_refs':[FIRST]}},
                    {'stage':'update_ref_image','payload':{'design_id':'locked','source_refs':[]}}]}})
            self.assertEqual(self.workspace(),before)

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':1})
    def test_selection_during_compile_rechecks_fake_target_before_publication(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.init();before=self.workspace()
            with self.assertRaisesRegex(ValueError,'未知pack'):
                self.tool('late-select',after_cli=self.select).call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                    'payload':{'design_id':'locked','replaces_pack_id':'adhoc_fake','prompt':'纯文字角色'}})
            self.assertEqual(self.workspace(),before)

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':3})
    def test_unselected_character_token_and_variant_aliases_cannot_bypass_selection(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.prepare();before=self.workspace()
            for suffix in ('','#default','@front'):
                with self.assertRaisesRegex(ValueError,'尚未由用户确认'):
                    self.tool('alias-'+db.ident()).call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                        'payload':{'prompt':'角色定妆','source_refs':['char:research_333333333333'+suffix]}})
                self.assertEqual(self.workspace(),before)

    @research_evidence({'tools.plan_init':1,'tools.plan_patch':3})
    def test_concrete_source_must_match_original_token_and_bare_candidate_is_not_consent(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.prepare();before=self.workspace()
            forged=self.tool('forged-source')
            with self.assertRaisesRegex(ValueError,'原research_img不一致'):
                forged.call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                    'payload':{'prompt':'角色定妆','source_refs':[{'ref_token':FIRST,'uploaded_url':'https://owned.invalid/other.png'}]}})
            self.assertEqual(self.workspace(),before)
            naked=self.tool('bare-source');source_path='runs/_research/cache/111111111111.png'
            with self.assertRaisesRegex(ValueError,'裸路径'):
                naked.call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                    'payload':{'prompt':'角色定妆','source_refs':[str(source_path)]}})
            self.assertEqual(self.workspace(),before)
            exact=self.tool('exact-source')
            exact.call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                'payload':{'design_id':'exact','prompt':'保留原角色外貌','source_refs':[
                    {'ref_token':FIRST,'title':'原角色','kind':'research_image'}]}})
            self.assertEqual(research.plan_tokens(self.state(rid)['design_image_stage'][0]['ref_images']),{FIRST})


if __name__=='__main__':unittest.main(verbosity=2)
