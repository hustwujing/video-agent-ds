"""Real CLI and portable workspace quote regression; never submits a provider request."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dsh-worker'))
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from tools import Tools
from shared import agent_policy, db
from core import orchestrator
from shared.objects import ObjectStore


class GenerationQuote(unittest.TestCase):
    def test_original_character_must_bind_design_before_image_quote(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'XIAOBAI_LIBRARY_SYNC_ENABLED': '0', 'XIAOBAI_S3_BUCKET': ''}):
            root = Path(folder) / '0123456789abcdef0123456789abcdef'
            root.mkdir()
            store = ObjectStore()
            store.local = Path(folder) / 'objects'
            context = Tools({'id': 'owned', 'lease': 'fixture'}, {'id': 'turn'}, root, store=store)
            with patch.object(orchestrator, 'RUNS_ROOT', root / 'runs'):
                state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1,
                    generation_settings={role: agent_policy.effective(role, None) for role in ('image', 'video')},
                    slot_args={'lead': {'name': '蓝蓝', 'adhoc': True, 'appearance': '蓝色机器玩具'}})
                rid = state['run_id']
                sid = state['video_shots'][0]['shot_id']
                context.manifest = store.snapshot(root, portable=True)
                with self.assertRaisesRegex(ValueError, 'add_ref_image'):
                    context.quote(rid, {'phase': 'design', 'shot_ids': [sid]})
                spec = dict(design_id='portrait', prompt='蓝色机器玩具全身', role_tag='蓝蓝')
                for wrong in ({'shot_id':sid}, {'shot_ids':[sid]}, {'shot_ids':[sid], 'bind_to_shots':[sid]}):
                    with self.assertRaisesRegex(ValueError, 'bind_to_shots'):
                        orchestrator.patch_run_stage(rid, 'add_ref_image', {**spec, **wrong})
                bound = orchestrator.patch_run_stage(rid, 'add_ref_image', dict(spec, bind_to_shots=[sid]))
                self.assertEqual(len(bound['design_image_stage']), 1)
                self.assertIn('design:portrait', [r.get('stage_ref') for r in bound['video_shots'][0]['ref_images']])
                context.manifest = store.snapshot(root, portable=True)
                with self.assertRaisesRegex(ValueError, 'design_id'):
                    context.quote(rid, {'phase': 'design', 'shot_ids': [sid]})
                quote = self.observed_quote(context, root, rid, 'design', 'portrait')
                self.assertEqual(quote['estimated_credits'], 60)

    def observed_quote(self, context, root, rid, phase, target):
        from scripts.real_machine_hooks import DirectToolEvidence
        path = root / 'runs' / rid / 'run_state.json'
        original = path.read_bytes()
        with DirectToolEvidence(self._testMethodName, {'execution_id': db.ident()}) as evidence, \
                patch.object(context, 'cli', wraps=context.cli) as cli:
            quote = evidence.call('generation.quote',
                lambda: context.quote(rid, {'phase': phase, 'shot_ids': [target]}),
                lambda result: dict(result_category='image_quote', result_count=len(result['items'])))
            def commands():
                names = [call.args[0][0] for call in cli.call_args_list]
                self.assertEqual(names, ['run-get','run-generation'])
                return {'matched_count': len(names)}
            def dry():
                calls = [c for c in cli.call_args_list if c.args[0][0] == 'run-generation']
                self.assertEqual(len(calls), 1)
                self.assertIn('--dry-run', calls[0].args[0])
                self.assertEqual(path.read_bytes(), original)
                return {'submit_count': sum('--dry-run' not in c.args[0] for c in calls)}
            def identity():
                self.assertEqual([i['id'] for i in quote['items']], [target])
                self.assertGreater(quote['estimated_credits'], 0)
                return {'result_count': len(quote['items'])}
            evidence.assertion('dedicated_tools_first', commands)
            evidence.assertion('no_duplicate_side_effects', dry)
            evidence.assertion('original_identity_preserved', identity)
            return quote

    def test_old_budget_snapshot_is_recomputed_without_changing_original_plan(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'XIAOBAI_LIBRARY_SYNC_ENABLED': '0', 'XIAOBAI_S3_BUCKET': ''}):
            root = Path(folder) / '0123456789abcdef0123456789abcdef'
            root.mkdir()
            store = ObjectStore()
            store.local = Path(folder) / 'objects'
            with patch.object(orchestrator, 'RUNS_ROOT', root / 'runs'):
                state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1)
                rid = state['run_id']
                state = orchestrator.patch_run_stage(rid, 'add_ref_image', {
                    'title': '道具', 'prompt': 'A blue ceramic vase', 'bind_to_shots': 'all'})
                design = state['design_image_stage'][0]
                budget = orchestrator.estimate_plan_credits(state)
                state['budget'].pop('image_per_task')
                state['budget']['rate_per_video_sec'] = 0
                orchestrator.save_run_state(state)
            context = Tools({'id': 'owned', 'lease': 'fixture'}, {'id': 'turn'}, root, store=store)
            context.manifest = store.snapshot(root, portable=True)
            original = (root / 'runs' / rid / 'run_state.json').read_bytes()
            viewed = context.cli(['run-get', '--run-id', rid], root)
            self.assertEqual(viewed['budget'], budget)
            quote = self.observed_quote(context, root, rid, 'design', design['design_id'])
            self.assertEqual(quote['estimated_credits'], budget['image_per_task'])
            self.assertEqual((root / 'runs' / rid / 'run_state.json').read_bytes(), original)

    def test_completed_image_repair_is_priced_as_a_new_image(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'XIAOBAI_LIBRARY_SYNC_ENABLED': '0', 'XIAOBAI_S3_BUCKET': ''}):
            root = Path(folder) / '0123456789abcdef0123456789abcdef'
            root.mkdir()
            store = ObjectStore()
            store.local = Path(folder) / 'objects'
            with patch.object(orchestrator, 'RUNS_ROOT', root / 'runs'):
                state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1)
                rid = state['run_id']
                state = orchestrator.patch_run_stage(rid, 'add_ref_image', {
                    'title': '道具', 'prompt': 'A blue ceramic vase', 'bind_to_shots': 'all'})
                design = state['design_image_stage'][0]
                design.update(status='completed', result_url='https://example.invalid/original.png')
                orchestrator.save_run_state(state)
                budget = orchestrator.estimate_plan_credits(state)
            self.assertEqual(budget['design_image_pending'], 0)
            self.assertGreater(budget['image_per_task'], 0)
            context = Tools({'id': 'owned', 'lease': 'fixture'}, {'id': 'turn'}, root, store=store)
            context.manifest = store.snapshot(root, portable=True)
            original = (root / 'runs' / rid / 'run_state.json').read_bytes()
            quote = self.observed_quote(context, root, rid, 'repair', design['design_id'])
            self.assertEqual(quote['estimated_credits'], budget['image_per_task'])
            self.assertEqual(quote['items'], [{'id': design['design_id'], 'name': '参考图',
                                               'credits': budget['image_per_task'],
                                               'image_settings':{'aspect_ratio':'16:9','image_resolution':'2K',
                                                                 'image_quality':'high'}}])
            self.assertEqual((root / 'runs' / rid / 'run_state.json').read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
