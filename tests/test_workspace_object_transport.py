"""Synthetic wire replies. No DNS, sockets, credentials or live object store."""
import asyncio
import hashlib
import os
from pathlib import Path
import tempfile
from threading import BoundedSemaphore
import unittest
from unittest.mock import AsyncMock, Mock, patch

from shared import direct_local, direct_storage
from shared.errors import OperationError
from shared.objects import ObjectStore, digest
from shared.storage_budget import BOSS_ORIGIN


def response(body=b'', tag=b'ETag: original\r\n', status=200):
    return (b'HTTP/1.1 %d Test\r\nContent-Length: %d\r\n' % (status, len(body))
            + tag + b'\r\n' + body)


class WorkspaceTransport(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_BOS_BUCKET': 'isolated', 'XIAOBAI_BOS_ENDPOINT': BOSS_ORIGIN,
            'XIAOBAI_BOS_REGION': 'us-east-1', 'XIAOBAI_BOS_ACCESS_KEY_ID': 'fixture-access',
            'XIAOBAI_BOS_SECRET_ACCESS_KEY': 'fixture-secret', 'XIAOBAI_BOS_PREFIX': 'owned',
            'AWS_CONFIG_FILE': os.devnull, 'AWS_SHARED_CREDENTIALS_FILE': os.devnull,
            'AWS_EC2_METADATA_DISABLED': 'true'}))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('socket')))
        self.enterContext(patch('socket.getaddrinfo', side_effect=AssertionError('DNS')))
        self.enterContext(patch('shared.direct_bos._resolve', return_value=[(2,1,6,'',('10.0.0.1',80))]))
        self.dial = self.enterContext(patch('asyncio.open_connection', side_effect=self.connect))
        self.enterContext(patch('boto3.DEFAULT_SESSION', None))
        self.store = ObjectStore(retry_attempts=0)
        self.addCleanup(self.store.client.close)
        self.sdk = self.enterContext(patch.object(self.store.client, '_make_api_call',
                                                  side_effect=AssertionError('SDK')))
        self.log = self.enterContext(patch('shared.telemetry.event'))
        self.slot = BoundedSemaphore(1)
        self.enterContext(patch.dict(direct_local._IO, workspace=self.slot))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'workspace' / 'data'
        self.path.parent.mkdir()
        self.data = bytes(range(256)) * 1100
        self.path.write_bytes(self.data)
        self.ref = digest(self.path)
        self.replies, self.sent, self.closed = [], [], []

    def tearDown(self):
        self.sdk.assert_not_called()
        self.assertEqual(self.replies, [])
        self.assertEqual(len(self.closed), len(self.sent))
        self.assertTrue(self.slot.acquire(blocking=False))
        for secret in ('fixture-access', 'fixture-secret', 'Authorization', BOSS_ORIGIN, 'fixture-private'):
            self.assertNotIn(secret, str(self.log.call_args_list))

    async def connect(self, host, port, **options):
        self.assertEqual((host, port), ('10.0.0.1', 80))
        payload = bytearray()
        self.sent.append(payload)
        writer = Mock(drain=AsyncMock())
        writer.write.side_effect = payload.extend
        writer.transport.abort.side_effect = lambda: self.closed.append(True)
        reply = self.replies.pop(0)
        stream = asyncio.StreamReader()
        if callable(reply):
            stream.read = reply
        elif isinstance(reply, Exception):
            stream.set_exception(reply)
        else:
            stream.feed_data(reply)
            stream.feed_eof()
        return stream, writer

    def requests(self):
        result = []
        for payload in self.sent:
            header, body = bytes(payload).split(b'\r\n\r\n', 1)
            request, *fields = header.split(b'\r\n')
            method, path, version = request.split()
            self.assertEqual(version, b'HTTP/1.1')
            fields = dict(item.split(b': ', 1) for item in map(bytes.lower, fields))
            self.assertNotIn(b'expect', fields)
            self.assertEqual(fields[b'connection'], b'close')
            self.assertNotIn(b'?', path)
            if method == b'PUT':
                self.assertEqual(int(fields[b'content-length']), len(body))
                self.assertEqual(fields[b'x-amz-content-sha256'], hashlib.sha256(body).hexdigest().encode())
            result.append((method.decode(), path.decode(), body))
        return result

    def key(self, ref):
        return '/isolated/' + self.store.key(ref)

    def events(self):
        return [call.args[0] for call in self.log.call_args_list]

    def test_empty_then_multiblock_snapshot_and_staged_hydration(self):
        zero = self.path.with_name('a-empty')
        zero.write_bytes(b'')
        self.replies = [response(), response(tag=b'Etag: "opaque-3"\r\n'), response(), response(self.data)]
        refs = self.store.snapshot(self.path.parent, portable=True, max_changes=2)
        self.assertEqual(refs, {zero.name: digest(zero), self.path.name: self.ref})
        self.assertEqual(self.store.snapshot(self.path.parent, previous=refs, max_changes=2), refs)
        self.store.hydrate(refs, self.root / 'out')
        self.assertEqual((self.root / 'out' / 'data').read_bytes(), self.data)
        self.assertEqual((self.root / 'out' / zero.name).read_bytes(), b'')
        a, b = self.key(digest(zero)), self.key(self.ref)
        self.assertEqual(self.requests(), [('PUT', a, b''), ('PUT', b, self.data), ('GET', a, b''), ('GET', b, b'')])
        self.assertNotIn('object.put.unknown', self.events())

    def test_missing_malformed_or_lost_receipt_checks_original_once(self):
        for broken in (b'', TimeoutError('fixture-private'), response(tag=b''),
                       response(tag=b'HTTP/1.1 200 OK\r\nETag: invalid\r\n'),
                       response(tag=b'ETag: one\r\nETag: two\r\n'), response(status=503)):
            with self.subTest(reply=type(broken).__name__):
                self.log.reset_mock()
                self.replies = [broken, response(self.data)]
                self.assertEqual(self.store.put(self.path), self.ref)
                self.assertEqual(self.requests()[-2:], [('PUT', self.key(self.ref), self.data),
                                                       ('GET', self.key(self.ref), b'')])
                self.assertEqual(self.events(), ['object.put.start', 'media.storage_failed',
                                 'object.put.unknown', 'object.put.reconciled', 'object.put.end'])

    def test_failed_readback_cannot_authorize_retry_or_publication(self):
        for broken in (response(status=404), response(status=403), response(self.data[:-1]),
                       response(bytes(len(self.data))), response(self.data, tag=b''), TimeoutError()):
            with self.subTest(reply=type(broken).__name__):
                self.log.reset_mock()
                self.replies = [TimeoutError('fixture-private'), broken]
                with self.assertRaises(OperationError) as caught:
                    self.store.snapshot(self.path.parent, max_changes=1)
                failure = caught.exception.failure
                self.assertEqual((failure.code, failure.retryable, failure.side_effect_state),
                                 ('storage_write_failed', False, 'unknown'))
                self.assertIsInstance(caught.exception.__cause__.__cause__, TimeoutError)
                self.assertNotIn('object.put.end', self.events())
                self.assertEqual(self.events()[-2:], ['object.put.reconciliation_failed', 'object.access_failed'])
                self.assertEqual(self.requests()[-2:], [('PUT', self.key(self.ref), self.data),
                                                       ('GET', self.key(self.ref), b'')])

    def test_destination_drift_does_not_lookup_a_different_original(self):
        async def drift(_):
            os.environ['XIAOBAI_BOS_PREFIX'] = 'other'
            raise TimeoutError()
        self.replies = [drift]
        with self.assertRaises(OperationError) as caught:
            self.store.put(self.path)
        self.assertEqual(caught.exception.failure.side_effect_state, 'unknown')
        self.assertEqual(len(self.sent), 1)

    def test_rejected_write_and_preconnect_failure_do_not_trigger_lookup(self):
        self.replies = [response(status=403)]
        with self.assertRaises(OperationError) as caught:
            self.store.put(self.path)
        self.assertEqual(caught.exception.failure.code, 'storage_access_denied')
        self.dial.side_effect = ConnectionRefusedError()
        with self.assertRaises(OperationError) as caught:
            self.store.put(self.path)
        self.assertEqual(caught.exception.failure.side_effect_state, 'none')
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.dial.call_count, 2)
        self.assertNotIn('object.put.unknown', self.events())

    def test_bad_get_never_replaces_prior_destination(self):
        dest = self.root / 'dest'
        dest.write_bytes(b'prior')
        for reply, code in ((response(status=404), 'stored_file_missing'),
                            (response(bytes(len(self.data))), 'stored_file_corrupt'),
                            (response(self.data, tag=b''), 'storage_read_failed')):
            self.replies = [reply]
            with self.assertRaises(OperationError) as caught:
                self.store.get(self.ref, dest)
            self.assertEqual(caught.exception.failure.code, code)
            self.assertEqual(dest.read_bytes(), b'prior')

    def test_cancel_during_wait_closes_connection_and_releases_slot(self):
        async def verify():
            started = asyncio.Event()
            async def stall(_):
                started.set()
                await asyncio.Future()
            self.replies = [stall]
            task = asyncio.create_task(direct_storage.workspace_transfer(self.store, 'PUT', self.ref, self.path))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(self.dial.call_count, 1)
        asyncio.run(verify())

    def test_source_changed_before_last_block_cannot_be_published(self):
        self.replies = [response()]
        self.path.write_bytes(bytes(self.ref['size']))
        with self.assertRaisesRegex(ValueError, 'Workspace snapshot changed'):
            asyncio.run(direct_storage.workspace_transfer(self.store, 'PUT', self.ref, self.path))
        self.assertEqual(len(self.sent), 1)
        self.assertLess(len(bytes(self.sent[0]).split(b'\r\n\r\n', 1)[1]), self.ref['size'])

    def test_slot_and_expired_deadline_prevent_an_extra_request(self):
        from time import monotonic
        async def verify():
            async with direct_local.workspace_io(monotonic()+1):
                with patch.object(direct_storage, 'value', return_value=.01):
                    with self.assertRaises(TimeoutError):
                        await direct_storage.workspace_transfer(self.store, 'PUT', self.ref, self.path)
                self.dial.assert_not_called()
        asyncio.run(verify())

    def test_local_close_does_not_mask_missing_receipt(self):
        from contextlib import ExitStack
        close = ExitStack.close
        def close_first(stack):
            close(stack)
            if len(self.sent) == 1:
                raise OSError('fixture-private')
        self.replies = [TimeoutError(), response(self.data)]
        with patch.object(ExitStack, 'close', close_first):
            self.assertEqual(self.store.put(self.path), self.ref)
        self.assertEqual([row[0] for row in self.requests()], ['PUT', 'GET'])
        self.assertIn('media.storage_close_failed', self.events())
