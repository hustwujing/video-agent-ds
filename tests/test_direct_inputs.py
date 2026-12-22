"""Only loopback storage. Real local archive, PNG, H.264 MP4 and PCM WAV fixtures."""
import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import get_ident
from time import monotonic
import unittest
from unittest.mock import patch

from shared import db, direct_inputs as di, direct_local, direct_outputs
from shared.errors import Cancelled, OperationError
from shared.objects import ObjectStore, WORKSPACE


OWNER = '1' * 32
CONVERSATION = '2' * 32
ASSET = '3' * 32
IMAGE = 'runs/run1/generated/d1_v1.png'
VIDEO = 'runs/run1/generated/s1_v2.mp4'
AUDIO = 'runs/uploads/audio.wav'


def ref(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def scope(parent):
    return di.InputScope.from_parent(parent, owner_id=OWNER, conversation_id=CONVERSATION)


def load(scope, bound, **kwargs):
    return asyncio.run(scope.async_load(bound, **{'max_bytes': 500000, 'deadline': monotonic() + 10, **kwargs}))


class DirectInputs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = {}
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tmp:
            for name in (IMAGE, VIDEO, AUDIO):
                path = Path(tmp) / Path(name).name
                source = 'sine=frequency=440' if name == AUDIO else 'color=black:s=64x64'
                extra = ['-frames:v', '1'] if name == IMAGE else []
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', source,
                                '-t', '0.3', '-threads', '1', *extra, str(path)], timeout=10, check=True)
                cls.data[name] = path.read_bytes()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(di, 'DATA', self.root / 'private'))
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_S3_BUCKET': '', 'XIAOBAI_BOS_BUCKET': ''}))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.manifest = {name: ref(data) for name, data in self.data.items()}
        for name, data in self.data.items():
            for path in (self.root / name, self.store.local / self.store.key(self.manifest[name])):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        self.parent = dict(id=CONVERSATION, owner_id=OWNER, workspace=self.manifest)
        self.scope = scope(self.parent)
        self.design = dict(take_id='d1_v1', version=1, local_path=str(self.root / IMAGE))
        self.shot = dict(shot_id='s1', ref_images=[dict(local_path=WORKSPACE + '/' + IMAGE)],
                         source_clip_local=WORKSPACE + '/' + VIDEO,
                         ref_audios=[dict(local_path=WORKSPACE + '/' + AUDIO)],
                         takes=[dict(take_id='s1_v2', version=2, local_path=WORKSPACE + '/' + VIDEO)])
        self.state = dict(run_id='run1', design_image_stage=[dict(design_id='d1', takes=[self.design])],
                          video_shots=[self.shot])
        self.asset = dict(id=ASSET, conversation_id=CONVERSATION, media_type='image/png',
                          object_ref=db.encode(self.manifest[IMAGE]))

    def image(self, **kwargs):
        args = dict(run_id='run1', kind='image', item_id='d1', take_id='d1_v1', version=1, root=self.root)
        return self.scope.take(self.state, **{**args, **kwargs})

    def reference(self, kind, **kwargs):
        return self.scope.reference(self.state, run_id='run1', item_id='s1', kind=kind, **kwargs)

    def test_history_identity_portable_and_local_archive(self):
        original = self.image()
        loaded = load(self.scope, original, root=self.root, max_bytes=len(self.data[IMAGE]))
        self.assertEqual(loaded.identity(), original.identity())
        self.assertEqual(loaded.data, self.data[IMAGE])
        self.assertNotIn(str(self.root), json.dumps(loaded.identity()))
        self.assertNotIn('runs/', db.encode(loaded.identity()))
        self.design['local_path'] = WORKSPACE + '/' + IMAGE
        archived = load(self.scope, self.image(root=None), store=self.store, expected_sha256=loaded.sha256)
        self.assertEqual(db.fingerprint(archived.identity()), db.fingerprint(loaded.identity()))
        self.assertEqual(archived.data, loaded.data)
        self.assertEqual(list(di.DATA.iterdir()), [])

    def test_references_and_historical_video(self):
        for kind, name, mime in [('image', IMAGE, 'image/png'), ('video', VIDEO, 'video/mp4'),
                                 ('audio', AUDIO, 'audio/wav')]:
            result = load(self.scope, self.reference(kind), root=self.root)
            self.assertEqual((result.media_type, result.size), (mime, len(self.data[name])))
            self.assertEqual(result.sha256, self.manifest[name]['sha256'])
        historical = self.scope.take(self.state, run_id='run1', item_id='s1', kind='video',
                                     take_id='s1_v2', version=2)
        self.assertNotEqual(historical.identity(), self.reference('video').identity())
        self.assertEqual(load(self.scope, historical, root=self.root).data, self.data[VIDEO])

    def test_attachment_sha_and_preview_identity(self):
        bound = self.scope.asset(self.asset, kind='image')
        obj = dict(self.manifest[IMAGE], image_preview={'object_ref': self.manifest[VIDEO]})
        self.asset['object_ref'] = obj
        self.assertEqual(bound.identity(), self.scope.asset(self.asset, kind='image').identity())
        self.assertEqual(load(self.scope, bound, store=self.store).data, self.data[IMAGE])
        self.asset.update(media_type='image/jpeg')
        with self.assertRaises(OperationError):
            load(self.scope, self.scope.asset(self.asset, kind='image'), store=self.store)
        with self.assertRaises(OperationError):
            load(self.scope, bound, root=self.root)

    def test_etag_version_and_sha_binding(self):
        obj = dict(object_id='4' * 32, storage='bos', prefix='test', etag='"abc"', size=len(self.data[IMAGE]))
        self.asset.update(object_ref=obj)
        bound = self.scope.asset(self.asset, kind='image')
        self.assertIsNone(bound.identity()['sha256'])

        async def read(reference, path, deadline):
            self.assertEqual(reference, obj)
            await di.run_local(path.write_bytes, self.data[IMAGE])

        with patch.object(di.direct_bos, 'fetch_bos', side_effect=read):
            result = load(self.scope, bound, store=self.store)
            self.assertEqual(result.identity()['sha256'], self.manifest[IMAGE]['sha256'])
            with self.assertRaises(OperationError):
                load(self.scope, bound, store=self.store, expected_sha256='0' * 64)
        obj['etag'] = '"xyz"'
        self.assertNotEqual(self.scope.asset(self.asset, kind='image').identity(), bound.identity())
        del obj['etag']
        with self.assertRaises(OperationError):
            self.scope.asset(self.asset, kind='image')

    def test_permissions_and_scope_replay(self):
        for change in [dict(owner_id=ASSET), dict(id=ASSET), dict(is_deleted=1), dict(deletion_state='deleting')]:
            with self.assertRaises(OperationError):
                scope(dict(self.parent, **change))
        for change in [dict(conversation_id=ASSET), dict(is_deleted=1), dict(expires_at=1),
                       dict(object_ref={'url': 'https://invalid.example'}), dict(media_type='video/mp4')]:
            with self.assertRaises(OperationError):
                self.scope.asset(dict(self.asset, **change), kind='image')
        with self.assertRaises(OperationError):
            load(scope(self.parent), self.image(), root=self.root)

    def test_explicit_version_no_fallback(self):
        for change in [dict(version=True), dict(version=2), dict(take_id='d1_v2'), dict(run_id='run2'),
                       dict(item_id='d2'), dict(kind='audio')]:
            with self.assertRaises(OperationError):
                self.image(**change)
        self.state['design_image_stage'][0]['takes'].append(self.design.copy())
        with self.assertRaises(OperationError):
            self.image()

    def test_legacy_path_escape_and_reference_limits(self):
        row = self.shot['ref_images'][0]
        for path in [None, 'https://invalid.example/a', '/tmp/path', WORKSPACE + '/runs/other/output.png',
                     WORKSPACE + '/runs/uploads/../other.png', WORKSPACE + '/runs/uploads//file.png']:
            row.update(local_path=path, uploaded_url='https://invalid.example/b', task_id='legacy')
            with self.assertRaises(OperationError):
                self.reference('image')
        row.update(local_path=WORKSPACE + '/' + IMAGE, inactive_for_shot=True)
        with self.assertRaises(OperationError):
            self.reference('image')
        row.update(inactive_for_shot=False, sha256='0' * 64)
        with self.assertRaises(OperationError):
            self.reference('image')
        for index in [1, -1, True, None]:
            with self.assertRaises(OperationError):
                self.reference('audio', index=index)

    def test_read_budget_timeout_and_cancel(self):
        bound = self.image()
        for options in [dict(max_bytes=True), dict(max_bytes=len(self.data[IMAGE])-1),
                        dict(deadline=float('inf')), dict(deadline=monotonic()-1)]:
            with self.assertRaises(OperationError):
                load(self.scope, bound, root=self.root, **options)
        with patch.object(di, '_SLOTS', di.BoundedSemaphore(0)), self.assertRaises(OperationError):
            load(self.scope, bound, root=self.root)

        def cancelled():
            raise Cancelled()

        with self.assertRaises(Cancelled):
            load(self.scope, bound, root=self.root, check=cancelled)
        with patch.object(di, '_probe', side_effect=TimeoutError):
            with self.assertRaises(OperationError) as error:
                load(self.scope, bound, root=self.root)
            self.assertEqual(error.exception.failure.code, 'direct_input_timeout')
        self.assertEqual(list(di.DATA.iterdir()), [])

    def test_links_replaced_bytes_and_manifest(self):
        bound = self.image()
        path = self.root / IMAGE
        path.write_bytes(b'x' * len(self.data[IMAGE]))
        with self.assertRaises(OperationError) as error:
            load(self.scope, bound, root=self.root)
        self.assertEqual(error.exception.failure.code, 'direct_input_changed')
        path.unlink()
        target = self.store.local / self.store.key(self.manifest[IMAGE])
        for link in [path.hardlink_to, path.symlink_to]:
            link(target)
            with self.assertRaises(OperationError):
                load(self.scope, bound, root=self.root)
            path.unlink()
        path.write_bytes(self.data[IMAGE])
        self.manifest[IMAGE] = self.manifest[AUDIO]
        with self.assertRaises(OperationError):
            load(self.scope, bound, root=self.root)

    def test_missing_archive_has_safe_public_reason(self):
        obj = self.manifest[IMAGE]
        (self.store.local / self.store.key(obj)).unlink()
        with self.assertRaises(OperationError) as error:
            load(self.scope, self.image(), store=self.store)
        self.assertNotIn(obj['sha256'], str(error.exception))
        self.assertNotIn(str(self.root), str(error.exception))
        self.assertIsInstance(error.exception.__cause__, OperationError)

    def test_jpeg_mp3_and_design_stage(self):
        for name, kind, mime in [(IMAGE, 'image', 'image/jpeg'), (AUDIO, 'audio', 'audio/mpeg')]:
            path = (self.root / name).with_suffix('.jpg' if name == IMAGE else '.mp3')
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(self.root / name),
                            '-threads', '1', str(path)], timeout=10, check=True)
            key = str(path.relative_to(self.root))
            self.manifest[key] = ref(path.read_bytes())
            row = dict(local_path=WORKSPACE + '/' + key)
            if kind == 'image':
                self.state['design_image_stage'][0]['ref_images'] = [row]
                bound = self.scope.reference(self.state, run_id='run1', item_id='d1', kind='image',
                                             stage='design_image_stage')
            else:
                self.shot['ref_audios'] = [row]
                bound = self.reference(kind)
            loaded = load(self.scope, bound, root=self.root)
            self.assertEqual(loaded.media_type, mime)

    def test_cancel_during_process_releases_slot(self):
        slots = di.BoundedSemaphore(1)
        checks = 0

        def cancelled():
            nonlocal checks
            checks += 1
            if checks == 3:
                raise Cancelled()

        with patch.object(di, '_SLOTS', slots):
            with self.assertRaises(Cancelled):
                load(self.scope, self.image(), root=self.root, check=cancelled)
            self.assertEqual(list(di.DATA.iterdir()), [])
            self.assertEqual(load(self.scope, self.image(), root=self.root).media_type, 'image/png')

    def test_valid_digest_is_not_proof_of_decodability(self):
        for data in [self.data[IMAGE][:32], self.data[IMAGE] + b'overflow', self.data[IMAGE] * 2,
                     self.data[AUDIO], b'#EXTM3U\nhttps://invalid.example']:
            (self.root / IMAGE).write_bytes(data)
            self.manifest[IMAGE] = ref(data)
            with self.assertRaises(OperationError):
                load(self.scope, self.image(), root=self.root)

    def read_async(self, bound, **kwargs):
        return self.scope.async_load(bound, **{'max_bytes': 500000, 'deadline': monotonic() + 10, **kwargs})

    def test_async_local_archive_and_exact_workspace_inputs(self):
        async def scenario():
            owner = get_ident()
            read = di._read

            def checked_read(*args):
                self.assertNotEqual(get_ident(), owner)
                return read(*args)

            def checkpoint():
                self.assertNotEqual(get_ident(), owner)

            with patch.object(di, '_read', checked_read), patch.object(di, '_probe', wraps=di._probe) as probe, \
                    patch.object(di, 'run_storage', wraps=di.run_storage) as helper, \
                    patch.object(di, 'transfer', side_effect=AssertionError('no network')):
                for kind, name in [('image', IMAGE), ('video', VIDEO), ('audio', AUDIO)]:
                    bound = self.reference(kind)
                    item = await self.read_async(bound, root=self.root, check=checkpoint)
                    self.assertEqual(item.data, self.data[name])
                    self.assertEqual(item.identity(), bound.identity())
                item = await self.read_async(self.image(), store=self.store)
                self.assertEqual(item.identity(), self.image().identity())
                helper.assert_awaited_once()
                self.assertEqual([call.args[0][3] for call in probe.await_args_list], ['ffprobe', 'ffmpeg'] * 4)
                self.assertTrue(all(call.kwargs['output_limit'] == 16384 for call in probe.await_args_list))
            self.assertFalse(list(di.DATA.iterdir()))
        asyncio.run(scenario())

    def test_async_private_s3_only_one_signed_get(self):
        async def scenario():
            requests = []
            data = self.data[IMAGE]
            expected = 'GET /isolated/' + ObjectStore.key(self.manifest[IMAGE]) + ' HTTP/1.1'
            payload = data

            async def serve(reader, writer):
                try:
                    async with asyncio.timeout(2):
                        head = await reader.readuntil(b'\r\n\r\n')
                        requests.append((head.split(b'\r\n')[0].decode(), b'authorization: aws4-' in head.lower()))
                        writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n'.encode() + payload)
                        await writer.drain()
                finally:
                    writer.close()

            async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
                endpoint = 'http://127.0.0.1:' + str(server.sockets[0].getsockname()[1])
                with patch.dict(os.environ, XIAOBAI_S3_BUCKET='isolated', XIAOBAI_S3_ENDPOINT=endpoint,
                                AWS_ACCESS_KEY_ID='fixture', AWS_SECRET_ACCESS_KEY='fixture',
                                AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                                AWS_DEFAULT_REGION='us-east-1', AWS_EC2_METADATA_DISABLED='true'), \
                        patch('boto3.DEFAULT_SESSION', None), \
                        patch.object(di, 'run_storage', side_effect=AssertionError('sync fallback')), \
                        patch.object(di.storyboard_storage, 'run', side_effect=AssertionError('helper')):
                    store = await di.run_local(ObjectStore, retry_attempts=0)
                    self.addCleanup(store.client.close)
                    with patch.object(store.client, '_make_api_call', side_effect=AssertionError('SDK')):
                        item = await self.read_async(self.image(), store=store)
                        self.assertEqual(item.data, data)
                        self.assertEqual(requests, [(expected, True)])
                        for invalid in (None, self.store):
                            with self.assertRaises(OperationError):
                                await self.read_async(self.image(), store=invalid)
                        self.assertEqual(len(requests), 1)
                        payload = bytes(len(data))
                        with self.assertRaises(OperationError) as failed:
                            await self.read_async(self.scope.asset(self.asset, kind='image'), store=store)
                        self.assertEqual(failed.exception.failure.code, 'direct_input_changed')
                        self.assertEqual(requests, [(expected, True)] * 2)
                        with patch('asyncio.open_connection', side_effect=TimeoutError('private URL')) as dial, \
                                patch('shared.direct_storage.report') as log, self.assertRaises(OperationError) as error:
                            await self.read_async(self.image(), store=store)
                        dial.assert_awaited_once()
                        self.assertEqual(error.exception.failure.code, 'direct_input_timeout')
                        self.assertNotIn('private URL', repr((log.call_args_list, error.exception.failure.public())))
                        self.assertFalse(list(di.DATA.iterdir()))
        asyncio.run(scenario())

    def test_async_bos_attachment_checks_actual_digest_size_and_mime(self):
        data = self.data[IMAGE]
        row = dict(storage='bos', prefix='private', etag='"original"', size=len(data), object_id='a' * 32)
        self.asset['object_ref'] = row
        bound = self.scope.asset(self.asset, kind='image')
        slots = di.BoundedSemaphore(1)
        payload = data

        async def bos(reference, path, deadline):
            self.assertEqual(row, reference)
            self.assertLess(monotonic(), deadline)
            self.assertFalse(slots.acquire(blocking=False))
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertFalse(path.exists())
            await di.run_local(path.write_bytes, payload)

        with patch.dict(direct_local._IO, storage=slots), patch.object(di.direct_bos, 'fetch_bos', side_effect=bos), \
                patch.object(di, 'run_storage', side_effect=AssertionError('sync fallback')), \
                patch.object(di, 'transfer', side_effect=AssertionError('wrong store')):
            item = asyncio.run(self.read_async(bound))
            self.assertEqual(item.identity()['sha256'], ref(data)['sha256'])
            mismatch = self.scope.asset(dict(self.asset, media_type='image/jpeg'), kind='image')
            with self.assertRaises(OperationError):
                asyncio.run(self.read_async(mismatch))
            for payload in (data[:-1], bytes(len(data))):
                with self.assertRaises(OperationError):
                    asyncio.run(self.read_async(bound, expected_sha256=item.sha256))
            self.assertTrue(slots.acquire(blocking=False))
            self.assertFalse(list(di.DATA.iterdir()))

    def test_async_revocation_tampering_and_over_budget(self):
        bound = self.image()
        fake = replace(bound, _object_json=db.encode(self.manifest[AUDIO]))
        wrong_owner = scope(self.parent).asset(self.asset, kind='image')
        for item, kwargs in [(fake, {}), (wrong_owner, {}), (bound, {'expected_sha256': '0' * 64}),
                             (bound, {'deadline': monotonic() - 1}), (bound, {'max_bytes': 1})]:
            with self.assertRaises(OperationError):
                asyncio.run(self.read_async(item, root=self.root, **kwargs))
        checks = []

        async def revoke():
            checks.append(True)
            if len(checks) == 3:
                raise Cancelled()

        with self.assertRaises(Cancelled):
            asyncio.run(self.read_async(bound, root=self.root, check=revoke))
        self.assertFalse(list(di.DATA.iterdir()))
        with self.assertRaises(OperationError):
            asyncio.run(self.read_async(bound, root=self.root, check=lambda: self.manifest.pop(IMAGE, None)))

    def test_async_storage_wait_and_inflight_cancellation_release(self):
        async def scenario():
            slots = di.BoundedSemaphore(1)
            read_slots = di.BoundedSemaphore(1)
            entered = asyncio.Event()

            async def pending(reference, path, deadline):
                entered.set()
                await asyncio.Event().wait()

            self.asset['object_ref'] = dict(self.manifest[IMAGE], storage='bos')
            bound = self.scope.asset(self.asset, kind='image')
            with patch.dict(direct_local._IO, storage=slots), patch.object(di, '_SLOTS', read_slots), \
                    patch.object(di.direct_bos, 'fetch_bos', side_effect=pending) as bos:
                with slots, self.assertRaises(OperationError) as error:
                    await self.read_async(bound, deadline=monotonic() + .05)
                self.assertEqual(error.exception.failure.code, 'direct_input_timeout')
                bos.assert_not_awaited()
                task = asyncio.create_task(self.read_async(bound))
                await asyncio.wait_for(entered.wait(), 2)
                with self.assertRaises(OperationError) as busy:
                    await self.read_async(bound)
                self.assertEqual(busy.exception.failure.code, 'direct_input_busy')
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(slots.acquire(blocking=False))
                self.assertTrue(read_slots.acquire(blocking=False))
                self.assertFalse(list(di.DATA.iterdir()))
        asyncio.run(scenario())

    def test_async_probe_cleanup_and_output_cap(self):
        async def scenario():
            entered = asyncio.Event()
            processes = []
            capture = direct_outputs._capture

            async def monitor(proc, deadline, **kwargs):
                processes.append(proc)
                entered.set()
                return await capture(proc, deadline, **kwargs)

            async def stalled(argv, fd, deadline, **kwargs):
                return await direct_outputs._probe([sys.executable, '-I', '-c', 'import time;time.sleep(5)'],
                                                   fd, deadline, **kwargs)

            with patch.object(direct_outputs, '_capture', monitor), patch.object(di, '_probe', stalled):
                task = asyncio.create_task(self.read_async(self.image(), root=self.root))
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertIsNotNone(processes[0].returncode)
            self.assertFalse(list(di.DATA.iterdir()))
            with (self.root / IMAGE).open('rb') as source:
                argv = [sys.executable, '-I', '-c', 'import sys;sys.stdout.write("x" * 16385)']
                with self.assertRaises(direct_outputs.CollectionError):
                    await direct_outputs._probe(argv, source.fileno(), monotonic()+3, output_limit=16384)
                self.assertEqual(len(await direct_outputs._probe(argv, source.fileno(), monotonic()+3)), 16385)
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
