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
from core import orchestrator
from shared.objects import ObjectStore


class GenerationQuote(unittest.TestCase):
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
            quote = context.quote(rid, {'phase': 'design', 'shot_ids': [design['design_id']]})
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
            quote = context.quote(rid, {'phase': 'repair', 'shot_ids': [design['design_id']]})
            self.assertEqual(quote['estimated_credits'], budget['image_per_task'])
            self.assertEqual(quote['items'], [{'id': design['design_id'], 'name': '参考图',
                                               'credits': budget['image_per_task'],
                                               'image_settings':{'aspect_ratio':'16:9','image_resolution':'2K',
                                                                 'image_quality':'high'}}])
            self.assertEqual((root / 'runs' / rid / 'run_state.json').read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
