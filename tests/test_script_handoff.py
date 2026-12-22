"""Exact source ordering, dialogue slices and conservative equivalence proof."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import script_handoff as handoff, storyboard_director as storyboard
from core.script_validation import validate_script_artifact
from core.script_writer_context import _cast
from test_generation_settings import settings


class Handoff(unittest.TestCase):
    def setUp(self):
        self.script, _ = validate_script_artifact({
            'script_doc': {'title': '道别', 'concept_direction': '窗前道别',
                           'video_specs': {'duration_sec': 10, 'aspect_ratio': '9:16'}},
            'characters_bible': [{'slot_id': 'A', 'name': '小安'}],
            'scenes': [{'scene_id': 's1', 'action_beat': '小安挥手。', 'present_slots': ['A'],
                        'dialogue_lines': [{'line_id': 'l1', 'slot_id': 'A', 'text': '明天见。', 'delivery': 'spoken'}]},
                       {'scene_id': 's2', 'action_beat': '门关上了。', 'present_slots': [], 'dialogue_lines': []}]},
            {'production_mode': 'video', 'duration_sec': 10, 'aspect_ratio': '9:16'})
        self.raw = {'script_shots': [
            {'shot_id': 's1', 'duration_sec': 5, 'source_scene_ids': ['s1'], 'present_slots': ['A'],
             'raw_prompt': '中景，{{action:s1}} {{l1}}', 'dialogue_refs': [{'line_id': 'l1'}]},
            {'shot_id': 's2', 'duration_sec': 5, 'source_scene_ids': ['s2'], 'present_slots': [],
             'raw_prompt': '固定镜头。{{action:s2}}', 'dialogue_refs': []}]}

    def test_exact_dialogue_actions_and_silent_ending_cover_original(self):
        bound = handoff.bind_script_references(self.raw, self.script)
        self.assertTrue(handoff._actions_match(bound['script_shots'], self.script))
        self.assertEqual(bound['script_shots'][0]['dialogue_lines'][0]['text'], '明天见。')
        self.assertIn('小安说「明天见。」', bound['script_shots'][0]['raw_prompt'])
        self.assertEqual(self.raw['script_shots'][0]['raw_prompt'], '中景，{{action:s1}} {{l1}}')

    def test_missing_reordered_extra_or_wrong_speaker_cannot_bind(self):
        for kind in ('missing', 'reorder', 'duplicate', 'unknown_speaker', 'invented_quote'):
            raw = deepcopy(self.raw)
            if kind == 'missing':raw['script_shots'].pop()
            if kind == 'reorder':raw['script_shots'].reverse()
            if kind == 'duplicate':raw['script_shots'][1]['dialogue_refs'] = [{'line_id': 'l1'}]
            if kind == 'unknown_speaker':raw['script_shots'][0]['present_slots'] = ['B']
            if kind == 'invented_quote':raw['script_shots'][0]['raw_prompt'] += '小安说「新台词」'
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                handoff.bind_script_references(raw, self.script)

    def test_action_changes_are_reviewed_and_cannot_claim_equivalence(self):
        self.raw['script_shots'][0]['raw_prompt'] += '突然出现陌生人。'
        bound = handoff.bind_script_references(self.raw, self.script)
        self.assertFalse(handoff._actions_match(bound['script_shots'], self.script))
        normalized, _ = storyboard._normalize_and_validate_artifact(bound, {})
        handoff.check_normalized_shots(normalized, bound, self.script)
        self.assertTrue(all(shot['script_review_required'] for shot in normalized['script_shots']))
        self.assertIn('陌生人', normalized['script_shots'][0]['visual_action'])

    def test_contiguous_slices_cannot_drop_or_duplicate_characters(self):
        shot = self.raw['script_shots'][0]
        shot['duration_sec'] = 2
        shot['dialogue_refs'] = [{'line_id': 'l1', 'start': 0, 'end': 2}]
        split = deepcopy(shot)
        split.update(shot_id='s1b', duration_sec=3, raw_prompt='{{l1}}')
        split['dialogue_refs'] = [{'line_id': 'l1', 'start': 2, 'end': 4}]
        self.raw['script_shots'].insert(1, split)
        handoff.bind_script_references(self.raw, self.script)
        split['dialogue_refs'][0]['start'] = 1
        with self.assertRaisesRegex(ValueError, '连续切分'):
            handoff.bind_script_references(self.raw, self.script)

    def test_approved_script_uses_one_compact_contract_and_freezes_it_on_reply(self):
        generic = (Path(__file__).resolve().parents[1] / 'experiments/video-agent/prompts/storyboard_director.md').read_text()
        session = {'context_bundle': {}, 'clarification_limit': 2, 'profile_text': '无旁白'}
        create = {'action': 'create', 'brief': '转分镜'}
        free = storyboard.prepare_messages(session, create, generic)[0]['content']
        self.assertIn(generic, free)
        session['_script_snapshot'] = {'artifact': self.script}
        first = storyboard.prepare_messages(session, create, generic)
        system = first[0]['content']
        self.assertNotIn('实际要说出口的简洁台词', system)
        self.assertLess(len(system.encode()), len(generic.encode()))
        for required in ('无旁白', 'source_scene_ids', 'dialogue_refs', 'raw_prompt', 'beats',
                         'blocking', 'generation_capabilities', 'input-required', 'completed', 'staging_bible'):
            self.assertIn(required, system)
        session.update(messages=first, profile_text='新偏好')
        follow = storyboard.prepare_messages(session, {'action': 'reply', 'answers': {'q1': '同意'}}, generic)
        self.assertEqual(follow[0]['content'], system)

    def test_normalization_and_context_do_not_accept_private_authority(self):
        snapshot = {'artifact': self.script, 'production': {'_material_refs': [], 'generation_settings': settings()['video']},
                    'script_task_id': 'a'*32, 'script_version': 1, 'content_sha256': 'b'*64, 'conversation_id': 'c'*32}
        session = {'model': 'hy4-flash', 'context_bundle': handoff.director_brief(snapshot),
                   '_script_snapshot': snapshot, 'clarification_limit': 2, 'task_id': 'd'*32, 'revision': 1}
        messages = storyboard.prepare_messages(session, {'action': 'create', 'brief': '转分镜'}, 'system')
        self.assertIn('不要回抄 approved_script', messages[0]['content'])
        self.assertNotIn('_material_refs', json.dumps(messages))
        self.assertNotIn('generation_settings', json.dumps(messages))
        result = storyboard.apply_reply(session, messages, json.dumps({'a2a_state': 'completed', 'artifact': self.raw}))
        self.assertEqual(result['artifact']['script_lineage']['script_task_id'], 'a'*32)
        view = storyboard._build_a2a_response(result)
        self.assertEqual(view['required_asset_slots'], [])
        self.assertNotIn('present_slots', view)
        self.assertIn('列表为空时省略 slots', view['next_action_hint'])
        self.assertEqual(handoff.plan_slots(snapshot, {})['A']['name'], '小安')
        with self.assertRaisesRegex(ValueError, '未确认的角色'):
            handoff.plan_slots(snapshot, {'主角': {'name': '小安'}})
        snapshot['production']['cast_assets'] = [{'slot_id': 'A', 'ref_token': 'upload:owned'}]
        view = storyboard._build_a2a_response(result)
        self.assertEqual(view['required_asset_slots'], ['A'])
        self.assertNotIn('upload:owned', json.dumps(view))
        with self.assertRaisesRegex(ValueError, '已确认'):
            handoff.plan_slots(snapshot, {})
        self.assertNotIn('script_confirmed', result['artifact'])
        self.assertFalse(result['artifact']['script_shots'][0]['script_review_required'])

    def test_exact_cast_uses_per_shot_pack_and_pinned_variant(self):
        from core import orchestrator
        self.raw['script_shots'][0]['present_slots'] = ['小安']
        board = handoff.bind_script_references(self.raw,self.script)
        snapshot = dict(artifact=self.script,production={},script_task_id='t',script_version=1,
                        content_sha256='h',conversation_id='cid')
        board['script_lineage'] = handoff.lineage(snapshot)
        state = orchestrator.init_run_plan(blueprint_id='free_create',script_shots=board['script_shots'],
            slot_args={'A':dict(adhoc=True,name='小安')},aspect_ratio='9:16',enable_audio=True,
            generation_settings=settings(),_persist=False)
        state['conversation_id'] = 'cid'
        actor = state['bound_characters'][0]
        pid = actor['pack_id']
        actor['selected_variant_id'] = 'blue'
        asset = dict(slot_id='A',ref_token='char:'+pid+'#blue')
        snapshot['production']['cast_assets'] = [asset]
        self.assertTrue(handoff.verify_compiled(deepcopy(state),board,snapshot))
        for corrupt in ('extra','empty','variant','replacement','missing'):
            bad = deepcopy(state)
            slots = bad['video_shots'][0]['shot_spec']['slot_bindings']
            if corrupt == 'extra':slots['A'].append(dict(pack_id='intruder'))
            if corrupt == 'empty':bad['video_shots'][1]['shot_spec']['slot_bindings'] = slots
            if corrupt == 'variant':bad['bound_characters'][0]['selected_variant_id'] = 'red'
            if corrupt == 'replacement':slots['A'][0]['pack_id'] = 'other'
            if corrupt == 'missing':slots.pop('A')
            with self.subTest(corrupt=corrupt),self.assertRaises(ValueError):
                handoff.verify_compiled(bad,board,snapshot)

    def test_cast_materials_hydrate_without_shadowing_runtime_configuration(self):
        with patch('core.script_writer_context.load_character_pack', return_value={'canonical_name': '小安'}):
            self.assertEqual(_cast([{'slot_id': 'A', 'pack_id': 'char_a'}])[0]['ref_token'], 'char:char_a')
        with self.assertRaises(ValueError):
            _cast([{'slot_id': 'A', 'name': '小安', 'ref_token': '../private'}])
