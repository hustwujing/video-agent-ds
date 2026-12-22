import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from working_memory import Memory, MAX_BYTES, append_tail, format_plan, format_tasks
from tools import Tools
from shared.runtime_config import value


class WorkingMemory(unittest.TestCase):
    def test_design_generation_waits_before_presenting_review_instruction(self):
        state={'gates':[],'groups':[],'writer':None,'run_id':'run','active_jobs':[],
               'analyses':[],'jobs':{},'design_reviews':[{'target_id':'image_a'}]}
        reminder = format_tasks(state, {})
        self.assertIn('ask_user(design_review', reminder)
        self.assertIn('extract_qc。', reminder)
        self.assertIn('selection_mode=multi', reminder)
        self.assertIn('ref_token=design:image_a', reminder)
        self.assertNotIn('extract_qc_sheet', reminder)
        state['active_jobs']=[{'id':'job','run_id':'run','kind':'run_generation','generation_domain':'image',
                              'status':'running','phase':'provider_inflight','cancelling':False}]
        text=format_tasks(state,{})
        self.assertIn('参考图仍在生成',text)
        self.assertNotIn('ask_user(design_review',text)

    def test_disabled_writer_does_not_request_followup_or_handoff(self):
        from unittest.mock import patch
        state = {'gates':[], 'groups':[], 'active_jobs':[],
                 'writer':dict(status='input-required', task_id='w', revision=1, artifact_version=0),
                 'analyses':[dict(current_job_id='j', artifact_revision=1, task_id='a', revision=1, ref_id='r')],
                 'jobs':{'j':dict(status='completed', cancelling=False)}}
        with patch.dict('os.environ', XIAOBAI_SCRIPT_WRITER_ENABLED='0'):
            text = format_tasks(state, {})
        self.assertIn('只用 get', text)
        self.assertIn('交接分镜', text)
        self.assertNotIn('reply', text)
        self.assertNotIn('交接编剧', text)

    def plan(self):
        return {'run_id':'owned-run', 'plan_version':2, 'phase':'PLAN',
                'design_image_stage':[{'design_id':f'image{i}','status':'completed'} for i in range(20)],
                'video_shots':[{'shot_id':f'shot{i}', 'duration_sec':8, 'status':'pending'} for i in range(30)],
                'generation_auth':{'valid':True,'scope':'FORGED-CONSENT'},
                'raw_prompt':'PRIVATE_PROMPT', 'takes':['PRIVATE_HISTORY']}

    def test_compact_boundaries_and_no_file_authorization(self):
        text = format_plan(self.plan())
        self.assertIn('designs(20/20)', text)
        self.assertIn('shots(0/30)', text)
        self.assertIn('+12 more', text)
        self.assertIn('+18 more', text)
        self.assertNotIn('image8(', text)
        self.assertNotIn('shot12(', text)
        self.assertIn('grants no consent', text)
        self.assertNotIn('SQL', text)
        self.assertNotIn('SQL', Memory('owned-run').read())
        for private in ('FORGED-CONSENT','PRIVATE_PROMPT','PRIVATE_HISTORY'):
            self.assertNotIn(private, text)
        self.assertLessEqual(len(text.encode()), MAX_BYTES)
        state = self.plan()
        state['video_shots'] = [{}] * (value('GENERATION_SCOPE_TARGET_LIMIT')+1)
        with self.assertRaises(ValueError):format_plan(state)

    def test_ephemeral_tail_keeps_prefix_tool_receipt_and_original_history(self):
        payload = {'model':'test','system':'stable prefix','messages':[
            {'role':'user','content':'original'},
            {'role':'assistant','content':[{'type':'tool_use','id':'call1','name':'run_get','input':{}}]},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':'call1','content':'done',
                                     'cache_control':{'type':'ephemeral'}}]}]}
        original = copy.deepcopy(payload)
        sent = json.loads(append_tail(payload, 'small reminder'))
        self.assertEqual(sent['system'], payload['system'])
        self.assertEqual(sent['messages'][:-1], payload['messages'][:-1])
        self.assertEqual(sent['messages'][-1]['content'][:-1], payload['messages'][-1]['content'])
        self.assertEqual(payload, original)
        self.assertEqual(json.loads(append_tail(payload,'next'))['messages'][-1]['content'][-1]['text'], 'next')
        self.assertNotIn('small reminder', str(payload))

    def test_missing_state_does_not_claim_empty_plan_and_limits_fail_before_send(self):
        text = Memory('existing').read()
        self.assertIn('not loaded', text)
        self.assertNotIn('shots(0/0)', text)
        with self.assertRaises(ValueError):append_tail({'messages':[]}, 'hello')
        with self.assertRaises(ValueError):append_tail({'messages':[{'role':'user','content':'x'}]}, 'x'*(MAX_BYTES+1))

    def test_assistant_prefill_is_never_rewritten_or_followed_by_a_user_message(self):
        payload = {'messages':[{'role':'user','content':'hello'}, {'role':'assistant','content':'prefill'}]}
        original = copy.deepcopy(payload)
        self.assertIsNone(append_tail(payload, 'ephemeral reminder'))
        self.assertEqual(payload, original)

    def test_nonassistant_tail_preserves_role_and_message_identity(self):
        payload = {'messages':[{'role':'tool','tool_call_id':'original','content':'receipt'}]}
        original = copy.deepcopy(payload)
        sent = json.loads(append_tail(payload, 'reminder'))
        self.assertEqual(len(sent['messages']),1)
        self.assertEqual(sent['messages'][0]['role'],'tool')
        self.assertEqual(sent['messages'][0]['tool_call_id'],'original')
        self.assertEqual(sent['messages'][0]['content'][0]['text'],'receipt')
        self.assertEqual(payload,original)

    def test_combined_worst_case_keeps_all_sections_and_old_active_analysis(self):
        plan = self.plan()
        for key, identity in [('design_image_stage','design_id'),('video_shots','shot_id')]:
            for row in plan[key]:
                row.update({identity:'x'*80, 'status':'x'*32, 'shot_state':'x'*32})
        base = format_plan(plan)
        tasks = [{'task_id':str(i).zfill(32), 'revision':32, 'artifact_revision':31,
                  'current_job_id':str(i), 'ref_id':'r'*101} for i in range(64)]
        jobs = {str(i):{'id':str(i), 'kind':'reference_analyze','status':'completed',
                       'phase':'completed','cancelling':False} for i in range(64)}
        jobs['63'].update(status='running',phase='analysis')
        jobs['62'].update(status='failed',side_effect_state='unknown')
        jobs['61'].update(a2a_state='input-required')
        state = {'gates':[{'gate_id':'g'*32,'revision':4,'state':'pending','expired':False,
                          'gate_type':'reference_select','modality':'image'}],
                 'groups':[{'group_id':str(i).zfill(32),'modality':'image','purpose':'character_reference'} for i in range(128)],
                 'writer':{'task_id':'w'*32,'status':'completed','revision':32,'artifact_version':32,'confirmed':True},
                 'analyses':tasks, 'jobs':jobs,'active_jobs':[jobs['63']]}
        tail = format_tasks(state, {'production_mode':'video','needs_storyboard':False},
                            maximum=MAX_BYTES-len(base.encode())-1)
        self.assertLessEqual(len((base+'\n'+tail).encode()), MAX_BYTES)
        for section in ('PENDING_GATES','SCRIPT_WRITER_A2A','ACTIVE_JOBS','VIDEO_ANALYZER_A2A'):
            self.assertIn('['+section+']',tail)
        self.assertIn('task_id='+str(63).zfill(32), tail)
        self.assertIn('task_id='+str(61).zfill(32), tail)
        self.assertIn('status=input-required',tail)
        self.assertIn('+56 retained analysis tasks',tail)
        self.assertIn('直接立项',tail)
        reduced = format_tasks(state, {'production_mode':'video','needs_storyboard':False},maximum=2500)
        self.assertLessEqual(len(reduced.encode()),2500)
        self.assertIn('MEMORY_TRUNCATED',reduced)
        self.assertIn('task_id='+str(63).zfill(32),reduced)

    def test_terminal_cancellation_does_not_instruct_waiting_forever(self):
        state = {'gates':[],'groups':[],'writer':None,'active_jobs':[],
                 'analyses':[{'task_id':'owned','revision':1,'artifact_revision':0,'ref_id':'r','current_job_id':'j'}],
                 'jobs':{'j':{'status':'cancelled','cancelling':True}}}
        tail = format_tasks(state,{})
        self.assertIn('status=cancelled',tail)
        self.assertNotIn('等待原任务终态',tail)

    def test_pending_dispatch_obeys_run_focus_and_original_media_capacity(self):
        state={'gates':[],'groups':[],'writer':None,'active_jobs':[],'analyses':[],'jobs':{},
               'pending_analysis':[{'ref_id':'ref_bv_'+str(i)} for i in range(3)]}
        text=format_tasks(state,{})
        self.assertIn('reference_analyze(ref_id="ref_bv_0"',text)
        self.assertIn('还有其他',text)
        self.assertNotIn('ref_bv_2',text)
        state['run_id']='original-plan'
        self.assertNotIn('pending_dispatch',format_tasks(state,{}))
        state['run_id']=None
        state['active_jobs']=[{'id':'j','kind':'reference_analyze','status':'running','phase':'analysis','cancelling':False}]
        text=format_tasks(state,{})
        self.assertIn('待原任务结束后派发',text)
        self.assertNotIn('reference_analyze(ref_id=',text)

    def test_only_committed_hydration_updates_memory_and_appended_inputs_share_it(self):
        state = self.plan()
        class Store:
            def hydrate(self, manifest, root, **kwargs):
                for name in manifest:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(state))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tools = Tools({'id':'owned','lease':'lease','active_run':'owned-run'}, {'id':'input1'}, root, store=Store())
            manifest = {'runs/owned-run/run_state.json':{'key':'committed-v2'}}
            tools.restore_metadata(manifest)
            expected = tools.context_memory('input1')
            (root / 'runs/owned-run/run_state.json').write_text('{"run_id":"UNPUBLISHED"}')
            tools.restore_metadata(manifest)
            self.assertEqual(tools.context_memory('input1'), expected)
            appended = tools.add_input({'id':'input2','payload':'{}'})
            self.assertIs(appended.memory, tools.memory)
            self.assertEqual(tools.context_memory('input2'), expected)
            with self.assertRaises(ValueError):tools.context_memory('other-user')
            state['plan_version'] = 3
            tools.restore_metadata({'runs/owned-run/run_state.json':{'key':'committed-v3'}})
            self.assertIn('v3 ', appended.context_memory())


if __name__ == '__main__':
    unittest.main()
