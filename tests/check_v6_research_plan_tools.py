"""Actual plan compiler and publication fence against persisted research choices."""
import unittest

import check_real_machine_expansion as lab
import check_source_plan_tools as source
from shared import db, library_paths, research_selection as research
from v6_research_hooks import research_evidence


class ResearchPlanTools(lab.RealMySQL):
    setUp=source.SourcePlanTools.setUp
    tool=source.SourcePlanTools.tool
    workspace=source.SourcePlanTools.workspace
    init=source.SourcePlanTools.init

    def group(self):
        with db.tx() as cur:
            return research.record_completion(cur,{'id':db.ident(),'conversation_id':self.cid,'turn_id':self.tid,
                'kind':'image_search','payload':{'task_type':'character_art'}},
                {'images':[{'ref_token':'research_img:111111111111'}]})['research_groups'][0]['group_id']

    @research_evidence({'tools.plan_init': 1})
    def test_pending_research_blocks_real_tool_before_compilation_and_receipt(self):
        before=self.workspace();self.group()
        with library_paths.bound(self.folder/'templates'):
            with self.assertRaisesRegex(ValueError,'明确跳过'):self.init()
        self.assertEqual(self.workspace(),before)
        with db.tx() as cur:
            cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 1',(self.tid,));self.assertIsNone(cur.fetchone())

    @research_evidence({'tools.plan_init': 1})
    def test_new_pending_group_during_actual_cli_cannot_publish_late_plan(self):
        before=self.workspace();created=[]
        def arrive():created.append(self.group())
        with library_paths.bound(self.folder/'templates'):
            with self.assertRaisesRegex(ValueError,'明确跳过'):
                self.tool('late-plan',after_cli=arrive).call('plan_init',{'blueprint':'free_create','topic':'原创',
                    'script_shots':[{'prompt':'空教室。','dialogue':'','dialogue_mode':'none','enable_audio':False}]})
        self.assertEqual(len(created),1);self.assertEqual(self.workspace(),before)
        with db.tx() as cur:
            cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 1',(self.tid,));self.assertIsNone(cur.fetchone())

    @research_evidence({'tools.plan_init': 1, 'tools.plan_patch': 2})
    def test_confirmed_character_rejects_ambiguous_text_design_and_accepts_scene(self):
        with library_paths.bound(self.folder/'templates'):
            rid=self.init();group=self.group()
            with db.tx() as cur:
                research.decide(cur,self.cid,{'research_group_id':group,'options':[{'id':'a','ref_token':'research_img:111111111111'}]},'select',['a'],db.ident(),1)
            before=self.workspace()
            with self.assertRaisesRegex(ValueError,'纯文生图'):
                self.tool('text-role').call('plan_patch',{'run_id':rid,'stage':'add_design_image','payload':{'title':'同名角色','prompt':'重画角色'}})
            self.assertEqual(before,self.workspace())
            result=self.tool('scene').call('plan_patch',{'run_id':rid,'stage':'add_design_image',
                'payload':{'title':'场景','prompt':'安静的空教室','layer_role':'scene'}})
            self.assertIsInstance(result,dict);self.assertNotEqual(before,self.workspace())


if __name__=='__main__':unittest.main(verbosity=2)
