"""BOSS transport doubles with synthetic credentials and no network calls."""

import asyncio
from datetime import datetime
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
from threading import BoundedSemaphore
from time import monotonic
import unittest
from unittest.mock import AsyncMock, Mock, patch

from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from shared import direct_archive as archive, direct_local, direct_storage
from shared.direct_media import Result
from shared.direct_outputs import CollectedOutput
from shared.errors import OperationError
from shared.media_routes import AcceptedRequest
from shared.objects import ObjectStore
from test_direct_archive import end, resumed
from test_direct_media_adapters import adapter, SCOPE
from test_direct_outputs import URL


class NativeStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.origin = "http://shjd-boss.bilibili.co"
        self.peers = [(2,1,6,'',('10.1.2.3',80)), (2,1,6,'',('172.17.2.1',80))]
        self.resolve = self.enterContext(patch("shared.direct_bos._resolve",return_value=self.peers))
        self.dial = self.enterContext(patch("asyncio.open_connection",side_effect=self.mock_connection))
        self.enterContext(patch.dict(os.environ, {
            "XIAOBAI_BOS_BUCKET": "isolated", "XIAOBAI_BOS_ENDPOINT": self.origin,
            "XIAOBAI_BOS_REGION": "us-east-1", "XIAOBAI_BOS_ACCESS_KEY_ID": "fixture-access",
            "XIAOBAI_BOS_SECRET_ACCESS_KEY": "fixture-secret", "XIAOBAI_BOS_PREFIX":"owned",
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true", "HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}))
        self.enterContext(patch("boto3.DEFAULT_SESSION", None))
        self.store = ObjectStore(retry_attempts=0)
        self.addCleanup(self.store.client.close)
        self.enterContext(patch.object(self.store.client, "_make_api_call", side_effect=AssertionError("SDK")))
        self.sync = self.enterContext(patch.object(archive, "run_storage", side_effect=AssertionError("sync")))
        self.logs = self.enterContext(patch("shared.direct_storage.report"))
        self.app = self.enterContext(patch("shared.direct_archive.report"))
        self.slots = BoundedSemaphore(1)
        self.enterContext(patch.dict(direct_local._IO, storage=self.slots))
        root = Path(__file__).resolve().parents[1] / ".data" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.calls = []
        self.objects = {}
        self.prior = AcceptedRequest(adapter("ark-video").route, SCOPE.request, "original")
        self.item = Result("succeeded", artifact=URL, accepted=self.prior)
        self.problem = None
        self.stalled = asyncio.Event()
        self.disconnected = asyncio.Event()

    def tearDown(self):
        self.sync.assert_not_called()
        self.assertFalse(list(self.directory.glob("archive-*")))
        self.assertTrue(self.slots.acquire(blocking=False))
        for secret in ("fixture-access", "fixture-secret", "fixture-token", "signature", "Authorization", self.origin):
            self.assertNotIn(secret, repr((self.logs.call_args_list, self.app.call_args_list)))

    def valid(self, method, target, headers, body):
        digest = hashlib.sha256(body).hexdigest()
        if method == "PUT" and target != "/isolated/owned/runtime/sha256/" + digest[:2] + "/" + digest:
            return False
        request = AWSRequest(method=method, url=self.origin + target, data=body)
        if method == "PUT":
            request.headers["Content-Length"] = str(len(body))
        auth = S3SigV4Auth(Credentials("fixture-access", "fixture-secret"), "s3", "us-east-1")
        stamp = datetime.strptime(headers["x-amz-date"], "%Y%m%dT%H%M%SZ")
        with patch("botocore.auth.datetime.datetime") as clock, patch("botocore.auth.logger.debug"):
            clock.utcnow.return_value = stamp
            auth.add_auth(request)
        return (headers["host"] == self.origin.split("//")[1] and
                headers["x-amz-content-sha256"] == digest and
                "x-amz-security-token" not in headers and
                headers["authorization"] == request.headers["Authorization"])

    async def mock_connection(self, host, port, **options):
        self.assertEqual((host, port), ("10.1.2.3", 80))
        stream = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        writer.transport.abort.side_effect = self.disconnected.set
        request = bytearray()
        writer.write.side_effect = request.extend

        async def read(size):
            if request:
                head, body = bytes(request).split(b"\r\n\r\n",1)
                request.clear()
                line, *fields = head.decode().split("\r\n")
                method, target, _ = line.split()
                self.calls.append(method)
                headers = dict(field.split(": ",1) for field in fields)
                self.assertTrue(self.valid(method, target, {k.lower():v for k,v in headers.items()}, body))
                if self.problem == "stall":
                    self.stalled.set()
                    await asyncio.Future()
                elif self.problem == "redirect":
                    stream.feed_data(b"HTTP/1.1 307 Moved\r\nLocation: /retry\r\nContent-Length: 0\r\n\r\n")
                elif self.problem != "disconnect":
                    if method == "PUT":
                        self.objects[target] = body
                    data = b"" if method == "PUT" else self.objects[target]
                    length = len(data)
                    if method == "GET":
                        if self.problem == "truncated":
                            data = data[:-1]
                        if self.problem == "extra":
                            length += 1
                            data += b"x"
                        if self.problem == "corrupt":
                            data = bytes(length)
                    stream.feed_data(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode() + data)
                stream.feed_eof()
            return await stream.read(size)
        return Mock(read=read), writer

    def save(self, item=None, *, until=None):
        return archive.async_archive_result(self.store, self.directory, SCOPE, item or self.item,
                                            deadline=until or end())

    def restore(self, attempt):
        return archive.async_restore_result(self.store, self.directory, attempt, deadline=end())

    async def test_one_signed_exchange_per_operation_and_bound_restore(self):
        with patch("botocore.auth.logger.debug") as debug:
            ref = await self.save()
            self.assertEqual(await self.restore(resumed(ref, self.prior)), self.item)
            debug.assert_not_called()
        with self.assertRaises(OperationError):
            await self.restore(resumed(ref, replace(self.prior, provider_task_id="different")))
        with self.assertRaises(OperationError):
            await self.restore(resumed(ref, self.prior, replace(SCOPE, owner="other")))
        self.assertEqual(self.calls, ["PUT", "GET", "GET", "GET", "GET"])
        self.assertNotIn("signature", ref)

    async def test_multi_chunk_receipt_and_output(self):
        data = bytes(range(256)) * 4097
        item = Result("succeeded", artifact=data)
        ref = await self.save(item)
        self.assertEqual(await self.restore(resumed(ref)), item)
        path = self.directory / "file"
        path.write_bytes(data)
        path.chmod(0o600)
        sha = hashlib.sha256(data).hexdigest()
        output = CollectedOutput(path, sha, len(data), "image/png", 1, 1, 1, 0, False)
        self.assertEqual(await archive.async_archive_output(self.store, output, deadline=end()),
                         {"size": len(data), "sha256": sha})
        path.write_bytes(bytes(len(data)))
        with self.assertRaises(OperationError):
            await archive.async_archive_output(self.store, output, deadline=end())
        self.assertEqual(self.calls, ["PUT", "GET", "GET", "PUT", "GET"])

    async def test_no_second_attempt_after_any_failure(self):
        for problem in ("disconnect", "redirect", "truncated", "extra", "corrupt"):
            with self.subTest(problem=problem):
                self.calls.clear()
                self.problem = problem
                with self.assertRaises(OperationError) as outcome:
                    await self.save()
                self.assertEqual(outcome.exception.failure.side_effect_state, "completed")
                self.assertEqual(self.calls, ["PUT"] if problem in ("disconnect", "redirect") else ["PUT", "GET"])
                self.assertFalse(list(self.directory.iterdir()))

    async def test_cancel_releases_connection_and_slot(self):
        self.problem = "stall"
        task = asyncio.create_task(self.save())
        await asyncio.wait_for(self.stalled.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.disconnected.wait(), 2)
        self.assertEqual(self.calls, ["PUT"])
        self.assertFalse(list(self.directory.iterdir()))
        self.problem = None
        await self.save()

    async def test_total_timeout_includes_slot_and_response(self):
        with self.slots:
            with self.assertRaises(OperationError):
                await self.save(until=monotonic() + .05)
        self.assertEqual(self.calls, [])
        self.problem = "stall"
        with self.assertRaises(OperationError):
            await self.save(until=monotonic() + .3)
        await asyncio.wait_for(self.disconnected.wait(), 2)
        self.assertEqual(self.calls, ["PUT"])

    async def test_startup_preflight_signs_without_io_or_disclosing_identity(self):
        with patch("asyncio.open_connection", side_effect=AssertionError("network")) as dial, \
                patch("botocore.auth.logger.debug") as debug:
            direct_storage.validate_storage(self.store)
            for endpoint in ("http://10.0.0.3:8080", "http://192.168.0.10", "http://172.16.1.2/",
                             "http://8.8.8.8", "http://169.254.169.254", "http://100.64.0.1",
                             "http://10.0.0.1:65536", "http://private.invalid", "http://10.0.0.1/extra",
                             "http://10.0.0.1/?signature=fixture-token", "http://fixture-secret@10.0.0.1"):
                with patch.dict(os.environ, XIAOBAI_BOS_ENDPOINT=endpoint), \
                        patch.object(type(self.store.client.meta), "endpoint_url", endpoint), \
                        self.assertRaises(ValueError) as error:
                    direct_storage.validate_storage(self.store)
                self.assertEqual(str(error.exception), "invalid private storage configuration")
            dial.assert_not_called()
            debug.assert_not_called()
        self.assertEqual(self.calls, [])

    async def test_fixed_boss_origin_resolves_once_per_exchange_and_preserves_host(self):
        direct_storage.validate_storage(self.store)
        self.resolve.assert_not_awaited()
        ref = await self.save()
        self.assertEqual(await self.restore(resumed(ref,self.prior)),self.item)
        self.assertEqual(self.resolve.await_count,3)
        self.assertTrue(all(c.args[:2]==('shjd-boss.bilibili.co',80) for c in self.resolve.await_args_list))
        self.assertEqual(self.calls,['PUT','GET','GET'])

    async def test_domain_aliases_mixed_dns_and_unexpected_ports_are_refused(self):
        from shared import direct_bos
        origin = 'http://shjd-boss.bilibili.co'
        with patch('asyncio.open_connection',side_effect=AssertionError('external network')) as dial:
            for alias in (origin+'.invalid',origin+':80',origin+'?x=1',origin+'/arbitrary',
                          origin.replace('http:','https:'),'http://unexpected.invalid'):
                with patch.dict(os.environ,XIAOBAI_BOS_ENDPOINT=alias), \
                        patch.object(type(self.store.client.meta),'endpoint_url',alias), \
                        self.assertRaises(ValueError):
                    direct_storage.validate_storage(self.store)
            for invalid in ('127.0.0.1','169.254.169.254','8.8.8.8','::1'):
                peers = [(2,1,6,'',('10.0.0.1',80)), (2,1,6,'',(invalid,80))]
                with patch.dict(os.environ,XIAOBAI_BOS_ENDPOINT=origin), \
                        patch.object(type(self.store.client.meta),'endpoint_url',origin), \
                        patch.object(direct_bos,'_resolve',return_value=peers), self.assertRaises(OperationError):
                    await self.save()
            dial.assert_not_called()
        self.assertEqual(self.calls,[])

    async def test_receipt_cap_includes_header_and_is_checked_before_io(self):
        configured = archive.value
        with patch.object(archive, "value", side_effect=lambda key: 64 if key == "MAX_UPLOAD_BYTES" else configured(key)):
            with self.assertRaises(OperationError):
                await self.save(Result("succeeded", artifact=b"x"))
            with self.assertRaises(OperationError):
                await self.restore(resumed("v1." + "f" * 64 + ".65"))
        self.assertEqual(self.calls, [])

    async def test_drift_and_invalid_binding_rejected_before_connection(self):
        for change in ({"XIAOBAI_BOS_ENDPOINT": self.origin + "/other"}, {"XIAOBAI_BOS_BUCKET": "other"}):
            with patch.dict(os.environ, change), self.assertRaises(OperationError):
                await self.save()
        with patch.object(self.store.client._request_signer, "_credentials", object()), self.assertRaises(OperationError):
            await self.save()
        with self.assertRaises(OperationError):
            await self.restore(resumed("v1.bad.123"))
        self.assertEqual(self.calls, [])
