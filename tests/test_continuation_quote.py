"""Real Tools.quote and CLI with owned metadata/object fixtures; no paid calls."""
from contextlib import ExitStack
from copy import deepcopy
import json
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
from core import executor, orchestrator
from shared.objects import ObjectStore


class ContinuationQuote(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {
            'XIAOBAI_LIBRARY_SYNC_ENABLED': '0', 'XIAOBAI_S3_BUCKET': ''}))
        self.root = folder / ('a' * 32); self.root.mkdir()
        self.stack.enter_context(patch.object(orchestrator, 'RUNS_ROOT', self.root / 'runs'))
        self.state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=2)
        self.rid = self.state['run_id']; self.rdir = self.root / 'runs' / self.rid
        parent, child = self.state['video_shots']
        self.parent, self.child = parent['shot_id'], child['shot_id']
        child['continue_from_shot'] = self.parent
        self.original = self.rdir / 'generated' / 'original.mp4'
        self.original.parent.mkdir(); self.original.write_bytes(b'owned immutable original; quote must not decode')
        parent.update(status='completed', active_take_index=0, takes=[{
            'take_id': self.parent + '_v1', 'version': 1, 'task_id': 'original-paid-task',
            'media_job_id': 'b' * 32, 'local_path': str(self.original),
            'result_url': 'https://fixture.invalid/original.mp4'}])
        self.store = ObjectStore(); self.store.local = folder / 'objects'
        self.context = Tools({'id': 'owned', 'lease': 'fixture'}, {'id': 'turn'}, self.root, store=self.store)
        self.raw = []
        original_cli = self.context.cli
        def cli(command, root, **kwargs):
            result = original_cli(command, root, **kwargs)
            if command[0] == 'run-generation':
                self.raw.append(result)
                self.assertFalse((root / 'runs' / self.rid / 'generated' / 'original.mp4').exists())
                self.assertFalse((root / 'runs' / self.rid / 'preprocessed').exists())
            return result
        self.context.cli = cli
        self.save()

    def save(self):
        orchestrator.save_run_state(self.state)
        self.context.manifest = self.store.snapshot(self.root, portable=True)

    def quote(self, targets=None):
        return self.context.quote(self.rid, {'phase': 'batch', 'shot_ids': targets or [self.child]})

    def test_external_completed_parent_quote_uses_only_metadata(self):
        before = (self.rdir / 'run_state.json').read_bytes()
        quote = self.quote()
        self.assertTrue(self.raw[-1]['ok'], self.raw[-1]['video_results'])
        self.assertEqual([item['id'] for item in quote['items']], [self.child])
        self.assertGreater(quote['estimated_credits'], 0)
        self.assertEqual((self.rdir / 'run_state.json').read_bytes(), before)
        self.assertEqual(self.original.read_bytes(), b'owned immutable original; quote must not decode')

    def test_same_batch_pending_parent_is_estimated_without_inventing_take(self):
        self.state['video_shots'][0].update(status='pending', takes=[], active_take_index=None)
        self.save(); before = deepcopy(self.state)
        quote = self.quote([self.parent, self.child])
        self.assertTrue(self.raw[-1]['ok'], self.raw[-1]['video_results'])
        self.assertEqual({item['id'] for item in quote['items']}, {self.parent, self.child})
        self.assertEqual(orchestrator.load_run_state(self.rid), before)

    def test_failed_route_is_not_a_priceable_result(self):
        self.state['video_shots'][1]['adapter_routes'] = {}
        self.save()
        with self.assertRaises((ValueError, executor.OperationError)):
            self.quote()

    def test_external_parent_missing_or_wrong_take_never_quotes(self):
        original = deepcopy(self.state['video_shots'][0])
        variants = [dict(status='pending'), dict(status='cancelled'), dict(active_take_index=9),
                    dict(takes=[]), dict(takes=[{**original['takes'][0], 'task_id': None}]),
                    dict(takes=[{**original['takes'][0], 'version': 0}]),
                    dict(takes=[{**original['takes'][0], 'local_path': '/outside/original.mp4'}])]
        for delta in variants:
            with self.subTest(delta=list(delta)):
                self.state['video_shots'][0] = {**deepcopy(original), **delta}; self.save()
                with self.assertRaises((ValueError, executor.OperationError)):
                    self.quote()

    def test_original_object_manifest_is_required_without_fetching_it(self):
        name = self.original.relative_to(self.root).as_posix()
        for ref in (None, {'sha256': 'bad', 'size': 47}, {'sha256': 'a' * 64, 'size': 0}):
            with self.subTest(ref=ref):
                self.save()
                if ref is None:self.context.manifest.pop(name)
                else:self.context.manifest[name] = ref
                with self.assertRaisesRegex(ValueError, '原文件摘要或字节'):
                    self.quote()

    def test_missing_parent_and_source_reference_are_rejected(self):
        child = self.state['video_shots'][1]
        child['continue_from_shot'] = 'missing'; self.save()
        with self.assertRaises((ValueError, executor.OperationError)):self.quote()
        child['continue_from_shot'] = self.parent
        child['requires_source_video'] = True
        for field in ('source_clip_local', 'source_clip_asset_id', 'uploaded_clip_url'):child.pop(field, None)
        self.save()
        with self.assertRaisesRegex(executor.OperationError, '缺少必需参考素材'):
            self.quote()

    def test_same_batch_failed_parent_blocks_child_and_rejects_whole_quote(self):
        parent = self.state['video_shots'][0]
        parent.update(status='pending', takes=[], active_take_index=None, adapter_routes={})
        self.save()
        with self.assertRaisesRegex(executor.OperationError, '失败 2 项'):
            self.quote([self.parent, self.child])
        self.assertNotIn(self.child, [row['shot_id'] for row in self.raw[-1]['video_results']
                                      if row['status'] == 'completed'])

    def test_quote_rejects_partial_duplicate_and_untrusted_error_body(self):
        self.quote()
        raw = deepcopy(self.raw[-1]); state = self.context.cli(['run-get', '--run-id', self.rid], self.root)
        for change in (
                {'video_results': []},
                {'video_results': raw['video_results'] * 2},
                {'video_results': [{**raw['video_results'][0], 'shot_id': 'unknown'}]},
                {'ok': False, 'video_results': [{'shot_id': self.child, 'status': 'failed',
                    'error': {'code': 'UPSTREAM_BODY', 'message': 'PRIVATE_PROVIDER_BODY'}}]}):
            with self.subTest(change=list(change)), patch.object(self.context, 'cli', side_effect=[state, {**raw, **change}]):
                with self.assertRaises((ValueError, executor.OperationError)) as caught:self.quote()
                self.assertNotIn('PRIVATE_PROVIDER_BODY', str(caught.exception))

    def test_quote_does_not_change_scope_or_consent_and_actual_execution_requires_original(self):
        from shared import generation_scope
        prepare = lambda: generation_scope.prepare(self.state, self.context.manifest, self.root)
        frozen = generation_scope.freeze(prepare(), 'video', 'batch', [self.child])
        self.state['generation_auth'] = {'fixture_history': 'consumed-parent-only'}; self.save()
        self.quote()
        self.assertEqual(orchestrator.load_run_state(self.rid)['generation_auth'], self.state['generation_auth'])
        self.assertTrue(generation_scope.matches(prepare(), frozen))
        self.state['video_shots'][0]['takes'][0]['task_id'] = 'another-original'
        self.assertFalse(generation_scope.matches(prepare(), frozen))
        child = self.state['video_shots'][1]
        with patch.object(executor, 'extract_tail_frame', side_effect=AssertionError('quote extracted video')), \
                patch.object(executor, 'upload_asset_cached', side_effect=AssertionError('quote uploaded')):
            self.assertEqual(executor._continuation_inputs(self.rid, self.rdir, child, self.state, None, True), child)
        self.original.unlink()
        with self.assertRaisesRegex(ValueError, '原文件未就绪'):
            executor._continuation_inputs(self.rid, self.rdir, child, self.state, None, False)

    def test_actual_execution_rejects_changed_source_sha(self):
        from shared.video_continuation import selected_take
        child = self.state['video_shots'][1]
        take = selected_take(self.state['video_shots'][0])
        child['continuation_binding'] = {'media_job_id': 'c' * 32,
            'source_take': {**take, 'local_path': self.original.relative_to(self.rdir).as_posix()},
            'source_sha256': '0' * 64}
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': 'c' * 32}), \
                patch.object(executor, 'extract_tail_frame', side_effect=AssertionError('changed source extracted')), \
                self.assertRaisesRegex(ValueError, '禁止换源'):
            executor._continuation_inputs(self.rid, self.rdir, child, self.state, None, False)


if __name__ == '__main__':
    unittest.main()
