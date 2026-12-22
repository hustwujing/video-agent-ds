"""Private conversation uploads. Offline files and opt-in disposable MySQL."""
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
    async def test_disconnect_never_publishes(self):
        with patch.dict(os.environ, XIAOBAI_BOS_BUCKET='', XIAOBAI_DB_HOST='127.0.0.1',
                        XIAOBAI_DB_NAME='xiaobai_claim_check_upload_offline'), TemporaryDirectory() as folder:
            publish = unittest.mock.Mock()
            with self.assertRaises(HTTPException):
                await upload.accept(body(b'partial',None), root=Path(folder), maximum=20,
                                    check_owner=lambda:None,publish=publish)
            publish.assert_not_called()

    async def test_raw_upload_rejected_before_body_read_or_object_access(self):
        for host, database, bucket in (('127.0.0.1', 'xiaobai_claim_check_owned', 'managed'),
                                       ('127.0.0.1', 'ordinary', ''), ('unowned', 'xiaobai_claim_check_owned', '')):
            with self.subTest(host=host, database=database, bucket=bucket), patch.dict(
                    os.environ, XIAOBAI_BOS_BUCKET=bucket, XIAOBAI_DB_NAME=database, XIAOBAI_DB_HOST=host):
                receive = AsyncMock(side_effect=AssertionError('unexpected read'))
                publish = unittest.mock.Mock()
                with self.assertRaises(HTTPException) as caught:
                    await upload.accept(body(receive=receive), root=None, maximum=20,
                                        check_owner=lambda:None, publish=publish)
                self.assertEqual(caught.exception.status_code, 409)
                self.assertEqual(caught.exception.detail.code, 'attachment_direct_required')
                self.assertEqual(caught.exception.detail.side_effect_state, 'none')
                receive.assert_not_called()
                publish.assert_not_called()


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
        from tests.distributed_lab import owned_files
        root = Path(self.enterContext(TemporaryDirectory(dir=main.DATA / 'tmp')))
        (root / 'tmp').mkdir()
        self.enterContext(owned_files(root, api=True))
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
