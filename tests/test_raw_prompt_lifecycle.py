"""Actual compiler and final submission text; no model/provider network calls."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from core.confirmed_dialogue import freeze_confirmed_shot, rewrite_dialogue
from test_generation_settings import settings


class RawPromptLifecycle(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.root))

    def init(self):
        return orchestrator.init_run_plan(blueprint_id='free_create', generation_settings=settings(),
            script_shots=[{'duration_sec':5, 'raw_prompt':'0-5s：中景，一朵花缓缓开放。',
                'visual_action':'一朵花缓缓开放。', 'dialogue':'', 'dialogue_mode':'none', 'enable_audio':False}])

    def test_action_edit_cannot_keep_stale_raw_and_new_raw_replaces_manual_override(self):
        state = self.init()
        shot = state['video_shots'][0]
        self.assertIn('一朵花缓缓开放', shot['prompt'])
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'visual_action':'一只蝴蝶掠过湖面。'}]})
        shot = state['video_shots'][0]
        self.assertNotIn('raw_prompt', shot)
        self.assertNotIn('raw_prompt', shot['shot_spec'])
        self.assertNotIn('一朵花缓缓开放', shot['prompt'])
        self.assertIn('一只蝴蝶掠过湖面', shot['prompt'])
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'prompt':'手工镜头，月光照向窗户。'}]})
        self.assertTrue(state['video_shots'][0]['custom_prompt_override'])
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'raw_prompt':'0-5s：全景，日光照向森林。'}]})
        shot = state['video_shots'][0]
        self.assertFalse(shot['custom_prompt_override'])
        self.assertEqual(shot['raw_prompt'], shot['shot_spec']['raw_prompt'])
        self.assertIn('日光照向森林', shot['prompt'])
        self.assertNotIn('月光', shot['prompt'])

    def test_unbound_reference_rejection_preserves_saved_plan_bytes(self):
        state = self.init()
        path = self.root / state['run_id'] / 'run_state.json'
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, '无法绑定'):
            orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
                {'shot_id':state['video_shots'][0]['shot_id'], 'raw_prompt':'@img{不存在}走进花园。'}]})
        self.assertEqual(path.read_bytes(), original)

    def test_complete_writer_cues_are_replaced_or_deleted_and_ambiguous_copy_rejected(self):
        shot = {'shot_id':'shot_01', 'speakers':['小安'], 'dialogue_mode':'spoken',
                'confirmed_dialogue':['小安说「明天见。」']}
        source = '小安挥手，小安说「明天见。」门关上。'
        self.assertEqual(rewrite_dialogue(shot, source, '小安：明天见。', ''), '小安挥手，门关上。')
        self.assertEqual(rewrite_dialogue(shot, source, '小安：明天见。', '小安：下周见。'),
                         '小安挥手，小安说「下周见。」门关上。')
        with self.assertRaises(ValueError):
            rewrite_dialogue(shot, '小安说「未经确认的话」。', '小安：明天见。', '小安：下周见。')

    def test_final_wire_rechecks_frozen_raw_and_silent_dialogue_after_defaults(self):
        state = self.init()
        shot = state['video_shots'][0]
        freeze_confirmed_shot(shot, [], raw=shot['raw_prompt'], body=shot['prompt'], style_name=None)
        result = executor._submission_prompt(shot, [], [], state, has_ref_video=False)
        self.assertIn('一朵花缓缓开放', result)
        changed = deepcopy(shot)
        changed['shot_spec']['raw_prompt'] = '窗户关上了。'
        with self.assertRaises(ValueError):executor._submission_prompt(changed, [], [], state, has_ref_video=False)
        # The provider-specific transformation is the fault boundary under test.
        with patch.object(executor, 'apply_submission_defaults', return_value=result+'陌生人说「多出来的话」。'):
            with self.assertRaises(ValueError):executor._submission_prompt(shot, [], [], state, has_ref_video=False)

    def writer(self):
        state = orchestrator.init_run_plan(blueprint_id='free_create', generation_settings=settings(),
            script_shots=[{'duration_sec':5, 'raw_prompt':'窗前，小安说「再见。」小林说「等我。」',
                'visual_action':'窗前道别。', 'dialogue':'小安：再见。\n小林：等我。',
                'speakers':['小安','小林'], 'dialogue_mode':'spoken', 'enable_audio':True}])
        state['script_lineage'] = {'script_version':1}
        orchestrator.save_run_state(state)
        return state, state['video_shots'][0]['shot_id']

    def test_manual_writer_deletion_shrinks_speakers_without_changing_voice_identity(self):
        state, sid = self.writer()
        rid = state['run_id']
        orchestrator.patch_run_stage(rid, 'script', {'items':[
            {'shot_id':sid, 'prompt':'月台边，小安说「再见。」小林说「等我。」'}]})
        def revise(dialogue):
            return orchestrator.patch_run_stage(rid, 'script_doc', {'shots_outline':[{'shot_id':sid,'dialogue':dialogue}]})
        with self.assertRaisesRegex(ValueError, '声音绑定'):
            revise('陌生人：等我。')
        with self.assertRaisesRegex(ValueError, '说话人'):
            revise('等我。')
        current = revise('小林：先走。')
        shot = current['video_shots'][0]
        self.assertEqual(shot['speakers'], ['小林'])
        self.assertEqual(current['script_doc']['shots_outline'][0]['action'], '月台边，小林说「先走。」')
        self.assertEqual([cue['text'] for cue in current['subtitles']], ['先走。'])
        wire = executor._submission_prompt(shot, [], [], current, has_ref_video=False)
        self.assertEqual(wire.count('先走。'), 1)
        self.assertNotIn('再见', wire)
        self.assertNotIn('等我', wire)
        expanded = revise('小林：先走。\n小林：再联系。')
        self.assertEqual([cue['text'] for cue in expanded['subtitles']], ['先走。', '再联系。'])
        self.assertIn('小林说「再联系。」', expanded['video_shots'][0]['prompt'])

    def test_writer_visual_revision_and_repair_keep_ordered_cues_once(self):
        state, sid = self.writer()
        for stage, payload, visual in (
            ('script', {'items':[{'shot_id':sid, 'visual_action':'近景，车门合上。'}]}, '车门合上'),
            ('qc_repair', {'shot_id':sid, 'issue':'手势', 'visual_action':'全景，二人挥手。'}, '二人挥手'),
        ):
            state = orchestrator.patch_run_stage(state['run_id'], stage, payload)
            shot = state['video_shots'][0]
            for body in (shot['raw_prompt'], state['script_doc']['shots_outline'][0]['action'],
                         executor._submission_prompt(shot, [], [], state, has_ref_video=False)):
                self.assertIn(visual, body)
                self.assertNotIn('窗前', body)
                self.assertEqual(body.count('小安说「再见。」'), 1)
                self.assertEqual(body.count('小林说「等我。」'), 1)

    def test_repair_keeps_only_matching_timing_and_clears_speech_on_explicit_delete(self):
        state, sid = self.writer()
        shot = state['video_shots'][0]
        shot['beats'] = [{'t':'0-2','dialogue':'再见。','speaker':'小安','action':'跑'},
                         {'t':'2-5','dialogue':'等我。','speaker':'小林','action':'追'}]
        orchestrator.save_run_state(state)
        def repair(**changes):
            return orchestrator.patch_run_stage(state['run_id'], 'qc_repair',
                {'shot_id':sid, 'issue':'修订', **changes})
        current = repair(dialogue='小安：走吧。\n小林：好。')
        self.assertEqual([b['dialogue'] for b in current['video_shots'][0]['beats']], ['小安：走吧。','小林：好。'])
        self.assertEqual([c['text'] for c in current['subtitles']], ['走吧。','好。'])
        current = repair(visual_action='两人挥手。')
        self.assertNotIn('beats', current['video_shots'][0])
        current = repair(dialogue_lines=[], dialogue_mode='none')
        shot = current['video_shots'][0]
        self.assertEqual(shot['speakers'], [])
        self.assertEqual(shot['shot_spec']['dialogue_lines'], [])
        self.assertEqual(current['subtitles'], [])
        self.assertNotIn('走吧', executor._submission_prompt(shot, [], [], current, has_ref_video=False))

    def test_only_delivery_changes_rewrite_both_original_speakers(self):
        state, sid = self.writer()
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':sid, 'dialogue_mode':'voiceover'}]})
        shot = state['video_shots'][0]
        wire = executor._submission_prompt(shot, [], [], state, has_ref_video=False)
        self.assertIn('小安画外音「再见。」小林画外音「等我。」', wire)
        self.assertNotIn('说「', wire)

    def test_writer_raw_replacement_uses_new_speech_exactly_once(self):
        state, sid = self.writer()
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[{
            'shot_id':sid, 'raw_prompt':'路口，小安说「慢走。」', 'dialogue':'小安:慢走。', 'speaker':'小安'}]})
        shot = state['video_shots'][0]
        self.assertEqual(shot['dialogue_text'], '小安:慢走。')
        wire = executor._submission_prompt(shot, [], [], state, has_ref_video=False)
        self.assertEqual(wire.count('慢走。'), 1)
        self.assertNotIn('等我。', wire)

    def test_bad_speech_blocks_compilation_and_unsupported_dialogue_blocks_quote(self):
        from test_direct_story import build

        state, sid = self.writer()
        shot = state['video_shots'][0]
        shot['prompt'] += '小林说「另加一句」。'
        before = deepcopy(state)
        with self.assertRaisesRegex(ValueError, '未确认'):
            executor._submission_prompt(shot, [], [], state, has_ref_video=False)
        policy = Mock()
        with self.assertRaisesRegex(ValueError, '仅支持纯文字生成'):
            build(state, 'pixverse-v7', run_id=state['run_id'], shot_ids=[sid], policy_for=policy)
        policy.assert_not_called()
        self.assertEqual(state, before)

    def test_invalid_draft_cannot_rewrite_committed_direct_take_on_replay(self):
        from test_direct_takes import fixture, state, update

        plan = state()
        job, items = fixture(plan, 'ark-video')
        delivered, manifest = update(plan, job, items)
        shot = delivered['video_shots'][0]
        original = deepcopy(shot['takes'])
        shot['prompt'] += '小林说「另加一句」。'
        shot['dialogue_text'] = '小林：另加一句。'
        replay, files = update(delivered, job, items, manifest)
        self.assertEqual(files, manifest)
        self.assertEqual(replay['video_shots'][0]['takes'], original)
        self.assertEqual(replay['video_shots'][0]['task_id'], original[0]['task_id'])

    def test_writer_segment_scope_and_card_mismatch_are_checked_on_copy(self):
        state, sid = self.writer()
        shot = state['video_shots'][0]
        state['segments'] = [{'shot_ids':[sid], 'script_lineage':state.pop('script_lineage')}]
        for mutation in ('edited_doc','speaker','raw','audio'):
            candidate = deepcopy(state)
            changed = candidate['video_shots'][0]
            if mutation == 'edited_doc':
                candidate['script_doc']['shots_outline'][0]['dialogue'] = ''
            elif mutation == 'speaker':
                changed['speakers'] = ['小安']
            elif mutation == 'raw':
                changed['shot_spec']['raw_prompt'] += '小林说「等等」。'
            else:
                changed['shot_spec']['audio_enabled'] = False
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                executor._submission_prompt(changed, [], [], candidate, has_ref_video=False)
        state['script_lineage'] = state['segments'][0].pop('script_lineage')
        state['script_doc']['shots_outline'] = []
        self.assertIn('再见', executor._submission_prompt(shot, [], [], state, has_ref_video=False))

    def test_real_patch_clears_only_changed_local_confirmation_and_keeps_original_take(self):
        state = self.init()
        shot = state['video_shots'][0]
        freeze_confirmed_shot(shot, [], raw=shot['raw_prompt'], body=shot['prompt'], style_name=None)
        shot['takes'] = [{'task_id':'original-paid-task'}]
        orchestrator.save_run_state(state)
        updated = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'raw_prompt':'0-5s：全景，一朵花在风中摇摆。'}]})
        self.assertNotIn('confirmed_raw_prompt', updated['video_shots'][0])
        self.assertNotIn('confirmed_dialogue', updated['video_shots'][0])
        self.assertEqual(updated['video_shots'][0]['takes'], shot['takes'])


if __name__ == '__main__':unittest.main()
