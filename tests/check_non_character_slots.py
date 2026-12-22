"""Exercise real plan compilation with owned template and upload fixtures."""
import copy
from functools import wraps
from uuid import uuid4
from scripts.real_machine_hooks import DirectToolEvidence
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from shared.settings import DATA, ROOT, MAX_INPUT_FILES

sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from core import loader, orchestrator, shot_compiler, video_read


def blueprint():
    kinds = {'Actor': 'primary_cast', 'Object': 'rewritable_prop', 'Place': 'environment'}
    return {'blueprint_id': 'owned_fixture', 'title': '道具交易', 'template_category': '纯视觉替换',
            'source_video_mode': '带原片切片', 'sound_mode': '纯音乐后期贴回',
            'default_aspect_ratio': '16:9', 'base_visual_style': '二维动漫',
            'base_visual_style_desc': '手绘', 'default_cross_style_bridge': '',
            'slots': [{'slot_id': key, 'layer_kind': kind} for key, kind in kinds.items()],
            'adaptability': {'composable_layers': {key: {'kind': kind} for key, kind in kinds.items()}},
            'variants': {'default': {'title': '默认', 'timeline_variant_key': 'default', 'shot_ids': []}},
            'timeline': {'variants': {'default': {'video_sequence': [], 'audio_mix': {'tracks': [], 'mix_rule': ''}}}},
            'shots': [], 'prompts': {}}


def legacy_shot():
    return {'shot_id': 'owned_shot', 'shot_state': 'generate', 'status': 'completed',
            'prompt': '', 'ref_images': [], 'ref_audios': [], 'dialogue_text': '顾客：多少钱？',
            'speakers': ['顾客'], 'takes': [{'task_id': 'original-paid-task', 'status': 'completed'}],
            'shot_spec': {'present_slots': ['Actor', 'Object', 'Place'],
                'layer_kinds': {'Actor': 'primary_cast', 'Object': 'rewritable_prop', 'Place': 'environment'},
                'audio_enabled': True, 'base_must_keep': ['三人身份对应三个槽位'],
                'slot_bindings': {
                    'Actor': [{'pack_id': 'actor', 'name': '顾客', 'features': '红衣', 'proportions': '自然身形'}],
                    'Object': [{'pack_id': 'object', 'name': '散热风扇', 'features': '黑色金属外壳', 'proportions': '自然角色头身比'}],
                    'Place': [{'pack_id': 'place', 'name': '维修店', 'features': '明亮柜台', 'proportions': '自然角色头身比'}]}}}


def slot_path(module, function, expected, rejected=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            original = getattr(module,function)
            identities, results = [], []
            with DirectToolEvidence(case._testMethodName,{'execution_id':uuid4().hex}) as trace:
                def observe(*args,**kwargs):
                    if function == 'recompile_shot':
                        identities.append(args[0]['shot_id'])
                    else:
                        identities.append(args[0])
                    def summary(result):
                        if function == 'init_run_plan':
                            case.assertEqual(result['blueprint_id'],'owned_fixture')
                            results.append(result['run_id'])
                        elif function == 'patch_run_stage':
                            case.assertEqual(result['run_id'],'owned_run')
                            results.append(result['plan_version'])
                        elif function == 'recompile_shot':
                            results.append(args[0]['takes'][0]['task_id'])
                        else:
                            results.append(kwargs['source_kind'])
                        return dict(result_category='verified',result_count=1)
                    def failure(error):
                        if not isinstance(error,ValueError):
                            return {}
                        return dict(error_code='invalid_slot_input',error_phase='input_validation',
                            reason='invalid_non_character_slot',side_effect_state='none',data={'result_count':0})
                    return trace.call(function,lambda:original(*args,**kwargs),summary,failure=failure,
                                      injection_point=trace.selector)
                with patch.object(module,function,observe):
                    method(case)
                def route():
                    names = [c['name'] for c in trace.calls]
                    case.assertEqual(names,[function]*expected)
                    return dict(matched_count=len(names),expected_count=expected)
                def effects():
                    case.assertEqual([c['outcome'] for c in trace.calls],
                                     ['failed']*rejected+['completed']*(expected-rejected))
                    case.assertEqual(len(set(results)),expected-rejected)
                    if function == 'patch_run_stage':
                        case.assertEqual(results,[2,3])
                    return dict(result_count=len(results),expected_count=expected-rejected)
                def identity():
                    key = {'init_run_plan':'owned_fixture','recompile_shot':'owned_shot'}.get(function,'owned_run')
                    case.assertEqual(identities,[key]*expected)
                    if function == 'recompile_shot':
                        case.assertEqual(results,['original-paid-task'])
                    return dict(matched_count=len(identities),expected_count=expected)
                trace.assertion('dedicated_tools_first',route)
                trace.assertion('no_duplicate_side_effects',effects)
                trace.assertion('original_identity_preserved',identity)
        return run
    return decorate


class NonCharacterSlots(unittest.TestCase):
    def init_plan(self, slots, bp=None, persist=False):
        policy = {'preprocess_rules': {'auto_strip_audio_for_sound_modes': []}}
        shared = {'styles': {}, 'editing_presets': {'owned': {}}}
        with patch.object(orchestrator, '_resolve_blueprint_flexible', return_value=bp or blueprint()), \
                patch.object(orchestrator, 'load_adapter_policy', return_value=policy), \
                patch.object(orchestrator, 'load_shared_assets', return_value=shared):
            return orchestrator.init_run_plan('owned_fixture', slot_args=slots, _persist=persist)

    @slot_path(orchestrator,'init_run_plan',3)
    def test_object_and_scene_descriptions_never_become_characters(self):
        for description in ('散热风扇', {'name': '散热风扇', 'adhoc': True, 'appearance': '黑色金属外壳'}):
            with self.subTest(description=description):
                state = self.init_plan({'Actor': 'adhoc:顾客', 'Object': description,
                                        'Place': {'name': '维修店', 'description': '明亮柜台'}})
                self.assertEqual([x['slot_id'] for x in state['bound_characters']], ['Actor'])
                self.assertIn('散热风扇', state['slot_text_overrides']['Object'])
                self.assertIn('明亮柜台', state['slot_text_overrides']['Place'])

        metadata_only = blueprint()
        metadata_only.pop('adaptability')
        state = self.init_plan({'Object': {'name': '散热风扇'}, 'Place': {'description': '维修店'}}, bp=metadata_only)
        self.assertEqual(state['blueprint_layers']['Object']['kind'], 'rewritable_prop')
        self.assertEqual(state['blueprint_layers']['Place']['kind'], 'environment')

    @slot_path(orchestrator,'init_run_plan',2)
    def test_upload_objects_keep_their_non_character_role(self):
        upload = {'upload_id': 'upl_1234abcd', 'kind': 'image', 'filename': 'owned.png',
                  'local_path': '/owned/fixture.png', 'role_tag': '角色参考图'}
        for slot, role in (('Object', '道具参考图'), ('Place', '场景参考图')):
            with self.subTest(slot=slot), patch.object(orchestrator, 'get_upload', return_value=upload):
                state = self.init_plan({slot: {'upload_id': upload['upload_id'], 'name': '参考物'}})
                self.assertEqual(state['bound_characters'], [])
                self.assertEqual(state['custom_refs'][0]['upload_id'], upload['upload_id'])
                self.assertEqual(state['custom_refs'][0]['role_tag'], role)
                self.assertEqual(upload['role_tag'], '角色参考图')

    @slot_path(shot_compiler,'recompile_shot',1)
    def test_legacy_recompile_preserves_results_but_uses_subject_types(self):
        shot = legacy_shot(); original = copy.deepcopy(shot)
        shot_compiler.recompile_shot(shot)
        rubric = shot['qc_rubric']; required = '\n'.join(rubric['must_replace'])
        self.assertIn('锁定角色「顾客」', required)
        self.assertNotIn('锁定角色「散热风扇」', required)
        self.assertNotIn('锁定角色「维修店」', required)
        self.assertIn('散热风扇', required)
        self.assertIn('维修店', required)
        self.assertNotIn('自然角色头身比', shot['prompt'])
        self.assertNotIn('未开口角色（散热风扇', shot['prompt'])
        self.assertNotIn('散热风扇', '\n'.join(x for x in rubric['must_keep'] if '已绑定角色' in x))
        for key in ('status', 'takes', 'ref_images', 'ref_audios', 'shot_spec'):
            self.assertEqual(shot[key], original[key])

    @slot_path(shot_compiler,'recompile_shot',1)
    def test_manual_prompt_and_metadata_fallback_preserve_intent(self):
        shot = legacy_shot(); layers = shot['shot_spec'].pop('layer_kinds')
        shot['custom_prompt_override'] = True; shot['prompt'] = '导演明确指定的镜头动作'
        state = {'blueprint_layers': {key: {'kind': kind} for key, kind in layers.items()}}
        shot_compiler.recompile_shot(shot, state)
        self.assertIn('导演明确指定的镜头动作', shot['prompt'])
        self.assertFalse(any('锁定角色「散热风扇」' in x for x in shot['qc_rubric']['must_replace']))
        self.assertEqual(shot['takes'][0]['task_id'], 'original-paid-task')

    @slot_path(orchestrator,'init_run_plan',7,7)
    def test_invalid_non_character_input_is_rejected_before_persistence(self):
        for value in ({'name': 7}, {'upload_ids': 'not-a-list'}, {'name': 'x' * 4097},
                      {'upload_ids': ['upl_1234abcd'] * (MAX_INPUT_FILES + 1)},
                      {'pack_id': 'char_wrong_role'}, {}, ['wrong-shape']):
            with self.subTest(value=str(value)[:80]), patch.object(orchestrator, 'save_run_state') as save:
                with self.assertRaises(ValueError):
                    self.init_plan({'Object': value}, persist=True)
                save.assert_not_called()

    @slot_path(video_read,'_resolve_video_target',2)
    def test_generated_audit_refreshes_legacy_rubric_without_rewriting_history(self):
        (DATA / 'tmp').mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as directory, \
                patch.object(orchestrator, 'RUNS_ROOT', Path(directory)), \
                patch.object(loader, 'RUNS_ROOT', Path(directory)):
            shot = legacy_shot()
            clip = Path(directory) / 'owned.mp4'
            original = Path(directory) / 'source.mp4'
            clip.write_bytes(b'owned metadata-only fixture')
            original.write_bytes(b'owned template fixture')
            shot['takes'][0]['local_path'] = str(clip)
            shot.update(active_take_index=0, generated_local_path=str(clip), source_clip_local=str(original),
                        qc_rubric={'must_replace': ['锁定角色「散热风扇」的五官']})
            state = {'schema_version': 'video_agent.run_state/v6', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                     'run_id': 'owned_run', 'video_shots': [shot], 'qc_reports': [{'verdict': 'fail'}]}
            path = orchestrator.save_run_state(state); before = path.read_bytes()
            generated, context = video_read._resolve_video_target('owned_run', 'owned_shot', source_kind='generated')
            self.assertEqual(generated, clip)
            required = '\n'.join(context['qc_rubric']['must_replace'])
            self.assertIn('道具「散热风扇」', required)
            self.assertNotIn('锁定角色「散热风扇」', required)
            selected, source = video_read._resolve_video_target('owned_run', 'owned_shot', source_kind='source')
            self.assertEqual(selected, original)
            self.assertIsNone(source['qc_rubric'])
            self.assertEqual(path.read_bytes(), before)

    @slot_path(orchestrator,'patch_run_stage',5,3)
    def test_replace_slot_rejects_character_binding_and_keeps_atomic_history(self):
        (DATA / 'tmp').mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as directory, \
                patch.object(orchestrator, 'RUNS_ROOT', Path(directory)), \
                patch.object(orchestrator, 'load_shared_assets', return_value={}), \
                patch.object(orchestrator, 'load_adapter_policy', return_value={}), \
                patch.object(orchestrator, '_resolve_slot_character_flexible') as resolve:
            shot = legacy_shot()
            shot['duration_sec'] = 5
            shot['shot_spec']['motion_and_camera'] = '{{Object}}放在柜台上'
            layers = shot['shot_spec'].pop('layer_kinds')
            state = {'schema_version': 'video_agent.run_state/v6', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                     'run_id': 'owned_run', 'video_shots': [shot], 'plan_version': 1,
                     'blueprint_layers': {key: {'kind': kind} for key, kind in layers.items()},
                     'bound_characters': [{'pack_id': 'actor'}], 'billing_scope_version': 1,
                     'generation_auth': {'approved_scope_version': 1}}
            path = orchestrator.save_run_state(state)
            before = path.read_bytes()
            for slot, mode in (('Object', 'rewrite_prop'), ('Place', 'replace_scene')):
                with self.subTest(slot=slot), self.assertRaisesRegex(ValueError, 'scene_desc/note'):
                    orchestrator.patch_run_stage('owned_run', 'replace_slot', {
                        'slot_id': slot, 'mode': mode, 'characters': [{'name': '不能变成人物'}]})
                self.assertEqual(path.read_bytes(), before)
            resolve.assert_not_called()
            operation = {'slot_id': 'Object', 'mode': 'rewrite_prop', 'scene_desc': '白色塑料水杯'}
            with self.assertRaises(ValueError):
                orchestrator.patch_run_stage('owned_run', 'batch', {'operations': [
                    {'stage': 'replace_slot', 'payload': operation},
                    {'stage': 'replace_slot', 'payload': {'slot_id': 'Place', 'mode': 'replace_cast'}}]})
            self.assertEqual(path.read_bytes(), before)
            for _ in range(2):
                updated = orchestrator.patch_run_stage('owned_run', 'replace_slot', operation)
                result = updated['video_shots'][0]
                self.assertIn('白色塑料水杯放在柜台上', result['prompt'])
                self.assertNotIn('黑色金属外壳', result['prompt'])
                self.assertNotIn('自然角色头身比', result['prompt'])
                self.assertEqual(result['takes'], shot['takes'])
                self.assertEqual(updated['bound_characters'], state['bound_characters'])
                self.assertTrue(updated['generation_auth']['stale'])
            resolve.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
