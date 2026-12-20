"""Owned MySQL, object store and actual compiler processes; no paid calls."""
import json
import unittest
from todos_script_evidence import script_tools

import check_real_machine_expansion as lab
import check_post_audio_tools as tool_fixture
from shared import db, interactions, library_paths, script_confirmation


class ScriptTools(lab.RealMySQL):
    setUp = tool_fixture.PostAudioTools.setUp
    tool = tool_fixture.PostAudioTools.tool
    workspace = tool_fixture.PostAudioTools.workspace

    def seed(self, **overrides):
        state = json.loads((self.media_fixture.run_root / 'run_state.json').read_text())
        state.update(overrides)
        self.media_fixture.execute('''
from core.orchestrator import _recompute_summary, save_run_state
save_run_state(_recompute_summary(args['state']))
print('{}')
''', state=state)
        state = json.loads((self.media_fixture.run_root / 'run_state.json').read_text())
        manifest = self.store.snapshot(self.media_fixture.run_root.parent.parent, portable=True)
        prepared = script_confirmation.prepare(state)
        with db.tx() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (self.cid,))
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s', (db.encode(manifest), self.cid))
            from shared.workspace_projection import replace
            replace(cur, self.cid, manifest)
            script_confirmation.sync(cur, self.cid, prepared)
        return prepared

    @script_tools('ask_user respond plan_patch ask_user plan_patch ask_user run_get respond run_get', [2])
    def test_persisted_card_edit_compiles_once_then_requires_new_confirmation(self):
        original = self.seed()
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('first')
            card = tool.ask_user({'gate_type': 'script_confirm', 'title': '确认剧本', 'run_id': self.run})
            with db.tx() as cur:
                accepted = interactions.respond(cur, self.cid, self.uid, card['id'], {
                    'request_id': db.ident(), 'revision': 1, 'action': 'edit', 'script_edits': {'title': '雨后重逢'}})
                cur.execute('SELECT payload FROM turns WHERE id=%s', (accepted['turn_id'],))
                request = db.decode(cur.fetchone()['payload'])
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
                cur.execute("UPDATE turns SET status='running' WHERE id=%s", (accepted['turn_id'],))
                cur.execute("UPDATE conversations SET director_turn_id=%s WHERE id=%s", (accepted["turn_id"],self.cid))
            self.tid = accepted['turn_id']
            updated = self.tool('edit').interaction_edit(request)
            self.assertNotEqual(updated['id'], card['id'])
            self.assertEqual(updated['script_doc']['title'], '雨后重逢')
            before = self.workspace()
            replay = self.tool('replay').interaction_edit(request)
            self.assertEqual(replay['id'], updated['id'])
            self.assertEqual(before, self.workspace())
            with db.tx() as cur:
                current = script_confirmation.read(cur, self.cid, self.run)
                self.assertFalse(current['script_confirmed'])
                self.assertEqual(current['version_number'], 2)
                self.assertNotEqual(current['plan_version'], original['content_hash'])
            model = self.tool('view').call('run_get', {'run_id': self.run})
            self.assertFalse(model['script_confirmed'])
            self.assertEqual(model['script_doc']['title'], '雨后重逢')
            with db.tx() as cur:
                interactions.respond(cur, self.cid, self.uid, updated['id'], {
                    'request_id': db.ident(), 'revision': 1, 'action': 'confirm'})
            self.assertTrue(self.tool('confirmed').call('run_get', {'run_id': self.run})['script_confirmed'])

    @script_tools('plan_patch plan_patch', [2])
    def test_old_edit_cannot_overwrite_new_compiled_plan(self):
        original = self.seed()
        with library_paths.bound(self.folder / 'templates'):
            self.tool('newer').call('plan_patch', {'run_id': self.run, 'stage': 'script_doc', 'payload': {'title': '新版'}})
            before = self.workspace()
            with self.assertRaisesRegex(ValueError, '剧本已更新'):
                self.tool('late').call('plan_patch', {'run_id': self.run, 'stage': 'script_doc',
                    'payload': {'title': '旧修改'}, 'script_version': original['content_hash']})
            self.assertEqual(before, self.workspace())

    @script_tools('request_approval', [1])
    def test_partial_post_scope_is_rejected_before_creating_unusable_approval(self):
        self.seed()
        with library_paths.bound(self.folder / 'templates'):
            with self.assertRaisesRegex(ValueError, '整片范围.*shot_ids'):
                self.tool('partial-post').call('request_approval', {'run_id': self.run,
                    'phase': 'post', 'summary': '合成', 'shot_ids': ['shot_01']})
        with db.tx() as cur:
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    @script_tools(' '.join(['confirm_fixture_script'] * 5), [1])
    def test_paid_stage_fixture_requires_owned_account_lease_and_current_workspace(self):
        from run_real_material_shoot import confirm_fixture_script
        from unittest.mock import patch
        self.enterContext(patch('run_real_material_shoot.ObjectStore',return_value=self.store))
        self.seed()
        state = json.loads((self.media_fixture.run_root / 'run_state.json').read_text())
        manifest = self.workspace()
        case = {'cid': self.cid, 'uid': self.uid, 'lease': self.lease}
        with self.assertRaisesRegex(RuntimeError, 'test account'):
            confirm_fixture_script(case, state, manifest)
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s', ('real-material-' + self.uid[:12], self.uid))
        for invalid_case, invalid_manifest in (({**case, 'uid': db.ident()}, manifest),
                                               ({**case, 'lease': db.ident()}, manifest), (case, {})):
            with self.assertRaisesRegex(RuntimeError, 'exact plan workspace'):
                confirm_fixture_script(invalid_case, state, invalid_manifest)
        confirm_fixture_script(case, state, manifest)
        with db.tx() as cur:
            self.assertTrue(script_confirmation.read(cur, self.cid, self.run)['script_confirmed'])
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    @script_tools('plan_init run_get plan_init run_get', [1,1])
    def test_plan_init_actual_cli_keeps_free_and_blended_script_summary(self):
        from shared.settings import ROOT
        (self.folder / 'templates/platform/model_adapter_policy.json').write_bytes(
            (ROOT / 'templates/platform/model_adapter_policy.json').read_bytes())
        with library_paths.bound(self.folder / 'templates'):
            for index, args in enumerate(({'blueprint': 'free_create', 'topic': '雨后的街道', 'max_shots': 1},
                    {'segments': [{'blueprint_id': 'free_create', 'topic': '湖畔', 'max_shots': 1},
                                  {'blueprint_id': 'free_create', 'topic': '树林', 'max_shots': 1}]})):
                with self.subTest(kind=index):
                    tool = self.tool('init' + str(index))
                    result = tool.call('plan_init', {**args, 'script_doc': {'title': '保留模板二字与 {{原文}}',
                        'concept_direction': '创作方向' * 100, 'highlights': ['两个自然场景']}})
                    rid = result.get('run_id') or result['view']['run_id']
                    view = tool.call('run_get', {'run_id': rid})
                    self.assertEqual(view['script_doc']['title'], '保留模板二字与 {{原文}}')
                    self.assertEqual(view['script_doc']['concept_direction'], '创作方向' * 100)
                    self.assertFalse(view['script_confirmed'])

    @script_tools('plan_init plan_init plan_init run_get', [1])
    def test_declared_script_summary_fields_compile_after_specific_correction(self):
        from tools import BY_NAME
        from shared.settings import ROOT
        from shared.errors import OperationError
        schema = BY_NAME['plan_init']['properties']['script_doc']
        self.assertFalse(schema['additionalProperties'])
        fields = schema['properties']
        self.assertEqual(fields['highlights']['items']['type'], 'string')
        self.assertEqual(set(fields['video_specs']['properties']), {'task_type', 'style_name', 'tone'})
        self.assertFalse(fields['video_specs']['additionalProperties'])
        (self.folder / 'templates/platform/model_adapter_policy.json').write_bytes(
            (ROOT / 'templates/platform/model_adapter_policy.json').read_bytes())
        tool = self.tool('summary-correction')
        before = self.workspace()
        args = {'blueprint': 'free_create', 'topic': '雨后街道', 'max_shots': 1}
        with library_paths.bound(self.folder / 'templates'):
            for doc, field in (({'highlights': '应为数组'}, 'highlights'),
                               ({'video_specs': {'duration': 6}}, 'video_specs')):
                with self.assertRaises(OperationError) as caught:
                    tool.call('plan_init', {**args, 'script_doc': doc})
                self.assertEqual(caught.exception.failure.code, 'invalid_input')
                self.assertEqual(caught.exception.failure.side_effect_state, 'none')
                self.assertIn(field, caught.exception.failure.message)
                self.assertEqual(tool.tool_correction_failures['plan_init'], 1 if field == 'highlights' else 2)
                self.assertEqual(self.workspace(), before)
            summary = {'title': '雨后', 'concept_direction': '行人走过街角', 'highlights': ['自然光'],
                       'tone': '平静', 'video_specs': {'task_type': '短片', 'style_name': '写实', 'tone': '温暖'}}
            result = tool.call('plan_init', {**args, 'script_doc': summary})
            rid = result.get('run_id') or result['view']['run_id']
            view = tool.call('run_get', {'run_id': rid})
        self.assertEqual(view['script_doc']['highlights'], summary['highlights'])
        self.assertEqual(view['script_doc']['video_specs']['style_name'], '写实')
        self.assertFalse(view['script_confirmed'])
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    @script_tools('plan_patch', [2])
    def test_compiled_dialogue_subtitles_and_original_paid_take_survive(self):
        from check_non_character_slots import legacy_shot
        shot = legacy_shot()
        shot.update(duration_sec=5, title='街角相遇', generation_mode='多图配干声重拍')
        original = self.seed(video_shots=[shot], subtitles=[{'shot_id': shot['shot_id'], 'text': shot['dialogue_text']}])
        dialogue = '顾客：请保留 char_literal 和 {{原句}}。'
        with library_paths.bound(self.folder / 'templates'):
            self.tool('dialogue').call('plan_patch', {'run_id': self.run, 'stage': 'script_doc',
                'payload': {'shots_outline': [{'shot_id': shot['shot_id'], 'dialogue': dialogue}]},
                'script_version': original['content_hash']})
        root = self.folder / 'checked'; self.store.hydrate(self.workspace(), root, portable=True)
        current = json.loads((root / 'runs' / self.run / 'run_state.json').read_text())
        self.assertEqual(current['video_shots'][0]['dialogue_text'], dialogue)
        self.assertEqual(current['video_shots'][0]['dialogue_lines'], [
            {'speaker':'顾客', 'text':'请保留 char_literal 和 {{原句}}。'}])
        self.assertEqual(current['video_shots'][0]['shot_spec']['dialogue_lines'],
                         current['video_shots'][0]['dialogue_lines'])
        self.assertIn(dialogue, current['video_shots'][0]['prompt'])
        self.assertEqual(current['script_doc']['shots_outline'][0]['dialogue'], dialogue)
        self.assertEqual(current['subtitles'][0]['text'], dialogue)
        self.assertEqual(current['video_shots'][0]['takes'], shot['takes'])
        self.assertEqual(current['video_shots'][0]['status'], 'pending_repair')
        self.assertTrue(current['video_shots'][0]['needs_regen'])
        self.assertEqual(current['summary']['completed_generate_shots'], 0)
        self.assertEqual(current['billing_scope_version'], 7)

    @script_tools('request_approval', [1])
    def test_stale_take_blocks_post_approval_and_actual_assembler(self):
        from check_non_character_slots import legacy_shot
        shot = legacy_shot()
        shot.update(duration_sec=5, title='旧成品', needs_regen=True,
                    generated_local_path=str(self.media_fixture.clip))
        self.seed(video_shots=[shot])
        with library_paths.bound(self.folder / 'templates'):
            with self.assertRaisesRegex(ValueError, '重拍'):
                self.tool('stale-post').call('request_approval', {'run_id':self.run,'phase':'post','summary':'合片'})
        result = self.media_fixture.execute('''
from core.post_assemble import post_assemble
try:
    post_assemble(args['run'], fallback_to_source_clips=True)
except ValueError as exc:
    print(json.dumps({'rejected':str(exc)}))
else:
    print('{}')
''')
        self.assertIn('重拍', result.get('rejected', ''))

    @script_tools('plan_patch', [1])
    def test_script_doc_cannot_silently_change_voice_binding(self):
        from check_non_character_slots import legacy_shot
        from shared.errors import OperationError
        shot = legacy_shot(); shot.update(duration_sec=5, title='保留原声音')
        self.seed(video_shots=[shot]); before = self.workspace()
        with library_paths.bound(self.folder / 'templates'), self.assertRaises(OperationError):
            self.tool('voice').call('plan_patch', {'run_id':self.run, 'stage':'script_doc',
                'payload':{'shots_outline':[{'shot_id':shot['shot_id'], 'dialogue':'店主：换个角色说。'}]}})
        self.assertEqual(self.workspace(), before)

    @script_tools('plan_patch plan_patch', [1])
    def test_model_cannot_bypass_script_batch_through_document_or_batch_wrapper(self):
        from unittest.mock import patch
        from tools import Tools
        from shared.runtime_config import value
        self.seed(); before = self.workspace()
        rows = [{'shot_id':'s' + str(i), 'dialogue':'原文'} for i in range(3)]
        cases = [('script_doc', {'shots_outline':rows}), ('batch', {'operations':[
            {'stage':'script_doc','payload':{'shots_outline':rows[:2]}},
            {'stage':'script_doc','payload':{'shots_outline':rows[2:]}}]})]
        for i, (stage, payload) in enumerate(cases):
            with library_paths.bound(self.folder / 'templates'), patch('tools.configured',
                    side_effect=lambda name: 2 if name == 'DSH_SCRIPT_PATCH_BATCH_SIZE' else value(name)):
                with self.assertRaisesRegex(ValueError, '最多包含 2'):
                    self.tool('batch' + str(i)).call('plan_patch', {'run_id':self.run,'stage':stage,'payload':payload})
            self.assertEqual(self.workspace(), before)
        with self.assertRaises(ValueError): Tools.script_patch_items('batch', {'operations':[{'stage':'batch'}]})

    @script_tools('ask_user respond plan_patch ask_user', [2])
    def test_persisted_user_edit_is_atomic_above_model_batch_limit(self):
        from unittest.mock import patch
        from check_non_character_slots import legacy_shot
        from shared.runtime_config import value
        shots = []
        for i in range(3):
            shot = legacy_shot(); shot.update(shot_id='shot_' + str(i), duration_sec=5, title='原镜头')
            shots.append(shot)
        self.seed(video_shots=shots)
        with library_paths.bound(self.folder / 'templates'):
            card = self.tool('user-card').ask_user({'gate_type':'script_confirm','title':'确认','run_id':self.run})
            edits = {'shots_outline':[{'shot_id':shot['shot_id'],'dialogue':'顾客：改好的原文。'} for shot in shots]}
            with db.tx() as cur:
                accepted = interactions.respond(cur, self.cid, self.uid, card['id'], {
                    'request_id':db.ident(),'revision':1,'action':'edit','script_edits':edits})
                cur.execute('SELECT payload FROM turns WHERE id=%s', (accepted['turn_id'],))
                request = db.decode(cur.fetchone()['payload'])
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
                cur.execute("UPDATE turns SET status='running' WHERE id=%s", (accepted['turn_id'],))
                cur.execute("UPDATE conversations SET director_turn_id=%s WHERE id=%s", (accepted["turn_id"],self.cid))
            self.tid = accepted['turn_id']
            with patch('tools.configured', side_effect=lambda name: 2 if name == 'DSH_SCRIPT_PATCH_BATCH_SIZE' else value(name)):
                updated = self.tool('user-edit').interaction_edit(request)
            self.assertEqual([row['dialogue'] for row in updated['script_doc']['shots_outline']], ['顾客：改好的原文。'] * 3)
            with db.tx() as cur:
                self.assertEqual(script_confirmation.read(cur, self.cid, self.run)['version_number'], 2)

    # The second seed replaces the successful edit with a fresh v1 before the rejection.
    @script_tools('plan_patch run_get plan_patch', [1])
    def test_manual_prompt_dialogue_is_replaced_or_rejected_without_partial_publish(self):
        from check_non_character_slots import legacy_shot
        shot = legacy_shot()
        shot.update(duration_sec=5, title='商品问价', generation_mode='多图配干声重拍', custom_prompt_override=True,
                    prompt='角色站在柜台边。\n顾客：多少钱？\n镜头拉远。')
        original = self.seed(video_shots=[shot])
        with library_paths.bound(self.folder / 'templates'):
            self.tool('manual').call('plan_patch', {'run_id': self.run, 'stage': 'script_doc',
                'payload': {'shots_outline': [{'shot_id': shot['shot_id'], 'dialogue': '顾客：今天打折吗？'}]},
                'script_version': original['content_hash']})
            model = self.tool('manual-get').call('run_get', {'run_id': self.run})
            self.assertEqual(model['video_shots'][0]['prompt'], '角色站在柜台边。\n顾客：今天打折吗？\n镜头拉远。')
        shot['prompt'] = '导演独立演绎说明，台词另有约定。'
        self.seed(video_shots=[shot])
        before = self.workspace()
        from shared.errors import OperationError
        with library_paths.bound(self.folder / 'templates'), self.assertRaises(OperationError):
            self.tool('ambiguous').call('plan_patch', {'run_id': self.run, 'stage': 'script_doc',
                'payload': {'title': '不应部分保存', 'shots_outline': [{'shot_id': shot['shot_id'], 'dialogue': '新台词'}]}})
        self.assertEqual(self.workspace(), before)


if __name__ == '__main__': unittest.main(verbosity=2)
