"""Direct image jobs share bounded slots and rotate through the original order."""
import asyncio
from concurrent.futures import Future
from contextlib import nullcontext
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import direct_dispatch as dispatch
import direct_loop
from shared import db
from shared.credit_ledger import LedgerError
from shared.errors import OperationError
from test_direct_story import build, state
from test_direct_takes import fixture


class ImageRefill(unittest.TestCase):
    def setUp(self):
        self.data = state()
        designs = self.data['design_image_stage']
        designs.extend(dict(designs[0], design_id=name) for name in ('e', 'f', 'g'))
        self.job, _ = fixture(self.data)
        self.job['lease'] = 'c'*32
        self.args = db.decode(self.job['payload'])
        self.batch = dispatch._batch(self.job, self.args)

    def test_refill_does_not_wait_for_unrelated_job_or_exceed_capacity(self):
        gate, entered = Future(), Event()
        failing, release = Event(), Future()
        seen = []

        async def step(job, runtime):
            seen.append(job['id'])
            if job['id'] == 'slow':
                entered.set()
                await asyncio.wrap_future(gate)
            elif job['id'] == 'failed':
                failing.set()
                await asyncio.wrap_future(release)
                raise OSError('write failed')

        with patch.object(direct_loop, '_CAPACITY', 2), patch.object(dispatch, 'execute', step), \
                direct_loop.DirectLoop(None) as loop:
            slow = loop.submit(dict(self.job, id='slow'))
            try:
                self.assertTrue(entered.wait(3))
                failed = loop.submit(dict(self.job, id='failed'))
                try:
                    self.assertTrue(failing.wait(3))
                    with self.assertRaises(RuntimeError):
                        loop.submit(dict(self.job, id='extra'))
                finally:
                    release.set_result(None)
                with self.assertRaises(OSError):
                    failed.result(timeout=3)
                loop.submit(dict(self.job, id='next')).result(timeout=3)
                self.assertFalse(slow.done())
                self.assertEqual(seen, ['slow', 'failed', 'next'])
            finally:
                gate.set_result(None)
            slow.result(timeout=3)

    def test_pending_targets_rotate_without_replaying_decided_siblings(self):
        cur = Mock()
        rows = [dict(target=name, state=decision) for name, decision in
                zip(self.batch.targets, ('settled', 'frozen', 'released', 'frozen'), strict=True)]
        cur.fetchall.return_value = rows
        with patch.object(db, 'tx', side_effect=lambda:nullcontext(cur)), \
                patch.object(dispatch.media, 'owned', return_value=self.job), \
                patch.object(dispatch.media, 'pause_owned') as pause:
            for cursor, expected in (('', 'e'), ('e', 'g'), ('g', 'e')):
                args = dict(self.args, _direct_cursor=cursor)
                self.assertEqual(dispatch._select(self.job, args, self.batch), expected)
            dispatch._select(self.job, self.args, self.batch, after='g', delay=4)
            self.assertEqual(cur.execute.call_args.args[1], ('g', self.job['id'], self.job['lease']))
            pause.assert_called_once_with(cur, self.job, 4, 'await_provider')
            cur.fetchall.return_value = rows[:-1]
            with self.assertRaises(LedgerError):
                dispatch._select(self.job, self.args, self.batch)
            self.assertEqual(pause.call_count, 1)

    def test_revalidation_failure_never_advances_or_releases_siblings(self):
        with patch.object(dispatch, '_start', return_value=(self.args, self.batch, 'e')), \
                patch.object(dispatch, 'advance_original') as send, patch.object(dispatch, '_select') as select:
            with self.assertRaises(OperationError):
                asyncio.run(dispatch._step(self.job, SimpleNamespace(routes={})))
            send.assert_not_called()
            select.assert_not_called()

    def test_failed_write_stops_step_and_retains_cursor(self):
        runtime = SimpleNamespace(routes={self.batch.route.ref:self.batch.route}, resources=lambda *a, **kw:{})
        with patch.object(dispatch, '_start', return_value=(self.args, self.batch, 'e')), \
                patch.object(dispatch, 'advance_original', side_effect=OSError('write failed')) as send, \
                patch.object(dispatch, '_select') as select:
            with self.assertRaises(OSError):
                asyncio.run(dispatch._step(self.job, runtime))
            send.assert_awaited_once()
            self.assertEqual(send.await_args.args[0].target, 'e')
            select.assert_not_called()

    def test_unresolved_dependency_cannot_be_refilled_as_independent_image(self):
        self.data['design_image_stage'][-1]['ref_images'] = [dict(stage_ref='design:d')]
        policy = Mock()
        with self.assertRaises(ValueError):
            build(self.data, policy_for=policy)
        policy.assert_not_called()


if __name__ == '__main__':
    unittest.main()
