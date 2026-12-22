"""Private export authorization and transport. No live DB, storage or network access."""
import asyncio
import hashlib
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import material_exports as route
from api.auth import owner
from api.resource_limit import ResourceLimit
from shared import db, material_exports as exports, material_export_delivery as delivery
from shared.api_gate import Gate


SIGNING = {'XIAOBAI_BOS_BUCKET':'owned','XIAOBAI_BOS_PREFIX':'owned/fixture',
           'XIAOBAI_BOS_ENDPOINT':'http://shjd-boss.bilibili.co','XIAOBAI_BOS_PUBLIC_ENDPOINT':'https://boss-shjd.biliapi.net',
           'XIAOBAI_BOS_REGION':'updream',
           'XIAOBAI_BOS_ACCESS_KEY_ID':'owned-test','XIAOBAI_BOS_SECRET_ACCESS_KEY':'owned-test','XIAOBAI_BOS_RETRIES':'0'}
KEY = 'a' * 32
URL = '/api/library/exports/' + KEY + '/download'
CONTENT = b'PK-abcd'
REF = {'sha256': hashlib.sha256(CONTENT).hexdigest(), 'size': len(CONTENT),
       'prefix': 'material-exports/v2/' + KEY}


@patch.dict('os.environ', {'XIAOBAI_BOS_BUCKET':'', 'XIAOBAI_BOS_PREFIX':'ignored'})
class PrivateExport(unittest.TestCase):
    def test_authority_rejects_archived_or_foreign_object_and_revoked_job(self):
        row = dict(job_key=KEY, scope='all', status='completed', phase='completed', total=1,
                   processed=1, byte_count=7, revision=8, ctime=None, completed_at=None,
                   error=None, result_ref=db.encode(REF), revocation_id=2)
        self.assertEqual(exports.public(row, revoked_id=2)['download_url'], '.' + URL)
        self.assertIsNone(exports.public(row, revoked_id=3)['download_url'])
        for change in ({'prefix': 'material-exports/' + KEY}, {'storage': 'bos'},
                       {'prefix': delivery.local_prefix('b' * 32)}, {'size': True}, {'sha256': 'bad'},
                       {'object_id': '1' * 32}):
            with self.subTest(change=change):
                record = dict(row, result_ref=db.encode({**REF, **change}))
                self.assertIsNone(exports.public(record, revoked_id=2)['download_url'])
                with patch.object(exports, 'get', return_value=record), patch.object(db, 'tx', side_effect=AssertionError):
                    with self.assertRaises(exports.ExportError) as caught:
                        exports.download('owner', KEY)
                    self.assertEqual(caught.exception.status, 410)

    def test_cleanup_cannot_delete_published_or_shared_objects(self):
        job = dict(verified=1, discard=0, job_key=KEY, local_ref=db.encode(REF))
        with patch.object(delivery, 'ObjectStore', side_effect=AssertionError), patch.object(db, 'tx', side_effect=AssertionError):
            for change in ({}, {'discard': 1}, {'verified': 0}, {'verified': 0, 'discard': 1,
                           'local_ref': db.encode({'size': 7, 'sha256': REF['sha256']})}):
                with self.assertRaises((ValueError, RuntimeError)):
                    delivery.remove_local({**job, **change})

    @patch.dict('os.environ', {'XIAOBAI_BOS_BUCKET':'owned', 'XIAOBAI_BOS_PREFIX':'/owned/dev/'})
    def test_private_prefix_rejects_foreign_bucket_scope_and_dual_prefix(self):
        ref = {**REF,'prefix':'owned/dev/'+REF['prefix']}
        self.assertTrue(delivery.private_export(KEY,ref))
        for prefix in (REF['prefix'], 'owned/dev/'+ref['prefix'], 'other/'+REF['prefix']):
            self.assertFalse(delivery.private_export(KEY,{**ref,'prefix':prefix}))

    @patch.dict('os.environ',SIGNING)
    @patch('botocore.httpsession.URLLib3Session.send',side_effect=AssertionError)
    def test_single_archive_put_and_verified_range_use_exact_key(self, send):
        from io import BytesIO
        from pathlib import Path
        import tempfile
        from botocore.stub import ANY, Stubber
        from shared import material_export_worker as packing
        from shared.objects import ObjectStore
        ref = {**REF,'prefix':delivery.local_prefix(KEY)}
        store = ObjectStore(retry_attempts=0)
        self.addCleanup(store.client.close)
        expected = 'owned/fixture/material-exports/v2/'+KEY+'/objects/'+REF['sha256'][:2]+'/'+REF['sha256'][2:]
        params = {'Bucket':'owned','Key':expected}
        stream = BytesIO(CONTENT)
        with tempfile.TemporaryDirectory() as directory, Stubber(store.client) as stub:
            source = Path(directory)/'owned.zip'
            source.write_bytes(CONTENT)
            stub.add_response('put_object',{},dict(params,Body=ANY,ContentLength=len(CONTENT),ContentType='application/zip'))
            stub.add_response('head_object',{'ContentLength':len(CONTENT)},params)
            stub.add_response('get_object',{'ContentLength':len(CONTENT),'Body':stream},dict(params,Range='bytes=0-6'))
            with patch.object(packing,'ObjectStore',return_value=store) as factory, patch.object(delivery,'local_upload') as mark:
                packing.publish_local({'job_key':KEY},source,ref)
                self.assertEqual([call.kwargs['pending'] for call in mark.call_args_list],[True,False])
                factory.assert_called_once_with(retry_attempts=0)
            store.verify_size(ref)
            self.assertEqual(b''.join(store.iter_bytes(ref,0,len(CONTENT)-1)),CONTENT)
            self.assertTrue(stream.closed)
            stub.assert_no_pending_responses()
            send.assert_not_called()

    @patch('botocore.httpsession.URLLib3Session.send',side_effect=AssertionError)
    def test_download_redirect_is_bound_to_method_and_exact_archive(self,send):
        from run_real_material_exports import validate_location
        from urllib.parse import parse_qs, urlsplit
        app = FastAPI()
        app.include_router(route.router, prefix='/api/library')
        app.dependency_overrides[owner] = lambda: 'owner'
        ref = {**REF,'prefix':'owned/fixture/'+REF['prefix']}
        with patch.dict('os.environ',SIGNING), TestClient(app) as client, patch.object(exports, 'download', return_value=ref) as download:
            signatures = []
            for method in ('GET','HEAD'):
                response = client.request(method, URL, headers={'Range':'bytes=1-3'}, follow_redirects=False)
                self.assertEqual(response.status_code, 307)
                self.assertEqual(response.headers['cache-control'], 'private, no-store')
                self.assertEqual(response.headers['referrer-policy'], 'no-referrer')
                target = response.headers['location']
                validate_location(target, KEY, ref)
                signatures.append(parse_qs(urlsplit(target).query)['X-Amz-Signature'])
                download.assert_called_with('owner', KEY)
                send.assert_not_called()
            self.assertTrue(signatures[0] != signatures[1])
            download.side_effect = exports.ExportError('已下架','export_revoked',409)
            response = client.get(URL, follow_redirects=False)
            self.assertEqual(response.status_code,409)
            self.assertNotIn('location',response.headers)


class PrivateResponse(unittest.IsolatedAsyncioTestCase):
    async def test_redirect_slots_limited_through_response_and_released_on_disconnect(self):
        for path in (URL, '/api/library/items/x/download', '/api/library/examples/x/download'):
            self.assertEqual(Gate.category('GET', path), 'resource')
            self.assertEqual(Gate.category('HEAD', path), 'resource')
        started = asyncio.Event()
        scope = dict(type='http', path=URL, method='GET', headers=[], asgi={'spec_version': '2.4'})
        async def receive():
            await asyncio.Future()
        async def send(message):
            if message['type'] == 'http.response.start':
                started.set()
                await asyncio.Future()
        async def app(scope, receive, send):
            await send({'type':'http.response.start','status':307})
        gate = ResourceLimit(app)
        gate.limit = 1
        result = []
        async def capture(message):
            result.append(message)
        slow = asyncio.create_task(gate(dict(scope), receive, send))
        await asyncio.wait_for(started.wait(), 1)
        await gate(dict(scope), receive, capture)
        self.assertEqual(result[0]['status'], 503)
        self.assertEqual(gate.active, 1)
        slow.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await slow
        self.assertEqual(gate.active, 0)
