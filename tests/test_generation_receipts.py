import copy
from contextlib import nullcontext,contextmanager
from pathlib import Path
import os
import sys
import threading
import unittest
from unittest.mock import patch,Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from core import executor
from shared.generation_receipts import reconcile_receipts,committed_result,reuse_completion
from shared.workspace import generation_inputs


class ReceiptTests(unittest.TestCase):
    def test_duplicate_take_keeps_original_input_including_explicit_missing_history(self):
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID':'original-job'}):
            take={'task_id':'original-task','media_job_id':'original-job','prompt':None,'model':None,
                  'input_history_status':'unavailable','version':1}
            item={'takes':[take]}
            result={'task_id':'original-task','prompt':'later edit','model':'later-model',
                    'submitted_prompt':'later wire','generation_input_ref':{'size':10},'version':2}
            self.assertTrue(reuse_completion(item,result))
            self.assertIsNone(result['prompt']);self.assertIsNone(result['model'])
            self.assertNotIn('submitted_prompt',result);self.assertNotIn('generation_input_ref',result)
            self.assertEqual(result['version'],1);self.assertEqual(item['takes'],[take])

    def test_recovery_flag_alone_cannot_bypass_authorization(self):
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_RECOVERY_ONLY':'1','XIAOBAI_MEDIA_JOB_ID':'','XIAOBAI_MEDIA_JOB_LEASE':''}):
            with self.assertRaisesRegex(PermissionError,'RECOVERY_IDENTITY_REQUIRED'):
                executor._validate_generation_auth_and_isolation('run',{},'design',[],[],[],False)

    def authorize_fixture(self, state, phase='batch', targets=None):
        state.update(run_id='run', plan_version=1)
        state['generation_auth']={'approved_run_id':'run','scope':phase,
                                  'approved_plan_version':1,
                                  'approved_shot_ids':targets or [shot['shot_id'] for shot in state['video_shots']]}

    def test_legacy_duplicate_estimate_preserves_active_and_archives_history(self):
        state={'resolution':'720p','credits_spent':13000,'video_shots':[
            {'shot_id':'shot_01','duration_sec':5,'takes':[{'task_id':'a'}]},
            {'shot_id':'shot_02','duration_sec':6,'takes':[{'task_id':'b'}]},
            {'shot_id':'shot_03','duration_sec':6,'active_take_index':26,'takes':[{'task_id':'c','local_path':f'v{i}.mp4','version':i} for i in range(1,28)]}],
            'design_image_stage':[{'design_id':'ref','takes':[{'task_id':'image'}]}]}
        result=reconcile_receipts(state,{})
        self.assertEqual(result['duplicate_receipts'],26);self.assertEqual(state['credits_spent'],1300)
        self.assertEqual(state['video_shots'][2]['takes'][0]['local_path'],'v27.mp4')
        self.assertEqual(len(state['receipt_replays']),26)
        inputs=generation_inputs(state)
        self.assertNotIn('receipt_replays',inputs);self.assertNotIn('takes',inputs['video_shots'][2]);self.assertEqual(len(state['receipt_replays']),26)
        self.assertEqual(reconcile_receipts(state,{})['duplicate_receipts'],0)
        state['video_shots'].append({'shot_id':'unknown','duration_sec':1,'takes':[{},{}]})
        self.assertEqual(reconcile_receipts(state,{})['duplicate_receipts'],0)

    def test_committed_job_never_calls_upstream_again(self):
        runner=Mock(side_effect=AssertionError('upstream called'))
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':'same-job'}),patch('shared.provider.poll_accepted_siblings',return_value=None) as poll:
            item={'shot_id':'s','takes':[{'media_job_id':'same-job','task_id':'receipt','version':1,'local_path':'v1.mp4'}]}
            result=executor._execute_single_video_shot('run',Path('.'),item,{},None,False,runner)
            self.assertTrue(result['reused']);runner.assert_not_called();poll.assert_not_called()
            result=executor._execute_single_video_shot('run',Path('.'),item,{},None,False,executor.default_updream_runner)
            self.assertTrue(result['reused']);poll.assert_called_once_with('s','video',executor.default_updream_runner)
        class Cursor:
            def execute(self,*args):pass
            def fetchall(self):return []
        @contextmanager
        def tx():yield Cursor()
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':'different-job'}),patch('shared.db.tx',tx):
            self.assertIsNone(committed_result(item,'video'))

    def test_polling_one_pending_shot_does_not_recommit_completed_sibling(self):
        state={'resolution':'720p','aspect_ratio':'16:9','phase':'PLAN','updream_project_id':'fixture','credits_spent':0,
               'video_shots':[{'shot_id':sid,'shot_state':'generate','duration_sec':6,'status':'pending','ref_images':[]} for sid in ('a','b')],
               'design_image_stage':[],'summary':{'hero_smoke_shot_id':'a'},'budget':{}}
        self.authorize_fixture(state)
        round_number=[1];lock=threading.RLock()
        def load(_):return copy.deepcopy(state)
        def save(data):state.clear();state.update(copy.deepcopy(data))
        def summary(data):data['budget']={'spent_credits':data['credits_spent']}
        def result(run,root,shot,*args,original_attempts=None,quote_predecessors=None):
            sid=shot['shot_id']
            if sid=='b' and round_number[0]==1:return {'shot_id':sid,'status':'failed','error':{'code':'PROVIDER_PENDING'}}
            tid='new-task' if round_number[0]==4 and sid=='a' else 'task-'+sid
            return {'shot_id':sid,'status':'completed','task_id':tid,'version':round_number[0],'local_path':sid+str(round_number[0])+'.mp4','result_url':'https://example/'+tid,'attempts':[]}
        with patch.multiple(executor,load_run_state=load,save_run_state=save,_run_state_lock=lambda _:lock,
                load_adapter_policy=lambda settings:{},run_dir_of=lambda _:Path('.'),preprocess_run_media=lambda *a,**k:{},
                _recompute_summary=summary,_execute_checked_video_shot=result,_emit_progress=lambda *a,**k:None):
            for n in (1,2,3):
                round_number[0]=n;executor.run_generation('run',phase='batch',shot_ids=['a','b'],runner=lambda _:None)
            self.assertEqual(state['credits_spent'],900)
            self.assertEqual([len(s['takes']) for s in state['video_shots']],[1,1])
            self.assertEqual(state['video_shots'][0]['generated_local_path'],'a1.mp4')
            self.authorize_fixture(state, 'repair', ['a'])
            round_number[0]=4;executor.run_generation('run',phase='repair',shot_ids=['a'],runner=lambda _:None)
            self.assertEqual(state['credits_spent'],1350);self.assertEqual(len(state['video_shots'][0]['takes']),2)

    def test_fatal_halt_still_stops_queued_batch_work(self):
        state={'resolution':'720p','aspect_ratio':'16:9','phase':'PLAN','updream_project_id':'fixture','credits_spent':0,
               'video_shots':[{'shot_id':str(i),'shot_state':'generate','duration_sec':4,'status':'pending','ref_images':[]} for i in range(9)],
               'design_image_stage':[],'summary':{},'budget':{}}
        self.authorize_fixture(state)
        lock=threading.RLock();calls=[]
        def load(_):return copy.deepcopy(state)
        def save(data):state.clear();state.update(copy.deepcopy(data))
        def result(run,root,shot,policy,project,dry,runner,repair,snapshot,cancel,*,original_attempts=None,quote_predecessors=None):
            calls.append(shot['shot_id'])
            if shot['shot_id']!='0':self.assertTrue(cancel.wait(timeout=3))
            return {'shot_id':shot['shot_id'],'status':'halted','error':{'code':'INSUFFICIENT_CREDIT'},'attempts':[]}
        with patch.multiple(executor,load_run_state=load,save_run_state=save,_run_state_lock=lambda _:lock,
                load_adapter_policy=lambda settings:{},run_dir_of=lambda _:Path('.'),preprocess_run_media=lambda *a,**k:{},
                _recompute_summary=lambda _:None,_execute_checked_video_shot=result,_emit_progress=lambda *a,**k:None):
            output=executor.run_generation('run',phase='batch',runner=lambda _:None,max_concurrency=1)
        self.assertTrue(output['halted']);self.assertFalse(output['ok'])
        self.assertEqual(calls,['0'])
        self.assertLess(len(calls),len(state['video_shots']))


if __name__=='__main__':unittest.main()
