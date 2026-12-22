"""Thread and heartbeat fault injection without provider access or production data."""
import asyncio
from concurrent.futures import Future
from contextlib import nullcontext
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from shared import lease

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import direct_dispatch
import direct_loop
import scheduler


class DirectScheduling(unittest.TestCase):
    def test_original_slots_bound_claim_and_share_one_loop_without_cli(self):
        stop = threading.Event()
        entered = threading.Event()
        observed = []
        legacy = Mock()
        waiter = Mock()
        waiter.wait.side_effect = lambda: stop.wait(.005)
        first = Future()
        second = Future()
        calls = {True: 0, False: 0}

        def claim(category, *, admission):
            calls[admission] += 1
            if admission and calls[admission] == 2:
                return dict(kind='run_generation', payload={'_direct_order': 'b'}, id='next')
            if calls[admission] != 1:
                return None
            payload = '{"_direct_snapshot":null}' if admission else {'quote_digest': None}
            return dict(kind='run_generation', payload=payload, id=admission)

        async def execute(job, runtime):
            observed.append((job['id'], runtime, threading.get_ident(), asyncio.get_running_loop()))
            if len(observed) == 2:
                entered.set()
            if job['id'] == 'next':
                stop.set()
                return
            await asyncio.wrap_future(first if job['id'] else second)

        with patch.object(scheduler, 'media_slots', return_value=(1, 1)), \
                patch.object(scheduler, 'Waiter', return_value=waiter), \
                patch.object(scheduler.media, 'claim', side_effect=claim), \
                patch.object(direct_dispatch, 'execute', execute), \
                patch.object(direct_loop, '_CAPACITY', 2), \
                patch.object(scheduler, 'ThreadPoolExecutor') as executor:
            with direct_loop.DirectLoop(None) as loop:
                thread = threading.Thread(target=scheduler.run_category,
                                          args=('image_generation', stop, legacy, loop))
                thread.start()
                try:
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(calls, {True: 1, False: 1})
                    with self.assertRaises(RuntimeError):
                        loop.submit({'id': 'over-limit'})
                    first.set_result(None)
                    self.assertTrue(stop.wait(3))
                finally:
                    stop.set()
                    second.set_result(None)
                    thread.join(3)
                self.assertFalse(thread.is_alive())
            self.assertEqual({row[0] for row in observed}, {True, False, 'next'})
            self.assertEqual({row[1] for row in observed}, {None})
            self.assertEqual(len({row[2:] for row in observed}), 1)
            self.assertNotEqual(thread.ident, observed[0][2])
            executor.return_value.__enter__.return_value.submit.assert_not_called()
            legacy.assert_not_called()

    def test_missing_loop_fails_closed_and_old_jobs_keep_their_pool(self):
        for direct in (True, False):
            stop, legacy = threading.Event(), Mock()
            job = dict(kind='run_generation', payload={'quote_digest': 'digest'} if direct else {})
            def claim(*args, **kwargs):
                stop.set()
                return job
            with patch.object(scheduler, 'media_slots', return_value=(1, 0)), \
                    patch.object(scheduler, 'Waiter'), \
                    patch.object(scheduler.media, 'claim', side_effect=claim), \
                    patch.object(scheduler, 'report') as log:
                scheduler.run_category('generation', stop, legacy)
            if direct:
                legacy.assert_not_called()
                self.assertEqual(log.call_args.kwargs['error_phase'], 'dispatch')
            else:
                legacy.assert_called_once_with(job)

    def test_failed_future_reaped_and_shutdown_cancels_pending_step(self):
        entered, cancelled = threading.Event(), threading.Event()
        runtime = object()

        async def execute(job, received):
            self.assertIs(received, runtime)
            if job == 'fail':
                raise OSError('private diagnostic')
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch.object(direct_dispatch, 'execute', execute), \
                patch.object(direct_loop, '_GRACE_SECONDS', .02), \
                patch('shared.telemetry.event') as log:
            with direct_loop.DirectLoop(runtime) as loop:
                failed = loop.submit('fail')
                self.assertIsInstance(failed, Future)
                with self.assertRaises(OSError):
                    failed.result(timeout=3)
                active = {failed}
                scheduler.reap(active, 'media_execution')
                self.assertFalse(active)
                self.assertNotIn('private diagnostic', str(log.call_args_list))
                pending = loop.submit('pending')
                self.assertTrue(entered.wait(3))
            self.assertTrue(pending.cancelled())
            self.assertTrue(cancelled.is_set())
            self.assertFalse(loop._thread.is_alive())
            with self.assertRaises(RuntimeError):
                loop.submit('closed')

    def test_failed_start_rejects_submissions(self):
        async def failed():
            raise RuntimeError('failed startup')
        loop = direct_loop.DirectLoop(None)
        with patch.object(loop, '_serve', failed), patch.object(direct_loop, 'report') as log:
            with self.assertRaises(RuntimeError):
                with loop:
                    self.fail('failed startup accepted')
            with self.assertRaises(RuntimeError):
                loop.submit({})
            log.assert_called_once()
        loop._thread.join(timeout=1)
        self.assertFalse(loop._thread.is_alive())

    def test_zero_share_has_no_fallback(self):
        with patch.object(direct_loop, '_CAPACITY', 0), direct_loop.DirectLoop(None) as loop:
            with self.assertRaises(RuntimeError):
                loop.submit('no slots')


class AsyncLease(unittest.IsolatedAsyncioTestCase):
    async def test_transient_then_lost_allows_original_receipt(self):
        cursor = Mock()
        cursor.execute.side_effect = [1, 0, 0]
        cursor.fetchone.return_value = {'until_at': 'future'}
        loop, lost = asyncio.get_running_loop(), asyncio.Event()
        threads = []

        def record(name, **kwargs):
            threads.append(threading.get_ident())
            if name == 'lease.renew_stopped':
                loop.call_soon_threadsafe(lost.set)

        with patch.object(lease, 'lease_settings', return_value=(30, .005)), \
                patch.object(lease, 'tx', side_effect=[OSError(), nullcontext(cursor)]) as tx, \
                patch.object(lease, 'report', side_effect=record):
            async with direct_loop.keep_lease(dict(id='j', lease='private')) as check:
                check()
                await asyncio.wait_for(lost.wait(), timeout=3)
                with self.assertRaises(lease.LeaseLost):
                    check()
                await asyncio.sleep(.03)
                self.assertEqual(tx.call_count, 2)
                self.assertEqual(len(threads), 2)
                self.assertNotIn(threading.get_ident(), threads)

    async def test_stalled_tick_does_not_block_loop_or_unbound_queue(self):
        loop = asyncio.get_running_loop()
        running, done = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        slots = threading.BoundedSemaphore(1)

        def tick():
            loop.call_soon_threadsafe(running.set)
            release.wait(timeout=3)
            loop.call_soon_threadsafe(done.set)
            return True

        with patch.object(direct_loop, '_RENEW_SLOTS', slots), \
                patch.object(lease, 'lease_settings', return_value=(30, .005)), \
                patch.object(lease.Renewal, 'tick', side_effect=tick) as renew:
            try:
                async with direct_loop.keep_lease(dict(id='j', lease='token')):
                    await asyncio.wait_for(running.wait(), timeout=2)
                self.assertFalse(slots.acquire(blocking=False))
                renew.assert_called_once()
            finally:
                release.set()
            await asyncio.wait_for(done.wait(), timeout=2)
            self.assertTrue(slots.acquire(timeout=1))
            slots.release()


if __name__ == '__main__':
    unittest.main()
