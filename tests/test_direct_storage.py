"""Loopback-only private S3 peer, synthetic static credentials, no SDK network calls."""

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
from unittest.mock import patch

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
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.addAsyncCleanup(self.shutdown)
        self.origin = "http://127.0.0.1:" + str(self.server.sockets[0].getsockname()[1])
        self.enterContext(patch.dict(os.environ, {
            "XIAOBAI_S3_BUCKET": "isolated", "XIAOBAI_S3_ENDPOINT": self.origin,
            "AWS_DEFAULT_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "fixture-access",
            "AWS_SECRET_ACCESS_KEY": "fixture-secret", "AWS_SESSION_TOKEN": "fixture-token",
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

    async def shutdown(self):
        self.server.close()
        await self.server.wait_closed()

    def tearDown(self):
        self.sync.assert_not_called()
        self.assertFalse(list(self.directory.glob("archive-*")))
        self.assertTrue(self.slots.acquire(blocking=False))
        for secret in ("fixture-access", "fixture-secret", "fixture-token", "signature", "Authorization", self.origin):
            self.assertNotIn(secret, repr((self.logs.call_args_list, self.app.call_args_list)))

    def valid(self, method, target, headers, body):
        digest = hashlib.sha256(body).hexdigest()
        if method == "PUT" and target != "/isolated/sha256/" + digest[:2] + "/" + digest:
            return False
        request = AWSRequest(method=method, url=self.origin + target, data=body)
        if method == "PUT":
            request.headers["Content-Length"] = str(len(body))
        auth = S3SigV4Auth(Credentials("fixture-access", "fixture-secret", "fixture-token"), "s3", "us-east-1")
        stamp = datetime.strptime(headers["x-amz-date"], "%Y%m%dT%H%M%SZ")
        with patch("botocore.auth.datetime.datetime") as clock, patch("botocore.auth.logger.debug"):
            clock.utcnow.return_value = stamp
            auth.add_auth(request)
        return (headers["host"] == self.origin.split("//")[1] and
                headers["x-amz-content-sha256"] == digest and
                headers["x-amz-security-token"] == "fixture-token" and
                headers["authorization"] == request.headers["Authorization"])

    async def serve(self, reader, writer):
        try:
            async with asyncio.timeout(5):
                method, target, _ = (await reader.readline()).decode().split()
                self.calls.append(method)
                headers = {}
                while line := (await reader.readline()).strip():
                    key, value = line.decode().split(":", 1)
                    headers[key.lower()] = value.strip()
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                if not self.valid(method, target, headers, body):
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                elif self.problem == "redirect":
                    writer.write(b"HTTP/1.1 307 Moved\r\nLocation: /retry\r\nContent-Length: 0\r\n\r\n")
                elif self.problem == "stall":
                    self.stalled.set()
                    await reader.read(1)
                    self.disconnected.set()
                elif self.problem == "disconnect":
                    return
                else:
                    if method == "PUT":
                        self.objects[target] = body
                    data = b"" if method == "PUT" else self.objects[target]
                    size = len(data)
                    if method == "GET":
                        if self.problem == "truncated":
                            data = data[:-1]
                        if self.problem == "extra":
                            size += 1
                            data += b"x"
                        if self.problem == "corrupt":
                            data = bytes(size)
                    writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n\r\n".encode() + data)
                await writer.drain()
        except ConnectionError:
            self.disconnected.set()
        finally:
            writer.close()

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
            for endpoint in ("http://10.0.0.3:8080", "http://192.168.0.10", "http://172.16.1.2/"):
                with patch.dict(os.environ, XIAOBAI_S3_ENDPOINT=endpoint), \
                        patch.object(type(self.store.client.meta), "endpoint_url", endpoint):
                    direct_storage.validate_storage(self.store)
            for endpoint in ("http://8.8.8.8", "http://169.254.169.254", "http://100.64.0.1",
                             "http://10.0.0.1:65536", "http://private.invalid", "http://10.0.0.1/extra",
                             "http://10.0.0.1/?signature=fixture-token", "http://fixture-secret@10.0.0.1"):
                with patch.dict(os.environ, XIAOBAI_S3_ENDPOINT=endpoint), \
                        patch.object(type(self.store.client.meta), "endpoint_url", endpoint), \
                        self.assertRaises(ValueError) as error:
                    direct_storage.validate_storage(self.store)
                self.assertEqual(str(error.exception), "invalid private storage configuration")
            dial.assert_not_called()
            debug.assert_not_called()
        self.assertEqual(self.calls, [])

    async def test_receipt_cap_includes_header_and_is_checked_before_io(self):
        configured = archive.value
        with patch.object(archive, "value", side_effect=lambda key: 64 if key == "MAX_UPLOAD_BYTES" else configured(key)):
            with self.assertRaises(OperationError):
                await self.save(Result("succeeded", artifact=b"x"))
            with self.assertRaises(OperationError):
                await self.restore(resumed("v1." + "f" * 64 + ".65"))
        self.assertEqual(self.calls, [])

    async def test_drift_and_invalid_binding_rejected_before_connection(self):
        for change in ({"XIAOBAI_S3_ENDPOINT": self.origin + "/other"}, {"XIAOBAI_S3_BUCKET": "other"}):
            with patch.dict(os.environ, change), self.assertRaises(OperationError):
                await self.save()
        with patch.object(self.store.client._request_signer, "_credentials", object()), self.assertRaises(OperationError):
            await self.save()
        with self.assertRaises(OperationError):
            await self.restore(resumed("v1.bad.123"))
        self.assertEqual(self.calls, [])
