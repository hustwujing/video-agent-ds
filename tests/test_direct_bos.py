"""Synthetic signed requests over loopback. No real bucket, credentials or DNS."""
import asyncio
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import socket
import tempfile
from time import monotonic
from urllib.parse import urlsplit
import unittest
from unittest.mock import patch

from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from shared import direct_bos as bos


DATA = bytes(range(256)) * 1100
DIGEST = sha256(DATA).hexdigest()
DIRECT = dict(storage='bos', object_id='a' * 32, prefix='unit/images', size=len(DATA), etag='"etag-v1"')
CONTENT = dict(storage='bos', size=len(DATA), sha256=DIGEST)


class BosFetch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(__file__).resolve().parents[1] / '.data' / 'tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root))) / 'media'
        self.server = await asyncio.start_server(self.serve, '127.0.0.1', 0)
        self.addAsyncCleanup(self.close)
        self.port = self.server.sockets[0].getsockname()[1]
        self.origin = f'http://original.invalid:{self.port}'
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_BOS_ENDPOINT': self.origin, 'XIAOBAI_BOS_BUCKET': 'dummy',
            'XIAOBAI_BOS_REGION': 'test-region', 'XIAOBAI_BOS_ACCESS_KEY_ID': 'test-access',
            'XIAOBAI_BOS_SECRET_ACCESS_KEY': 'test-secret', 'HTTP_PROXY': 'http://127.0.0.1:1',
            'HTTPS_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': '', 'XIAOBAI_BOS_PUBLIC_ENDPOINT': 'invalid'}))
        self.resolve = self.enterContext(patch('socket.getaddrinfo', return_value=self.peers('10.0.0.7')))
        self.log = self.enterContext(patch.object(bos, 'report'))
        self.debug = self.enterContext(patch('botocore.auth.logger.debug'))
        open_connection = asyncio.open_connection

        async def loopback(host, port, **kw):
            if host != '10.0.0.7' or port != self.port:
                raise AssertionError('Unapproved origin')
            return await open_connection('127.0.0.1', self.port, **kw)
        self.connect = self.enterContext(patch('asyncio.open_connection', side_effect=loopback))
        self.calls = []
        self.problem = None
        self.stalled = asyncio.Event()
        self.gone = asyncio.Event()

    @staticmethod
    def peers(*ips):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', (ip, 80)) for ip in ips]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()

    def tearDown(self):
        for secret in ('test-access', 'test-secret', 'etag-v1', DIRECT['object_id'], DIGEST,
                       'Authorization', 'Signature', self.origin, '10.0.0.7'):
            self.assertNotIn(secret, repr(self.log.call_args_list))
        self.debug.assert_not_called()

    async def serve(self, reader, writer):
        try:
            request = await reader.readuntil(b'\r\n\r\n')
            lines = request.decode('ascii').split('\r\n')
            headers = dict(line.split(': ', 1) for line in lines[1:] if line)
            self.calls.append((lines[0], {k.lower(): v for k, v in headers.items()}))
            if self.problem == 'stall':
                self.stalled.set()
                await reader.read(1)
                self.gone.set()
                return
            if self.problem == 'redirect':
                writer.write(b'HTTP/1.1 307 Moved\r\nLocation: https://wrong.invalid\r\nContent-Length: 0\r\n\r\n')
            elif self.problem == 'refused':
                writer.write(b'HTTP/1.1 412 Changed\r\nContent-Length: 0\r\n\r\n')
            else:
                data = DATA[:-1] if self.problem == 'short' else DATA
                size = len(DATA) + int(self.problem == 'long')
                etag = 'etag-v2' if self.problem == 'changed' else 'etag-v1'
                extra = 'Content-Encoding: gzip\r\n' if self.problem == 'encoding' else ''
                if self.problem == 'bare':
                    extra += f'ETag: {etag}\r\n'
                elif self.problem == 'weak':
                    extra += f'ETag: W/"{etag}"\r\n'
                elif self.problem == 'duplicate':
                    extra += f'ETag: "{etag}"\r\n' * 2
                elif self.problem != 'missing':
                    extra += f'ETag: "{etag}"\r\n'
                writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n{extra}\r\n'.encode() + data)
            await writer.drain()
        except ConnectionError:
            self.gone.set()
        finally:
            writer.close()

    async def fetch(self, ref=DIRECT, seconds=3):
        return await bos.fetch_bos(ref, self.path, monotonic() + seconds)

    async def test_exact_target_signature_size_and_digest(self):
        cases = [(DIRECT, 'unit/images/direct/' + DIRECT['object_id']),
                 (dict(DIRECT, sha256=DIGEST), 'unit/images/direct/' + DIRECT['object_id']),
                 (CONTENT, 'sha256/' + DIGEST[:2] + '/' + DIGEST),
                 (dict(CONTENT, prefix='saved'), 'saved/objects/' + DIGEST[:2] + '/' + DIGEST[2:])]
        for ref, key in cases:
            with self.subTest(key=key):
                self.assertIsNone(await self.fetch(ref))
                self.assertEqual(self.path.read_bytes(), DATA)
                self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
                self.path.unlink()
                line, headers = self.calls[-1]
                self.assertEqual(line, f'GET /dummy/{key} HTTP/1.1')
                self.assertEqual(headers['host'], urlsplit(self.origin).netloc)
                self.assertEqual(headers.get('if-match'), ref.get('etag'))
                request = AWSRequest(method='GET', url=self.origin + '/dummy/' + key)
                if 'etag' in ref:
                    request.headers['If-Match'] = ref['etag']
                signer = S3SigV4Auth(Credentials('test-access', 'test-secret'), 's3', 'test-region')
                with patch('botocore.auth.datetime.datetime') as t, patch('botocore.auth.logger.debug'):
                    t.utcnow.return_value = datetime.strptime(headers['x-amz-date'], '%Y%m%dT%H%M%SZ')
                    signer.add_auth(request)
                self.assertEqual(headers['authorization'], request.headers['Authorization'])
        self.assertEqual(self.connect.await_count, len(cases))
        self.assertEqual(self.resolve.call_count, len(cases))

    async def test_rejection_corruption_no_fallback_or_retries(self):
        for reason in ('redirect', 'refused', 'short', 'long', 'encoding', 'weak', 'duplicate', 'missing', 'changed', 'sha', 'both'):
            with self.subTest(reason=reason):
                self.problem = reason
                self.calls.clear()
                ref = (dict(CONTENT if reason == 'sha' else DIRECT, sha256='0'*64)
                       if reason in ('sha', 'both') else DIRECT)
                kind = bos.VersionChanged if reason in ('changed', 'sha', 'both', 'refused') else OSError
                with self.assertRaisesRegex(kind, '^BOS original unavailable$'):
                    await self.fetch(ref)
                self.assertEqual(len(self.calls), 1)
                self.assertFalse(self.path.exists())

    async def test_private_staging_and_unquoted_etag(self):
        self.path.parent.chmod(0o750)
        with self.assertRaises(OSError):
            await self.fetch()
        self.path.parent.chmod(0o700)
        target = self.path.with_name("other")
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            await self.fetch()
        self.assertTrue(self.path.is_symlink())
        self.assertFalse(target.exists())
        self.connect.assert_not_called()
        self.path.unlink()
        self.problem = "bare"
        await self.fetch(dict(DIRECT, etag="etag-v1"))
        self.assertEqual(self.calls[0][1]['if-match'], DIRECT['etag'])
        self.assertEqual(self.path.read_bytes(), DATA)

    async def test_private_address_validation(self):
        for peers in ((), ('127.0.0.1',), ('169.254.169.254',), ('100.64.0.1',), ('8.8.8.8',),
                      ('10.0.0.7', '8.8.8.8'), ('192.168.1.2', '127.0.0.1'), ('10.0.0.7',) * 129):
            self.resolve.return_value = self.peers(*peers)
            with self.assertRaises(OSError):
                await self.fetch()
            self.assertFalse(self.path.exists())
        self.connect.assert_not_called()
        self.resolve.return_value = self.peers('172.16.2.3', '192.168.2.2')
        self.assertEqual(await bos._destination(urlsplit(self.origin), self.port, monotonic()+1), '172.16.2.3')
        self.resolve.return_value = self.peers('8.8.8.8')
        with patch.dict(os.environ, XIAOBAI_BOS_ENDPOINT='https://original.invalid'), self.assertRaises(OSError):
            await self.fetch()
        self.assertEqual(self.connect.call_args.args, ('8.8.8.8', 443))
        self.assertEqual(self.connect.call_args.kwargs['server_hostname'], 'original.invalid')
        self.assertTrue(self.connect.call_args.kwargs['ssl'].check_hostname)

    async def test_malformed_references_and_origins_before_network(self):
        for ref in (dict(DIRECT, storage='other'), dict(DIRECT, object_id='..'), dict(DIRECT, prefix='a/../b'),
                    dict(DIRECT, etag='*'), dict(DIRECT, etag='W/"weak"'), dict(DIRECT, etag='x\r\nHeader: value'),
                    dict(DIRECT, size=True), dict(DIRECT, size=50_000_001), dict(CONTENT, sha256='invalid'),
                    dict(CONTENT, url='http://destination'), dict(CONTENT, etag='wrong')):
            with self.assertRaises(OSError):
                await self.fetch(ref)
        for origin in ('https://x.invalid/a', 'https://user@x.invalid', 'http://x.invalid?key', 'http://127.0.0.1'):
            with patch.dict(os.environ, XIAOBAI_BOS_ENDPOINT=origin), self.assertRaises(OSError):
                await self.fetch()
        self.path.write_bytes(b'keep')
        with self.assertRaises(OSError):
            await self.fetch()
        self.assertEqual(self.path.read_bytes(), b'keep')
        self.connect.assert_not_called()
        self.resolve.assert_not_called()

    async def test_dns_failure_and_expired_deadline_never_connect(self):
        with self.assertRaises(TimeoutError):
            await self.fetch(seconds=-1)
        self.resolve.assert_not_called()
        self.resolve.side_effect = socket.gaierror('test-secret')
        with self.assertRaisesRegex(OSError, '^BOS original unavailable$'):
            await self.fetch()
        self.resolve.assert_called_once()
        self.connect.assert_not_called()
        self.assertFalse(self.path.exists())

    async def test_timeout_and_cancellation_close_socket(self):
        self.problem = 'stall'
        with self.assertRaises(TimeoutError):
            await self.fetch(seconds=.2)
        await asyncio.wait_for(self.gone.wait(), 2)
        self.assertFalse(self.path.exists())
        self.gone.clear()
        self.stalled.clear()
        pending = asyncio.create_task(self.fetch())
        await asyncio.wait_for(self.stalled.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        await asyncio.wait_for(self.gone.wait(), 2)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.calls), 2)


if __name__ == '__main__':
    unittest.main()
