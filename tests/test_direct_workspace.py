"""Synthetic Take snapshots. Real local objects and a private transfer double only."""
import asyncio
import hashlib
import os
from pathlib import Path
from threading import BoundedSemaphore, get_ident
from time import monotonic
import tempfile
import unittest
from unittest.mock import patch

from shared import direct_inputs, direct_local, direct_workspace as workspace, run_state
from shared.errors import OperationError
from shared.objects import ObjectStore, WORKSPACE


STATE = dict(run_id='story', plan_version=3, video_shots=[
    dict(shot_id='s', takes=[dict(take_id='s_v1', version=1, label='片段',
                                  local_path=WORKSPACE + '/runs/story/generated/s_v1.mp4')])])


def ref(body):
    return dict(size=len(body), sha256=hashlib.sha256(body).hexdigest())


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.data' / 'tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.temp = self.root / 'private'
        self.enterContext(patch.object(direct_inputs, 'DATA', self.temp))
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET=''))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.slots = BoundedSemaphore(1)
        self.enterContext(patch.dict(direct_local._IO, storage=self.slots))
        self.logs = self.enterContext(patch.object(workspace, 'report'))
        self.read = direct_local.admitted_step(workspace.read_state)
        self.write = direct_local.admitted_step(workspace.write_state)

    def tearDown(self):
        self.assertTrue(self.slots.acquire(blocking=False))
        self.assertEqual(list(self.temp.glob('*')), [])
        self.assertNotIn('private-content', repr(self.logs.call_args_list))

    def remote(self):
        os.environ['XIAOBAI_BOS_BUCKET'] = self.store.bucket = 'isolated'
        self.enterContext(patch.object(workspace, 'run_storage', side_effect=AssertionError('sync network')))
        return self.enterContext(patch.object(workspace, 'transfer'))

    async def test_invalid_authority_and_bounds_before_io(self):
        io = self.remote()
        key = ref(b'{}')
        for other in [None, {}, dict(size=1), dict(key, size=True), dict(key, size=0),
                      dict(key, size=run_state.HARD_BYTES+1), dict(key, sha256='A'*64),
                      dict(key, storage='bos'), dict(key, prefix='fake'), dict(key, object_id='1'*32)]:
            with self.assertRaises(OperationError):
                await self.read(self.store, other, deadline=monotonic()+2)
        for bad in [None, [], {}, dict(STATE, run_id='..'), dict(STATE, x=float('nan')),
                    dict(STATE, generation_execution={}), dict(STATE, generation_auth={})]:
            with self.assertRaises(OperationError):
                await self.write(self.store, bad, deadline=monotonic()+2)
        with patch.object(run_state, 'HARD_BYTES', 32), self.assertRaises(OperationError):
            await self.write(self.store, STATE, deadline=monotonic()+2)
        for attr, value in [('profile', 'bos'), ('prefix', 'public'), ('bucket', '')]:
            with patch.object(self.store, attr, value), self.assertRaises(OperationError):
                await self.write(self.store, STATE, deadline=monotonic()+2)
        io.assert_not_awaited()

    async def test_corrupt_plan_never_reaches_compiler(self):
        io = self.remote()
        async def download(store, method, identity, path, deadline):
            self.assertEqual(method, 'GET')
            await direct_local.run_local(path.write_bytes, body)
        io.side_effect = download
        for body in (b'{}', b'[]', b'{"run_id":"."}', b'{"run_id":"a","x":NaN}', b'\xff',
                     b'{"run_id":"a","run_id":"b"}', b'private-content'):
            with self.assertRaises(OperationError) as failure:
                await self.read(self.store, ref(body), deadline=monotonic()+2)
            self.assertNotIn('private-content', repr(failure.exception.failure.public()))
        body = b'{"run_id":"a"}'
        with self.assertRaises(OperationError):
            await self.read(self.store, ref(b'{"run_id":"b"}'), deadline=monotonic()+2)
        with patch.object(run_state, 'MAX_MARKERS', 1), self.assertRaises(OperationError):
            body = b'{"run_id":"a","x":[]}'
            await self.read(self.store, ref(body), deadline=monotonic()+2)

    async def test_no_retries_or_publication_on_unknown_put_or_bad_readback(self):
        io = self.remote()
        async def broken(store, method, identity, path, deadline):
            if method == stage:
                if corrupt:
                    await direct_local.run_local(path.write_bytes, bytes(identity['size']))
                else:
                    raise OSError('private-content')
        io.side_effect = broken
        for stage, corrupt in [('PUT', False), ('GET', False), ('GET', True)]:
            io.reset_mock()
            with self.assertRaises(OperationError) as failed:
                await self.write(self.store, STATE, deadline=monotonic()+2)
            self.assertNotIn('private-content', repr(failed.exception.failure.public()))
            self.assertEqual([call.args[1] for call in io.await_args_list],
                             ['PUT'] if stage == 'PUT' else ['PUT', 'GET'])

    async def test_timeouts_and_cancellation_release_resources(self):
        io = self.remote()
        with self.assertRaises(TimeoutError):
            await self.write(self.store, STATE, deadline=monotonic()-1)
        async with direct_local.limit_io('storage', monotonic()+1):
            with self.assertRaises(TimeoutError):
                await self.write(self.store, STATE, deadline=monotonic()+.05)
        io.assert_not_awaited()
        stalled = asyncio.Event()
        async def hang(*args):
            stalled.set()
            await asyncio.Future()
        io.side_effect = hang
        task = asyncio.create_task(self.write(self.store, STATE, deadline=monotonic()+5))
        await asyncio.wait_for(stalled.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        io.assert_awaited_once()
        with self.assertRaises(TimeoutError):
            await self.read(self.store, ref(b'{}'), deadline=monotonic()+.1)
        self.assertEqual(io.await_count, 2)

    async def test_private_s3_roundtrip_keeps_one_identity_and_deadline(self):
        io = self.remote()
        objects = {}
        async def exchange(store, method, identity, path, deadline):
            self.assertIs(store, self.store)
            self.assertFalse(self.slots.acquire(blocking=False))
            if method == 'PUT':
                body = await direct_local.run_local(path.read_bytes)
                self.assertEqual(identity, ref(body))
                objects[identity['sha256']] = body
            else:
                self.assertFalse(await direct_local.run_local(path.exists))
                await direct_local.run_local(path.write_bytes, objects[identity['sha256']])
        io.side_effect = exchange
        until = monotonic()+5
        key = await self.write(self.store, STATE, deadline=until)
        actual = await self.read(self.store, dict(key, mtime=1, mime='application/json'), deadline=until)
        self.assertEqual(actual, STATE)
        self.assertEqual([call.args[1] for call in io.await_args_list], ['PUT', 'GET', 'GET'])
        self.assertTrue(all(call.args[2] == key and call.args[4] <= until for call in io.await_args_list))
        self.assertEqual(io.await_args_list[0].args[4], io.await_args_list[1].args[4])

    async def test_concurrent_updates_and_changes_during_upload(self):
        io = self.remote()
        objects, staging = {}, set()
        both = asyncio.Barrier(2)
        changed = None

        async def exchange(store, method, identity, path, deadline):
            if method == 'PUT':
                staging.add(path.parent)
                objects[identity['sha256']] = await direct_local.run_local(path.read_bytes)
                if changed is None:
                    await both.wait()
                else:
                    changed['plan_version'] += 1
            else:
                await direct_local.run_local(path.write_bytes, objects[identity['sha256']])

        io.side_effect = exchange
        until = monotonic()+5
        with patch.dict(direct_local._IO, storage=BoundedSemaphore(2)), \
                patch.object(direct_local, '_SLOTS', BoundedSemaphore(2)):
            newer = dict(STATE, plan_version=4)
            left, right = await asyncio.gather(self.write(self.store, STATE, deadline=until),
                                               self.write(self.store, newer, deadline=until))
            self.assertNotEqual(left, right)
            self.assertEqual(len(staging), 2)
            self.assertEqual(await self.read(self.store, right, deadline=until), newer)
            self.assertEqual(await self.read(self.store, left, deadline=until), STATE)
            changed = dict(STATE)
            with self.assertRaises(OperationError):
                await self.write(self.store, changed, deadline=until)

    async def test_real_local_portable_hydration_recovery_and_damage(self):
        thread = get_ident()
        original = run_state.write
        def save(*args, **kwargs):
            self.assertNotEqual(thread, get_ident())
            self.assertIs(kwargs.get('recovery'), True)
            return original(*args, **kwargs)
        with patch.object(run_state, 'write', save), patch.object(workspace, 'transfer', side_effect=AssertionError('network')):
            key = await self.write(self.store, STATE, deadline=monotonic()+10)
            self.assertEqual(await self.read(self.store, key, deadline=monotonic()+10), STATE)
            self.assertEqual(await self.write(self.store, STATE, deadline=monotonic()+10), key)
            root = self.root / 'hydrated'
            name = 'runs/story/run_state.json'
            self.store.hydrate({name:key}, root, portable=True)
            take = run_state.read(root / name)['video_shots'][0]['takes'][0]
            self.assertEqual(take['local_path'], str(root / 'runs/story/generated/s_v1.mp4'))
            source = self.store.local / self.store.key(key)
            source.write_bytes(source.read_bytes() + b'x')
            with self.assertRaises(OperationError):
                await self.read(self.store, key, deadline=monotonic()+10)
            source.unlink()
            with self.assertRaises(OperationError):
                await self.read(self.store, key, deadline=monotonic()+10)


if __name__ == '__main__':
    unittest.main()
