"""No worker thread remains occupied while an admitted job waits for the network."""
import asyncio
from threading import BoundedSemaphore, Event, get_ident
import unittest
from unittest.mock import patch

from shared import direct_local as local


class LocalAdmission(unittest.IsolatedAsyncioTestCase):
    async def test_limit_reserved_for_original_step_and_cleanup(self):
        entered, remote = asyncio.Event(), asyncio.Event()
        marker = []

        @local.admitted_step
        async def step():
            entered.set()
            try:
                await remote.wait()
            finally:
                await local.run_local(lambda: marker.append(get_ident()))

        with patch.object(local, '_SLOTS', BoundedSemaphore(1)):
            first = asyncio.create_task(step())
            await asyncio.wait_for(entered.wait(), 2)
            with self.assertRaises(OSError):
                await step()
            with self.assertRaises(OSError):
                await local.run_local(lambda: None)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(len(marker), 1)
            self.assertNotEqual(marker[0], get_ident())
            remote.set()
            await step()
            self.assertEqual(len(marker), 2)

    async def test_repeated_cancel_cannot_close_an_active_file(self):
        loop, ready, release = asyncio.get_running_loop(), asyncio.Event(), Event()
        def writing():
            loop.call_soon_threadsafe(ready.set)
            return release.wait(3)
        with patch.object(local, '_SLOTS', BoundedSemaphore(1)):
            task = asyncio.create_task(local.run_local(writing))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    with self.assertRaises(OSError):
                        await local.run_local(lambda: None)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(await local.run_local(lambda: True))
