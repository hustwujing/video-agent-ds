"""Original generation inputs: real bounded transfer helper and owned local objects."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import generation_inputs, provider
from shared.objects import ObjectStore
from shared.errors import OperationError


class GenerationInputs(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': ''}))
        self.store = ObjectStore()
        self.store.local = self.folder / 'objects'
        self.job = 'a' * 32
        self.key = provider.request_key(self.job, 'image', 'portrait', 'primary')
        self.params = self.folder / 'params.json'
        self.params.write_text(json.dumps({'ratio': '3:4', 'image_resolution': '2K'}))
        self.command = ['updream', '--project', 'owned', 'generate', 'image', '--model', 'seedream-5.0-pro',
                        '--prompt', '老师穿蓝衣，纯色背景。', '--params-json', str(self.params),
                        '--idempotency-key', 'replaced-by-ledger', '--wait']

    def freeze(self, command=None, **extra):
        return generation_inputs.freeze(command or self.command, self.job, self.key, 'image', 'portrait', 'primary',
                                         store=self.store, directory=self.folder, **extra)

    def restore(self, ref, **identity):
        return generation_inputs.restore(ref, identity.get('job', self.job), self.key, 'image', 'portrait', 'primary',
                                          store=self.store, directory=self.folder)

    def test_exact_wire_input_survives_changed_command_and_parameters(self):
        ref = self.freeze()
        self.command[self.command.index('--prompt') + 1] = 'later edited prompt'
        self.params.write_text('{"ratio":"16:9"}')
        original = self.restore(ref)
        self.assertEqual(original['prompt'], '老师穿蓝衣，纯色背景。')
        self.assertEqual(original['model'], 'seedream-5.0-pro')
        self.assertEqual(original['params'], {'ratio': '3:4', 'image_resolution': '2K'})
        self.assertEqual(original['request_key'], self.key)
        self.assertEqual(set(original), {'schema', 'job_id', 'request_key', 'media_kind', 'item_id', 'tier',
                                         'model', 'prompt', 'params', 'take_input'})
        self.assertNotIn('command', original)
        with self.assertRaisesRegex(ValueError, '身份'):
            self.restore(ref, job='b' * 32)

    def test_freeze_is_content_addressed_and_preserves_canonical_separately(self):
        take_input = {'prompt': 'canonical prompt', 'ref_images': [{'stage_ref': 'design:portrait'}]}
        first = self.freeze(take_input=take_input)
        self.assertEqual(first, self.freeze(take_input=deepcopy(take_input)))
        saved = self.restore(first)
        self.assertEqual(saved['take_input'], take_input)
        self.assertNotEqual(saved['prompt'], saved['take_input']['prompt'])
        self.assertEqual(len(list(self.store.local.rglob('*' + first['sha256']))), 1)

    def test_invalid_or_oversized_input_rejected_before_object_transfer(self):
        with patch('shared.generation_inputs.storyboard_storage.run', side_effect=AssertionError('no transfer')):
            for command in (self.command + ['--prompt', 'second'],
                            [*self.command, '--model', 'other']):
                with self.subTest(command_length=len(command)), self.assertRaises(ValueError):
                    self.freeze(command)

            with patch.dict(os.environ, {'XIAOBAI_GENERATION_INPUT_MAX_BYTES': '1024'}):
                self.params.write_bytes(b' ' * 1025)
                with self.assertRaisesRegex(ValueError, '上限'):
                    self.freeze()
                self.params.write_text('{}')
                command = self.command.copy();command[command.index('--prompt') + 1] = '字' * 1024
                with self.assertRaisesRegex(ValueError, '上限'):
                    self.freeze(command)

    def test_prepared_command_keeps_exact_params_until_submit_and_cleans_after_exception(self):
        with self.assertRaisesRegex(RuntimeError, 'exit before submit'):
            with generation_inputs.prepared(self.command, self.job, self.key, 'image', 'portrait', 'primary',
                                             store=self.store, directory=self.folder) as (ref, frozen):
                self.params.write_text('{"ratio":"16:9"}')
                path = Path(frozen[frozen.index('--params-json') + 1])
                self.assertNotEqual(path, self.params)
                self.assertEqual(json.loads(path.read_text()), self.restore(ref)['params'])
                self.assertEqual(json.loads(path.read_text())['ratio'], '3:4')
                raise RuntimeError('exit before submit')
        self.assertFalse(path.exists())

    def test_lowered_creation_limit_still_reads_exact_old_input_and_rejects_corruption(self):
        command = self.command.copy();command[command.index('--prompt') + 1] = '原' * 1500
        ref = self.freeze(command)
        with patch.dict(os.environ, {'XIAOBAI_GENERATION_INPUT_MAX_BYTES': '1024'}):
            self.assertEqual(self.restore(ref)['prompt'], '原' * 1500)
        original = self.store.local / self.store.key(ref)
        original.write_bytes(b'changed')
        with self.assertRaises(OperationError) as damaged:
            self.restore(ref)
        self.assertIn('generation_input', str(getattr(damaged.exception, 'failure', damaged.exception)))


if __name__ == '__main__': unittest.main()
