"""No worker thread remains occupied while an admitted job waits for the network."""
import asyncio
from threading import BoundedSemaphore, Event, get_ident, current_thread
from time import monotonic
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


    async def test_pool_isolation_under_slow_disk_and_network(self):
        from concurrent.futures import ThreadPoolExecutor
        loop, ready, release = asyncio.get_running_loop(), asyncio.Event(), Event()
        def disk():
            loop.call_soon_threadsafe(ready.set)
            return release.wait(4)
        def name():
            return current_thread().name
        with ThreadPoolExecutor(max_workers=1) as file_pool, patch.dict(local._POOLS,file=file_pool):
            task = asyncio.create_task(local.run_local(disk))
            try:
                await asyncio.wait_for(ready.wait(),2)
                self.assertTrue((await asyncio.wait_for(local.run_sql(name),1)).startswith('media-sql'))
                self.assertTrue((await asyncio.wait_for(local.run_storage(name),1)).startswith('media-storage'))
            finally:
                release.set()
                self.assertTrue(await task)

    async def test_io_budget_independent_and_returns_capacity_on_cancel(self):
        ready = asyncio.Event()
        async def wait():
            async with local.limit_io('storage',monotonic()+2):
                ready.set()
                await asyncio.Event().wait()
        with patch.dict(local._IO,storage=BoundedSemaphore(1)):
            task = asyncio.create_task(wait())
            try:
                await asyncio.wait_for(ready.wait(),1)
                async with local.limit_io('verify',monotonic()+1):
                    with self.assertRaises(TimeoutError):
                        async with local.limit_io('storage',monotonic()+.05):
                            self.fail('oversubscribed')
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            async with local.limit_io('storage',monotonic()+1):
                pass
