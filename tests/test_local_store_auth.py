"""Exercise the development listener in a disposable directory, never on port 19000."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import os
from pathlib import Path
import secrets
import selectors
import shutil
import subprocess
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from shared import local_store_auth as auth


_ROOT = Path(__file__).resolve().parents[1]
_ENV = 'XIAOBAI_S3_LOCAL_STORE_TOKEN'
_HEADER = 'X-Xiaobai-Local-Store'
_BUCKET = 'xiaobai-ds'
_LOOPBACK = 'http://127.0.0.1:19000'
# Override the listener in the child only. No runtime switch can change the production port.
_LAUNCH = """
const http = require('node:http');
const listen = http.Server.prototype.listen;
http.Server.prototype.listen = function (port, address) {
  if (port !== 19000 || address !== '127.0.0.1') process.exit(2);
  this.on('listening', () => process.stdout.write(String(this.address().port) + '\\n'));
  return listen.call(this, 0, address);
};
require('./scripts/s3-local.cjs');
"""


def _client(endpoint, proxies=None):
    return boto3.session.Session().client(
        's3', endpoint_url=endpoint, region_name='us-east-1',
        aws_access_key_id='S3RVER', aws_secret_access_key='S3RVER',
        config=Config(proxies=proxies, signature_version='s3v4', s3={'addressing_style': 'path'},
                      connect_timeout=2, read_timeout=3, retries={'max_attempts': 0},
                      request_checksum_calculation='when_required'))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {_ENV: self.token, 'AWS_EC2_METADATA_DISABLED': 'true'}))

    def test_origin_and_credentials_are_exact(self):
        for url in (_LOOPBACK, _LOOPBACK + '/'):
            self.assertTrue(auth.is_local(url))
            self.assertTrue(auth.headers(urlsplit(url)) == [(_HEADER, self.token)])
        for bad in ('', 'a' * 63, 'a' * 65, 'G' * 64, 'A' * 64, 'a' * 64 + '\n'):
            with patch.dict(os.environ, {_ENV: bad}):
                with self.assertRaises(ValueError):
                    auth.headers(urlsplit(_LOOPBACK))
        os.environ.pop(_ENV)
        client = _client(_LOOPBACK, {})
        self.addCleanup(client.close)
        with self.assertRaises(ValueError):
            auth.configure_client(client)
        for url in ('http://localhost:19000', 'http://127.0.0.1:19001', 'https://127.0.0.1:19000',
                    'https://assets.invalid', _LOOPBACK + '@assets.invalid', _LOOPBACK + '/path'):
            self.assertFalse(auth.is_local(url))
            self.assertEqual(auth.headers(urlsplit(url)), [])

    def test_nonlocal_client_unchanged_and_proxy_rejected(self):
        proxy = {'http': 'http://proxy.invalid'}
        local = _client(_LOOPBACK, proxy)
        self.addCleanup(local.close)
        with self.assertRaises(ValueError):
            auth.configure_client(local)
        other = _client('http://127.0.0.1:19001', proxy)
        self.addCleanup(other.close)
        auth.configure_client(other)
        with patch.object(other._endpoint.http_session, 'send', side_effect=RuntimeError('blocked')) as send:
            with self.assertRaisesRegex(RuntimeError, 'blocked'):
                other.list_buckets()
        self.assertNotIn(_HEADER, send.call_args.args[0].headers)

    def test_redirect_cannot_send_to_other_host(self):
        local = _client(_LOOPBACK, {})
        self.addCleanup(local.close)
        auth.configure_client(local)
        auth.configure_client(local)
        seen = []

        def redirected(request, **kwargs):
            seen.append(request)
            request.url = _LOOPBACK + '@outside.invalid/path'

        local.meta.events.register_first('before-send.s3', redirected)
        with patch.object(local._endpoint.http_session, 'send') as send:
            with self.assertRaisesRegex(ValueError, 'unexpected local storage'):
                local.list_buckets()
        send.assert_not_called()
        self.assertNotIn(_HEADER, seen[0].headers)
        self.assertIn('Authorization', seen[0].headers)


@unittest.skipUnless(shutil.which('node'), 'requires Node.js')
class LocalServerTests(unittest.TestCase):
    def setUp(self):
        base = _ROOT / '.data' / 'tmp'
        base.mkdir(parents=True, exist_ok=True)
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))
        self.env = {'XIAOBAI_DATA': str(self.data), 'PATH': os.environ['PATH']}

    def test_missing_or_invalid_token_never_starts(self):
        module = self.data / 's3-runtime/node_modules/s3rver'
        module.mkdir(parents=True)
        (module / 'index.js').write_text('process.exit(2)')  # Must fail before even importing S3.
        for bad in (None, 'a' * 63, 'A' * 64, '0' * 65):
            env = self.env.copy()
            if bad:
                env[_ENV] = bad
            child = subprocess.run(['node', '-e', _LAUNCH], cwd=_ROOT, env=env,
                                   capture_output=True, timeout=5)
            self.assertEqual(child.returncode, 1)
            self.assertFalse(child.stdout or child.stderr)
            self.assertFalse((self.data / 's3-store').exists())

    def start(self):
        default = _ROOT / '.data' / 's3-runtime' / 'node_modules'
        modules = Path(os.environ.get('XIAOBAI_TEST_S3_MODULES', default))
        if not (modules / 's3rver').is_dir():
            self.skipTest('set XIAOBAI_TEST_S3_MODULES to a local node_modules containing s3rver')
        runtime = self.data / 's3-runtime'
        runtime.mkdir()
        (runtime / 'node_modules').symlink_to(modules.resolve(), target_is_directory=True)
        self.token = secrets.token_hex(32)
        child = subprocess.Popen(['node', '-e', _LAUNCH], cwd=_ROOT, env={**self.env, _ENV: self.token},
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop, child)
        with selectors.DefaultSelector() as poll:
            poll.register(child.stdout, selectors.EVENT_READ)
            self.assertTrue(poll.select(7))
            line = os.read(child.stdout.fileno(), 32)
        self.assertTrue(line.strip().isdigit())
        self.port = int(line)
        self.assertNotEqual(self.port, 19000)
        self.endpoint = f'http://127.0.0.1:{self.port}'
        self.enterContext(patch.object(auth, '_ORIGIN', self.endpoint))
        self.enterContext(patch.dict(os.environ, {_ENV: self.token, 'HTTP_PROXY': 'http://proxy.invalid',
                                                  'NO_PROXY': '', 'AWS_EC2_METADATA_DISABLED': 'true'}))
        self.client = _client(self.endpoint, {})
        self.addCleanup(self.client.close)
        auth.configure_client(self.client)

    def stop(self, child):
        child.terminate()
        try:
            out, err = child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise
        self.assertFalse(out or err)
        for path in (self.data / 's3-store').rglob('*'):
            if path.is_file():
                self.assertFalse(self.token.encode() in path.read_bytes())

    def denied(self, method, fields=(), *, key='test'):
        conn = HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.putrequest(method, '/xiaobai-ds/' + key)
            for key, value in fields:
                conn.putheader(key, value)
            conn.endheaders()
            response = conn.getresponse()
            self.assertEqual(response.status, 403)
            self.assertEqual(response.read(256), b'')
            self.assertFalse(self.token in str(response.headers))
        finally:
            conn.close()

    def test_isolated_node_sdk_and_anonymous_access(self):
        self.start()
        key = dict(Bucket=_BUCKET, Key='test')
        with self.assertLogs('botocore.endpoint', level='DEBUG') as logs:
            self.client.put_object(**key, Body=b'private')
        self.assertFalse(self.token in str(logs.output))
        self.assertFalse(self.token in str([record.getMessage() for record in logs.records]))
        self.assertFalse(any(self.token.encode() in p.read_bytes()
                             for p in (self.data / 's3-store').rglob('*') if p.is_file()))
        with patch.dict(os.environ, {_ENV: secrets.token_hex(32)}):
            with self.assertRaises(ClientError) as denied:
                self.client.get_object(**key)
            self.assertEqual(denied.exception.response['ResponseMetadata']['HTTPStatusCode'], 403)
        for method in ('GET', 'HEAD', 'PUT', 'DELETE', 'POST', 'OPTIONS'):
            self.denied(method)
        self.denied('PUT', [('Expect', '100-continue'), ('Content-Length', '5')])
        self.denied('GET', [(_HEADER, self.token)])
        self.denied('GET', [(_HEADER, self.token)] * 2)
        self.denied('GET', [(_HEADER, 'f' * 64)])
        self.denied('GET', [(_HEADER, 'short')])
        signed_only = _client(self.endpoint, {})
        self.addCleanup(signed_only.close)
        with self.assertRaises(ClientError) as caught:
            signed_only.get_object(**key)
        self.assertEqual(caught.exception.response['ResponseMetadata']['HTTPStatusCode'], 403)

        def read(_):
            with self.client.get_object(**key)['Body'] as stream:
                return stream.read(32)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(read, range(12))), [b'private'] * 12)
        self.assertEqual(self.client.head_object(**key)['ContentLength'], 7)
        self.assertEqual(self.client.list_objects_v2(Bucket=_BUCKET, MaxKeys=2)['KeyCount'], 1)
        self.client.delete_object(**key)
        with self.assertRaises(ClientError) as error:
            self.client.get_object(**key)
        self.assertEqual(error.exception.response['ResponseMetadata']['HTTPStatusCode'], 404)

    def test_real_platform_clients_and_empty_attachment(self):
        from shared import direct_storage
        from shared.objects import ObjectStore, digest

        self.start()
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_S3_ENDPOINT': self.endpoint, 'XIAOBAI_S3_BUCKET': _BUCKET,
            'XIAOBAI_BOS_BUCKET': 'unrelated', 'AWS_ACCESS_KEY_ID': 'S3RVER',
            'AWS_SECRET_ACCESS_KEY': 'S3RVER', 'AWS_DEFAULT_REGION': 'us-east-1',
            'AWS_CONFIG_FILE': os.devnull, 'AWS_SHARED_CREDENTIALS_FILE': os.devnull}))
        self.enterContext(patch('boto3.DEFAULT_SESSION', None))
        store = ObjectStore.attachments()
        self.addCleanup(store.client.close)
        self.assertIsNone(store.profile)
        direct_storage.validate_storage(store)
        source = self.data / 'source'
        for idx, content in enumerate((b'', b'nonempty' * 32768)):
            with self.subTest(size=len(content)):
                source.write_bytes(content)
                ref = digest(source)
                key = store.key(ref)
                asyncio.run(direct_storage.transfer(store, 'PUT', ref, source, monotonic() + 5, attachment=True))
                self.denied('GET', key=key)
                self.denied('HEAD', key=key)
                copy = self.data / f'copy-{idx}'
                store.get(ref, copy)
                self.assertEqual(digest(copy), ref)
                self.assertEqual(store.put(source), ref)
                if content:
                    native = self.data / 'native'
                    asyncio.run(direct_storage.transfer(store, 'GET', ref, native, monotonic() + 5))
                    self.assertEqual(digest(native), ref)
                store.client.delete_object(Bucket=_BUCKET, Key=key)
