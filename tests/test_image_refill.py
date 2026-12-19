"""Exercise the image scheduler at the real thread boundary without contacting a provider."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from threading import Barrier, Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor
from shared.generation_control import WaveControl


class ImageRefill(unittest.TestCase):
    def setUp(self):
        self.control = WaveControl(dry_run=True)
        self.designs = [{'design_id':name} for name in ('parent','slow','peer','child','last')]
        for design in self.designs[3:]:
            design['ref_images'] = [{'stage_ref':'design:parent'}]
        self.state = {'aspect_ratio':'16:9','design_image_stage':self.designs}
        self.started, self.merged = [], []
        self.first_three = Barrier(3, timeout=5)

    def execute(self, work, *, validate=None, merge=None, dry=False, pool=ThreadPoolExecutor):
        def submit(run, path, design, *args, **kwargs):
            name = design['design_id']
            self.started.append(name)
            if name in ('parent','slow','peer'):
                self.first_three.wait()
            status = work(name)
            return dict(design_id=name, status=status, error={'code':status.upper()})

        def save(run, result, cost):
            name = result['design_id']
            self.merged.append(name)
            if merge:
                merge(name)

        with patch.multiple(executor, load_run_state=lambda _:self.state, _execute_single_design_image=submit,
                            _validate_generation_auth_and_isolation=validate or (lambda *args:None),
                            _merge_design_result=save, ThreadPoolExecutor=pool, configured=lambda _:3):
            return executor._run_design_stage('run', Path('.'), self.designs, 'design', {}, 'project',
                                               dry, 4, None, 1, 'parallel', self.control)

    def test_quote_refills_without_saving_or_waiting_for_unrelated_work(self):
        child = Event()
        def work(name):
            if name == 'child':
                child.set()
            elif name in ('slow','peer'):
                self.assertTrue(child.wait(5))
            return 'completed'
        results, failure = self.execute(work, dry=True)
        self.assertIsNone(failure)
        self.assertCountEqual(self.started, [r['design_id'] for r in results])
        self.assertEqual(len(results), 5)
        self.assertFalse(self.merged)

    def test_revalidation_failure_preserves_admitted_receipts(self):
        rejected = Event()
        def work(name):
            if name != 'parent':
                self.assertTrue(rejected.wait(5))
            return 'completed'

        def validate(run, state, phase, ready, *args):
            if ready[0]['design_id'] == 'child':
                rejected.set()
                raise PermissionError('stale approval')

        with self.assertRaisesRegex(PermissionError, 'stale approval'):
            self.execute(work, validate=validate)
        self.assertCountEqual(self.merged, ['parent','slow','peer'])
        self.assertCountEqual(self.started, self.merged)

    def test_failed_local_write_drains_siblings_and_stops_new_work(self):
        def merge(name):
            if name == 'parent':
                raise OSError('local write unavailable')

        with self.assertRaisesRegex(OSError, 'local write unavailable'):
            self.execute(lambda name:'completed', merge=merge)
        self.assertCountEqual(self.merged, ['parent','slow','peer'])
        self.assertCountEqual(self.started, self.merged)

    def test_peer_failure_during_merge_blocks_refill(self):
        saving, failed = Event(), Event()
        class Pool(ThreadPoolExecutor):
            def submit(self, fn, *args, **kwargs):
                future = super().submit(fn, *args, **kwargs)
                if args[3]['design_id'] == 'slow':
                    future.add_done_callback(lambda _:failed.set())
                return future

        def work(name):
            if name == 'slow':
                self.assertTrue(saving.wait(5))
                return 'halted'
            if name == 'peer':
                self.assertTrue(failed.wait(5))
            return 'completed'

        def merge(name):
            if name == 'parent':
                saving.set()
                self.assertTrue(failed.wait(5))

        results, failure = self.execute(work, merge=merge, pool=Pool)
        self.assertEqual(failure['error']['code'], 'HALTED')
        self.assertCountEqual(self.merged, ['parent','slow','peer'])
        self.assertCountEqual(self.started, self.merged)
        self.assertEqual({r['design_id'] for r in results if r['error']['code']=='GENERATION_NOT_SUBMITTED'},
                         {'child','last'})

    def test_failed_peer_during_submit_prevents_second_refill(self):
        submitted, failed = Event(), Event()
        self.designs[3]['depends_on_design_ids'] = ['peer']
        self.designs[4]['depends_on_design_ids'] = ['peer']
        class Pool(ThreadPoolExecutor):
            def submit(self, fn, *args, **kwargs):
                future = super().submit(fn, *args, **kwargs)
                name = args[3]['design_id']
                if name == 'slow':
                    future.add_done_callback(lambda _:failed.set())
                elif name == 'child':
                    submitted.set()
                    if not failed.wait(5):
                        raise TimeoutError('peer did not finish')
                return future

        def work(name):
            if name == 'slow':
                self.assertTrue(submitted.wait(5))
                raise ValueError('peer failed')
            return 'completed'

        _, failure = self.execute(work, pool=Pool)
        self.assertEqual(failure['error']['code'], 'WORKER_EXCEPTION')
        self.assertCountEqual(self.merged, ['parent','slow','peer','child'])
        self.assertCountEqual(self.started, self.merged)


if __name__ == '__main__':
    unittest.main()
