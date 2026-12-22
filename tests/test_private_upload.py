"""Private conversation uploads. Loopback signed S3 and opt-in disposable MySQL."""
import asyncio
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from api import main, private_upload as upload
from shared import accounts, db, direct_local, objects, runtime_config
import test_direct_storage as peer

CID, UID = 'a' * 32, 'b' * 32


def body(*parts, lengths=(), receive=None):
    chunks = enumerate(parts)

    async def read():
        index, part = next(chunks)
        if part is None:
            return {'type':'http.disconnect'}
        return {'type':'http.request','body':part,'more_body':index + 1 < len(parts)}

    return Request({'type':'http','method':'POST','path':'/api/conversations/' + CID + '/assets',
                    'headers':[(b'content-length', raw) for raw in lengths]}, receive or read)


def reference(data):
    return {'sha256':sha256(data).hexdigest(), 'size':len(data)}


class PrivateUpload(unittest.IsolatedAsyncioTestCase):
    serve = peer.NativeStorageTests.serve
    valid = peer.NativeStorageTests.valid
    shutdown = peer.NativeStorageTests.shutdown
    tearDown = peer.NativeStorageTests.tearDown

    async def asyncSetUp(self):
        await peer.NativeStorageTests.asyncSetUp(self)
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET='unused'))
        self.enterContext(patch.object(main, 'DATA', self.directory))
        (self.directory / 'tmp').mkdir()
        self.enterContext(patch.object(direct_local, '_SLOTS', threading.BoundedSemaphore(0)))
        self.enterContext(patch.object(upload, '_SLOTS', threading.BoundedSemaphore(1)))
        self.events = self.enterContext(patch.object(upload, 'report'))
        self.checked = self.enterContext(patch.object(main, 'check_owner'))
        self.published = self.enterContext(patch.object(main, 'publish_upload'))

    async def asyncTearDown(self):
        self.assertEqual(list((self.directory / 'tmp').iterdir()), [])
        self.assertTrue(upload._SLOTS.acquire(blocking=False))
        self.assertNotIn('fixture-secret', repr(self.events.call_args_list))

    async def test_signed_private_put_and_public_receipt(self):
        thread = threading.get_ident()

        def off_loop(*args):
            self.assertNotEqual(thread, threading.get_ident())

        self.checked.side_effect = self.published.side_effect = off_loop
        for data in (b'', b'a' * (upload.CHUNK + 3)):
            with patch.object(main, 'MAX_UPLOAD', len(data)), \
                 patch.object(objects.ObjectStore, 'put', side_effect=AssertionError('sync SDK')), \
                 patch.object(upload, '_write', wraps=upload._write) as writes:
                receipt = await main.upload(CID, body(data, lengths=[str(len(data)).encode()]), 'a/b.png', UID)
                self.assertEqual(writes.call_count, 2 if data else 0)
            aid = receipt['id']
            self.assertEqual(receipt, {'id':aid, 'name':aid + '-a_b.png'})
            self.checked.assert_called_with(CID, UID)
            self.published.assert_called_with(CID, UID, aid, receipt['name'], reference(data))
            self.assertEqual(self.objects['/isolated/' + objects.ObjectStore.key(reference(data))], data)
        self.assertEqual(self.calls, ['PUT','PUT'])

    async def test_boundaries_and_disconnect(self):
        with patch.object(main, 'MAX_UPLOAD', 3):
            for status, request in (
                (413, body(b'a', lengths=[b'4'])), (413, body(b'ab', b'cd')),
                (400, body(b'a', lengths=[b'-1'])), (400, body(b'a', lengths=[b'1',b'1'])),
                (400, body(b'a', lengths=[b'2'])), (400, body(b'ab', lengths=[b'1'])),
                (400, body(b'a', None))):
                with self.assertRaises(HTTPException) as caught:
                    await main.upload(CID, request, uid=UID)
                self.assertEqual(caught.exception.status_code, status)
        self.assertEqual(self.calls, [])
        self.published.assert_not_called()

    async def test_authorization_before_body(self):
        read = AsyncMock(side_effect=AssertionError('body read'))
        self.checked.side_effect = HTTPException(404)
        for cid, uid in [(CID,UID), ('?',UID), (CID, '')]:
            with self.assertRaises(HTTPException) as caught:
                await main.upload(cid, body(receive=read), uid=uid)
            self.assertEqual(caught.exception.status_code, 404)
        self.checked.assert_called_once_with(CID,UID)
        read.assert_not_called()
        self.assertEqual(self.calls, [])

    async def test_cancel_in_spool_drains_local_io_and_admission(self):
        entered, release = threading.Event(), threading.Event()
        original = upload._write

        def delay(file, digest, chunk):
            entered.set()
            self.assertTrue(release.wait(5))
            self.assertFalse(file.closed)
            original(file, digest, chunk)

        with patch.object(upload, '_write', side_effect=delay):
            task = asyncio.create_task(main.upload(CID, body(b'raw'), uid=UID))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(.01)
                    self.assertFalse(task.done())
                with self.assertRaises(HTTPException) as caught:
                    await main.upload(CID, body(b'other'), uid=UID)
                self.assertEqual(caught.exception.status_code, 503)
                self.assertIn('Retry-After', caught.exception.headers)
                self.checked.assert_called_once()
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.calls, [])
        self.events.assert_not_called()
        self.published.assert_not_called()

    async def test_no_credential_discovery(self):
        with patch.dict(os.environ, AWS_ACCESS_KEY_ID=''), patch.object(objects.ObjectStore, 'attachments') as opened:
            with self.assertRaises(HTTPException) as caught:
                await main.upload(CID, body(b'raw'), uid=UID)
            self.assertEqual(caught.exception.status_code, 503)
            opened.assert_not_called()
        self.assertEqual(self.calls, [])
        self.published.assert_not_called()

    async def test_cancel_during_put(self):
        self.problem = 'stall'
        task = asyncio.create_task(main.upload(CID, body(b'raw'), uid=UID))
        await asyncio.wait_for(self.stalled.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.disconnected.wait(), 2)
        self.assertEqual(self.calls, ['PUT'])
        self.published.assert_not_called()

    async def test_cancel_during_publish_waits_for_transaction(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def publish(*args):
            entered.set()
            if release.wait(5):
                finished.set()

        self.published.side_effect = publish
        task = asyncio.create_task(main.upload(CID, body(b'raw'), uid=UID))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            task.cancel()
            await asyncio.sleep(.01)
            self.assertFalse(task.done())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(finished.is_set())
        self.assertEqual(self.calls, ['PUT'])
        self.published.assert_called_once()

    async def test_timeout_disconnect_redirect_no_replay(self):
        with patch.object(upload, 'value', side_effect=lambda key:
                          .1 if key in ('API_UPLOAD_SECONDS','TRANSFER_SECONDS') else runtime_config.value(key)):
            with self.assertRaises(HTTPException) as timeout:
                await main.upload(CID, body(receive=asyncio.Event().wait), uid=UID)
            self.assertEqual(timeout.exception.status_code, 408)
            for problem in ('stall', 'disconnect', 'redirect'):
                self.problem = problem
                with self.assertRaises(HTTPException) as caught:
                    await main.upload(CID, body(b'raw'), uid=UID)
                self.assertEqual(caught.exception.status_code, 503)
                self.assertEqual(caught.exception.detail.code, 'storage_write_failed')
                self.assertEqual(caught.exception.detail.side_effect_state, 'unknown')
        self.assertEqual(self.calls, ['PUT'] * 3)
        self.published.assert_not_called()


@unittest.skipUnless(os.getenv('PRIVATE_UPLOAD_MYSQL') == '1', 'requires a disposable loopback database')
class PrivateUploadSQL(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from check_real_machine_expansion import RealMySQL
        if os.getenv('XIAOBAI_DB_HOST', '127.0.0.1') != '127.0.0.1':
            raise RuntimeError('loopback only')

        class PrivateUploadFixture(RealMySQL):
            pass

        PrivateUploadFixture.setUpClass()
        cls.addClassCleanup(PrivateUploadFixture.tearDownClass)
        cls.fixture = PrivateUploadFixture()

    def setUp(self):
        self.uid, self.cid, _, _ = self.fixture.conversation()
        self.path = '/api/conversations/' + self.cid + '/assets'
        self.token = db.ident()
        with db.tx() as cur:
            accounts.create_session(cur, self.uid, self.token)
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET='unused', XIAOBAI_S3_BUCKET=''))
        root = Path(self.enterContext(TemporaryDirectory(dir=main.DATA / 'tmp')))
        (root / 'tmp').mkdir()
        self.enterContext(patch.object(main, 'DATA', root))
        self.enterContext(patch.object(objects, 'DATA', root))
        self.enterContext(patch.object(main, 'request_gate', main.Gate()))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.client.cookies.set(main.COOKIE, self.token)

    def rows(self):
        with db.tx() as cur:
            cur.execute('SELECT id,name,object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 LIMIT 2',
                        (self.cid,))
            assets = list(cur.fetchall())
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                        "AND kind='asset.ready' AND is_deleted=0 LIMIT 2", (self.cid,))
            return assets, [db.decode(row['payload']) for row in cur.fetchall()]

    def test_only_authenticated_private_upload_publishes(self):
        self.assertFalse(self.client.get('/api/limits').json()['direct_upload'])
        self.assertFalse(any('/assets/uploads' in route.path for route in main.app.routes))
        raw = b'sensitive-file-bytes'
        with patch.object(main.obs, 'debug_enabled', return_value=True), patch.object(main.obs, 'capture') as capture:
            result = self.client.post(self.path + '?name=test.png', content=raw)
            self.assertEqual(result.status_code, 201, result.text)
            capture.assert_not_called()
        assets, events = self.rows()
        asset, = assets
        event, = events
        self.assertEqual(result.json(), {'id':asset['id'], 'name':asset['name']})
        self.assertIsInstance(event.pop('at'), int)
        self.assertEqual(event, {**result.json(), 'media_type':'image/png'})
        ref = db.decode(asset['object_ref'])
        self.assertEqual(ref, reference(raw))
        store = objects.ObjectStore()
        self.assertEqual((store.local / store.key(ref)).read_bytes(), raw)

    def test_session_and_owner_rechecked(self):
        publish = main.publish_upload

        def deleted(*args):
            with db.tx() as cur:
                cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s', (self.cid,))
            publish(*args)

        foreign = self.fixture.conversation()[1]
        with patch.object(upload, '_open', side_effect=AssertionError('unauthorized body')) as opened:
            self.assertEqual(self.client.post(self.path.replace(self.cid, foreign), content=b'x').status_code, 404)
            self.client.cookies.clear()
            self.assertEqual(self.client.post(self.path, content=b'x').status_code, 401)
            opened.assert_not_called()
        self.client.cookies.set(main.COOKIE, self.token)
        with patch.object(main, 'publish_upload', side_effect=deleted):
            self.assertEqual(self.client.post(self.path, content=b'x').status_code, 404)
        self.assertEqual(self.rows(), ([], []))

    def test_rollback_unknown_receipt(self):
        with patch.object(db, 'event', side_effect=RuntimeError('private-sql-detail')):
            result = self.client.post(self.path, content=b'x')
        self.assertEqual(result.status_code, 503)
        self.assertNotIn('private-sql-detail', result.text)
        error = result.json()['error']
        self.assertEqual(error['code'], 'asset_publication_unknown')
        self.assertEqual(error['side_effect_state'], 'unknown')
        self.assertFalse(error['retryable'])
        self.assertEqual(self.rows(), ([], []))
