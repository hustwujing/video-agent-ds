"""Template and segmented storyboard invariants, with the real shot compiler."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'experiments/video-agent'),str(ROOT/'dsh-worker')]
from core import orchestrator as plans, plan_storyboards
from shared import generation_scope
import segment_storyboards
from test_generation_settings import settings


class PlanStoryboards(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ,XIAOBAI_LIBRARY_SYNC_ENABLED='0'))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(plans,'RUNS_ROOT',self.root))
        self.rows = [dict(shot_id='s'+str(i),duration_sec=5,visual_action='举起装置',dialogue_mode='spoken',
                          speakers=['橙子'],dialogue_lines=[dict(speaker='橙子',text=f'第{i}次！',delivery='spoken')],
                          raw_prompt=f'中景，橙子举起装置。橙子说：“第{i}次！”',source_scene_ids=['scene'],
                          dialogue_refs=[{'line_id':'line'+str(i)}]) for i in range(2)]
        self.rows[1]['continue_from_shot'] = 's0'

    def fixed(self):
        original = [dict(shot_id=key,duration_sec=5,visual_action='空镜',enable_audio=True)
                    for key in ('beat_one','beat_two')]
        state = plans.init_run_plan(blueprint_id='free_create',script_shots=original,
                                   generation_settings=settings(),_persist=False)
        state.update(blueprint_id='fixed-example',template_category='借壳改写',script_output=None)
        for shot in state['video_shots']:
            shot['shot_spec']['base_must_keep'] = ['蓝色装置']
        return state

    def test_fixed_preserves_timeline_and_merges_directing_fields(self):
        state = self.fixed()
        timeline = deepcopy(state['post_assembly']['video_sequence'])
        plan_storyboards.template(state,self.rows,{'setting':'教室'},plans.load_shared_assets())
        self.assertEqual(state['post_assembly']['video_sequence'],timeline)
        self.assertEqual(state['script_stage']['status'],'completed')
        self.assertEqual(state['video_shots'][1]['continue_from_shot'],'beat_one')
        self.assertEqual([r['shot_id'] for r in state['script_output']],['beat_one','beat_two'])
        self.assertEqual(len(state['subtitles']),2)
        for shot,row in zip(state['video_shots'],self.rows,strict=True):
            self.assertEqual(shot['raw_prompt'],row['raw_prompt'])
            self.assertEqual(shot['dialogue_refs'],row['dialogue_refs'])
            self.assertIn('蓝色装置',shot['shot_spec']['base_must_keep'])
            self.assertIn(row['dialogue_lines'][0]['text'],shot['prompt'])

    def test_names_must_be_unique_and_ordinal_requires_reliable_order(self):
        from core.design_bindings import resolve_slots
        bindings = {'Hero':[dict(name='小安')],'Other':[dict(canonical_name='小安')]}
        for label in ('小安','未绑定','Lead_A',None):
            with self.subTest(label=label),self.assertRaises(ValueError):
                resolve_slots([dict(present_slots=[label])],bindings,[])
        self.assertEqual(resolve_slots([dict(present_slots=['hero'])],bindings,[]),[dict(present_slots=['Hero'])])

    def test_fixed_rejects_manual_reference_override_and_receipt(self):
        for field in ('add_refs','ref_audios','active_task_id','takes'):
            with self.subTest(field=field),self.assertRaises(ValueError):
                plan_storyboards.template(self.fixed(),[{**self.rows[0],field:[]},self.rows[1]],None,{})

    def test_refuse_partial_mismatched_or_unmappable_templates(self):
        for change in (dict(duration_sec=6),dict(shot_id='beat_two'),dict(continue_from_shot='s1'),
                       dict(present_slots=['missing']),dict(requires_source_video=True),dict(shot_id='s1')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                plan_storyboards.template(self.fixed(),[{**self.rows[0],**change},self.rows[1]],None,{})
        with self.assertRaises(ValueError):
            plan_storyboards.template(self.fixed(),self.rows[:1],None,{})
        state = self.fixed()
        state['video_shots'][0]['shot_spec']['audio_enabled'] = False
        with self.assertRaisesRegex(ValueError,'未启用对白'):
            plan_storyboards.template(state,self.rows,None,{})

    def test_rebase_continuation_and_design_graph_without_changing_original(self):
        state = {'video_shots':[{'shot_id':'s0','duration_sec':5},
                                {'shot_id':'s1','duration_sec':5,'continue_from_shot':'s0',
                                 'ref_images':[{'stage_ref':'design:child'}]}],
                 'design_image_stage':[{'design_id':'parent'},{'design_id':'child',
                    'depends_on_design_id':'parent','ref_images':[{'stage_ref':'design:parent'}]}]}
        before = deepcopy(state)
        designs,shots,_,_ = plans._namespace_segment_items(state,2,'第二段',1)
        self.assertEqual(state,before)
        self.assertEqual(generation_scope.dependencies(designs[1]),['seg2_parent'])
        self.assertEqual(generation_scope.dependencies(shots[1]),['seg2_child'])
        self.assertEqual(shots[1]['continue_from_shot'],'seg2_s0')

    def test_segment_inputs_reject_conflicts_stale_objects_and_forged_references(self):
        ref = dict(storyboard_task_id='a'*32,storyboard_revision=1)
        for segment in ({'storyboard_revision':1},{'storyboard_task_id':ref['storyboard_task_id']},
                        dict(ref,storyboard_revision=True),dict(ref,script_shots=[]),dict(ref,_storyboard={})):
            with self.assertRaises(ValueError):
                segment_storyboards.references({'segments':[segment]})
        refs = segment_storyboards.references({'segments':[ref]})
        with patch('shared.storyboards.read',return_value=dict(revision=2,status='completed')):
            with self.assertRaisesRegex(ValueError,'版本已变化'):
                segment_storyboards.read(None,'c',refs)
        with patch('shared.storyboards.read',return_value=dict(revision=1,status='completed',session_ref='changed')):
            with self.assertRaisesRegex(ValueError,'对象已变化'):
                segment_storyboards.recheck(None,'c',refs,{'a'*32:dict(session_ref='old')},{})

    def test_cross_conversation_fails_before_compiling_and_cleans_input(self):
        from core import loader
        record = {'inputs':{'a':{'lineage':{'conversation_id':'other'}}},'segments':[{'storyboard_task_id':'a'}]}
        with patch.object(loader,'WORKSPACE_ROOT',self.root):
            with segment_storyboards.command_inputs(self.root,[],record) as command:
                with self.assertRaisesRegex(ValueError,'当前会话'):
                    plan_storyboards.load_inputs(command[-1],'ours')
            self.assertEqual(list(self.root.iterdir()),[])

    def test_reused_board_counts_each_expansion_but_reads_original_once(self):
        task = 'a'*32
        args = {'segments':[dict(storyboard_task_id=task,storyboard_revision=1)]*2}
        refs = segment_storyboards.references(args)
        with patch.dict(os.environ,XIAOBAI_STORYBOARD_REVISION_STATE_BYTES='1048576'), \
             patch('storyboard.Runtime') as runtime:
            runtime.return_value.completed.return_value = ({'script_shots':[{'visual_action':'a'*600000}]},None)
            with self.assertRaisesRegex(ValueError,'展开'):
                segment_storyboards.resolve(None,args,refs,{task:{}},lambda:None)
            runtime.return_value.completed.assert_called_once()

    def test_mixed_aspect_ratio_refuses_publication(self):
        with self.assertRaisesRegex(ValueError,'合片画幅'):
            plans.init_run_plan(topic='举起装置',aspect_ratio='16:9',generation_settings=settings(),
                                segments=[dict(aspect_ratio='9:16')],run_id='mixed')
        self.assertFalse((self.root/'mixed'/'run_state.json').exists())
