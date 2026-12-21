"""Offline declaration/dispatcher contract; no model or real-machine acceptance claim."""
import ast
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dsh-worker'))
import tools


class AfterInjection(Exception):
    """Stop at the existing metadata boundary before any CLI or filesystem action."""


class StoryboardInjectionContract(unittest.TestCase):
    def test_reference_images_declaration_matches_input_checks(self):
        from shared import storyboards
        import json
        tool = next(x for x in tools.SCHEMAS if x['name'] == 'director_storyboard_a2a')
        images = tool['inputSchema']['properties']['reference_images']
        self.assertEqual(images['maxItems'], 4)
        item = images['items']
        self.assertEqual((item['minProperties'], item['maxProperties']), (1, 1))
        self.assertFalse(item['additionalProperties'])
        self.assertEqual(set(item['properties']), {'asset_id','path'})
        for field in item['properties'].values():
            self.assertEqual((field['type'], field['minLength']), ('string', 1))
        for surface in (tool['description'], ROOT.joinpath('dsh-worker/director.md').read_text(),
                        ROOT.joinpath('dsh-worker/runtime.py').read_text()):
            for name in ('reference_images','asset_id','path'):
                self.assertIn(name, surface)
        cur = MagicMock()
        ref = {'size': 144}
        parent = {'id':'a'*32, 'workspace':json.dumps({'shots/sky.png':ref})}
        asset = {'asset_id':'c'*32}
        path = {'path':'shots/sky.png'}
        for wrong in ({}, None, 'photo', {'path':''}, {'url':'private'},
                      {**path, **asset}, {**asset,'name':'private'}, {'asset_id':7}):
            with self.assertRaisesRegex(ValueError, r'reference_images\[1\].*asset_id.*path') as caught:
                storyboards.reference_inputs(cur, parent, {'reference_images':[asset,wrong]})
            self.assertNotIn('private', str(caught.exception))
        with self.assertRaisesRegex(ValueError,'最多 4'):
            storyboards.reference_inputs(cur, parent, {'reference_images':[asset]*5})
        cur.execute.assert_not_called()
        cur.fetchall.return_value = [dict(id=asset['asset_id'],name='forest.jpg',media_type='image/jpeg',
                                          object_ref=json.dumps(ref))]
        result = storyboards.reference_inputs(cur, parent, {'reference_images':[asset,path]})
        self.assertEqual([r['name'] for r in result], ['forest.jpg','shots/sky.png'])
        cur.execute.assert_called_once()

    def test_advertised_tools_and_actual_director_prompts_name_exact_exclusion(self):
        descriptions = {row['name']: row['description'] for row in tools.SCHEMAS}
        policy = next(ast.literal_eval(node.value) for node in ast.parse(
            (ROOT / 'dsh-worker/runtime.py').read_text()).body
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == 'POLICY' for target in node.targets))
        texts = {name: descriptions[name] for name in
                 ('plan_init', 'plan_patch', 'director_storyboard_a2a')}
        texts.update(director=(ROOT / 'dsh-worker/director.md').read_text(), policy=policy)
        for name, text in texts.items():
            with self.subTest(surface=name):
                # Explicit field omission matters: "do not copy large shot lists"
                # previously left summaries and empty containers ambiguous.
                self.assertIn('必须省略', text)
                for field in ('script_shots', 'script_doc', 'staging_bible',
                              'storyboard_task_id', 'storyboard_revision'):
                    self.assertIn(field, text)
                self.assertIn('包括 null、空对象和空数组', text)
                if name in ('plan_init', 'director', 'policy'):
                    for field in ('present_slots', 'required_asset_slots', '列表为空时省略 slots'):
                        self.assertIn(field, text)
                if name != 'plan_init':
                    self.assertIn('stage="script"', text)
                    self.assertIn('payload={}', text)
                    self.assertIn('单独提交', text)

    def invoke(self, name, args, *, stop_after_injection=False):
        dispatcher = tools.Tools.__new__(tools.Tools)
        dispatcher.cid, dispatcher.lease, dispatcher.turn = 'c' * 32, 'l' * 32, 't' * 32
        dispatcher.restore_metadata = MagicMock(side_effect=AfterInjection)
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        with ExitStack() as stack:
            stack.enter_context(patch.object(tools.db, 'tx')).return_value.__enter__.return_value = cursor
            stack.enter_context(patch.object(tools.db, 'fence', return_value={'workspace': {}}))
            from test_generation_settings import settings
            stack.enter_context(patch('shared.generation_settings.resolve', return_value=settings()))
            stack.enter_context(patch('shared.media.active_media', return_value=False))
            stack.enter_context(patch('shared.research_selection.require_plan', return_value=None))
            stack.enter_context(patch('shared.storyboards.read', return_value={'revision': 2}))
            stack.enter_context(patch('storyboard.Runtime.completed', return_value=({
                'script_shots': [{'shot_id': 'original'}], 'script_doc': {}, 'staging_bible': {}},None)))
            cli = stack.enter_context(patch.object(tools, 'run_cli', side_effect=AssertionError('No CLI permitted')))
            try:
                tools.Tools.plan(dispatcher, name, 'owned_run', args)
            finally:
                cli.assert_not_called()
                if stop_after_injection:
                    dispatcher.restore_metadata.assert_called_once_with({}, 'owned_run')
                else:
                    dispatcher.restore_metadata.assert_not_called()

    def task_args(self):
        return {'storyboard_task_id': 'a' * 32, 'storyboard_revision': 2}

    def test_original_dispatcher_rejects_conflicting_fields_even_when_empty(self):
        for field in ('script_shots', 'script_doc', 'staging_bible'):
            for value in (None, {}, [], '', {'title': 'manual'}):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(
                        ValueError, '不要同时手写分镜、创作概要或场景布局'):
                    self.invoke('plan_init', {**self.task_args(), field: value})

    def test_revision_requires_script_stage_and_empty_payload(self):
        for stage, payload in (('script', None), ('script', []), ('script', ''), ('script_doc', {}), ('script', {'items': []}),
                               ('script', {'script_doc': {}})):
            with self.subTest(stage=stage, payload=payload), self.assertRaisesRegex(
                    ValueError, '仅支持 stage=script、payload={}'):
                self.invoke('plan_patch', {**self.task_args(), 'stage': stage, 'payload': payload})

    def test_documented_init_and_revision_reach_next_boundary(self):
        for name, args in (('plan_init', self.task_args()), ('plan_patch', {
                **self.task_args(), 'stage': 'script', 'payload': {}})):
            with self.subTest(name=name), self.assertRaises(AfterInjection):
                self.invoke(name, args, stop_after_injection=True)


if __name__ == '__main__':
    unittest.main()
