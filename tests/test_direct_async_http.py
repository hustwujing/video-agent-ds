"""Native asyncio TLS loopback tests. No external DNS, endpoints or credentials."""

import asyncio
from contextlib import suppress
from pathlib import Path
import ssl
import subprocess
import tempfile
from threading import BoundedSemaphore, Event
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch

from shared import direct_media_http as http
from test_direct_media_adapters import adapter


BODY = b'{"accepted":true}'
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 17\r\nRetry-After: 7\r\n\r\n" + BODY


class AsyncTLS(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1] / ".data" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        work = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=root)))
        key, cert = work / "key.pem", work / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=probe.invalid", "-addext", "subjectAltName=DNS:probe.invalid",
                        "-keyout", str(key), "-out", str(cert)], timeout=10, check=True, stderr=subprocess.PIPE)
        cls.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_tls.load_cert_chain(cert, key)
        cls.client_tls = ssl.create_default_context(cafile=str(cert))

    async def asyncSetUp(self):
        self.received = []
        self.closed = asyncio.Queue()
        self.arrivals = asyncio.Queue()
        self.gate = asyncio.Event()
        self.tasks = set()
        self.reply = OK
        self.names = []
        self.server_tls.set_servername_callback(lambda sock, name, context: self.names.append(name))
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0, ssl=self.server_tls)
        self.enterContext(patch.object(http, "_HTTPS_PORT", self.server.sockets[0].getsockname()[1]))
        self.enterContext(patch.object(http, "_TLS", self.client_tls))
        self.route = adapter("pixverse-v7").route
        self.slots = BoundedSemaphore(2)
        self.enterContext(patch.object(http, "_CONNECTIONS", self.slots))
        self.resolve = self.enterContext(patch.object(http, "_address", return_value="127.0.0.1"))

    async def asyncTearDown(self):
        self.gate.set()
        self.server.close()
        await self.server.wait_closed()
        if self.tasks:
            await asyncio.wait_for(asyncio.gather(*self.tasks), 3)
        self.assertTrue(self.slots.acquire(False))
        self.assertTrue(self.slots.acquire(False))

    async def serve(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            size = next((int(line.split(b":", 1)[1]) for line in headers.lower().splitlines()
                         if line.startswith(b"content-length:")), 0)
            data = await reader.readexactly(size)
            self.received.append((headers, data))
            self.arrivals.put_nowait(True)
            if b"/wait " in headers:
                await self.gate.wait()
            if b"/cancel " in headers:
                await reader.read(1)
                return
            if b"/slow " in headers:
                await asyncio.sleep(.2)
                writer.write(self.reply[:-1])
                await writer.drain()
                await asyncio.sleep(.2)
                writer.write(self.reply[-1:])
                await writer.drain()
            elif b"/stalled " in headers:
                writer.write(self.reply[:-1])
                await writer.drain()
                await reader.read(1)
            elif b"/trickle " in headers:
                for piece in self.reply:
                    writer.write(bytes([piece]))
                    await writer.drain()
                    await asyncio.sleep(.02)
            else:
                writer.write(self.reply)
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            self.closed.put_nowait(True)
            self.tasks.discard(task)

    def send(self, path="/generate", seconds=2):
        transport = http.HTTPS(self.route, "https://probe.invalid/v1", "fixture", monotonic() + seconds)
        return transport.send(self.route, http.Request("POST", path, b"{}"))

    async def test_concurrent_slow_connections_do_not_block_and_excess_never_connects(self):
        calls = [asyncio.create_task(self.send("/wait")) for _ in range(2)]
        for _ in calls:
            await asyncio.wait_for(self.arrivals.get(), 1)
        with self.assertRaises(OSError):
            await self.send()
        self.assertEqual(self.resolve.await_count, 2)
        self.gate.set()
        responses = await asyncio.wait_for(asyncio.gather(*calls), 1)
        self.assertEqual(responses, [http.Response(200, BODY, 7)] * 2)
        self.assertEqual(self.names, ["probe.invalid"] * 2)
        self.assertEqual([body for _, body in self.received], [b"{}"] * 2)

    async def test_cancellation_interrupts_blocked_read_and_closes_transport(self):
        task = asyncio.create_task(self.send("/cancel"))
        await asyncio.wait_for(self.arrivals.get(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.closed.get(), 1)
        self.assertEqual(len(self.received), 1)

    async def test_early_cancel_timeout_and_trickled_headers(self):
        task = asyncio.create_task(self.send())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(TimeoutError):
            await self.send(seconds=-1)
        self.resolve.assert_not_called()
        with self.assertRaises(TimeoutError):
            await self.send("/trickle", seconds=.15)
        self.assertEqual(len(self.received), 1)

    async def test_post_waits_for_headers_and_body_beyond_socket_idle_time(self):
        with patch("shared.transfers.value", return_value=.12):
            self.assertEqual((await self.send("/slow")).body, BODY)
        with self.assertRaises(TimeoutError):
            await self.send("/stalled", seconds=.2)
        self.assertEqual(len(self.received), 2)

    async def test_query_and_download_keep_socket_idle_timeout(self):
        root = "https://probe.invalid"
        with patch("shared.transfers.value", return_value=.12):
            transport = http.HTTPS(self.route, root, "fixture", monotonic() + 2)
            with self.assertRaises(TimeoutError):
                await transport.send(self.route, http.Request("GET", "/slow"))
            callback = AsyncMock()
            with self.assertRaises(TimeoutError):
                await http.download(root + "/slow", monotonic() + 2, on_headers=None, on_chunk=callback)
            callback.assert_not_awaited()
        self.assertEqual(len(self.received), 2)

    async def test_raw_header_and_chunk_extensions_are_bounded_before_normalization(self):
        padding = b" " * http._HEADER_LIMIT
        for wire in (
            b"HTTP/1.1 200 OK\r\nX:" + padding + b"x\r\nContent-Length: 0\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;" + padding + b"\r\nx\r\n0\r\n\r\n",
        ):
            self.reply = wire
            with self.assertRaisesRegex(OSError, "framing too large"):
                await self.send()

    async def test_reject_invalid_headers_partial_and_oversized_response(self):
        for wire in (
            b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nabc",
            b"HTTP/1.1 200 OK\r\nContent-Length: 1000001\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n0\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nTest: " + b"a" * 70000 + b"\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nf4241\r\n" + b"x" * 1000001 + b"\r\n0\r\n\r\n",
        ):
            self.reply = wire
            with self.assertRaises(OSError):
                await self.send()
        self.assertEqual(len(self.received), 5)

    async def test_signed_download_has_no_credentials_and_preserves_callback_failures(self):
        self.reply = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n"
        url = "https://probe.invalid/download?k=1%2F3&p=x+y"
        def headers(status, values):
            self.assertEqual(status, 200)
            self.assertIn((b"transfer-encoding", b"chunked"), values)
        callback = AsyncMock()
        await http.download(url, monotonic() + 1, on_headers=headers, on_chunk=callback)
        callback.assert_awaited_once_with(b"ok")
        self.assertNotIn(b"fixture", self.received[0][0])
        self.assertIn(b"GET /download?k=1%2F3&p=x+y HTTP/1.1", self.received[0][0])
        callback.side_effect = ValueError("blocked")
        with self.assertRaisesRegex(ValueError, "blocked"):
            await http.download(url, monotonic() + 1, on_headers=headers, on_chunk=callback)
        self.assertEqual(len(self.received), 2)

    async def test_download_interrupt_before_body_does_not_consume_or_follow(self):
        def reject(status, headers):
            raise RuntimeError("denied")

        chunk = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "denied"):
            await http.download("https://probe.invalid/file", monotonic() + 2, on_headers=reject, on_chunk=chunk)
        chunk.assert_not_awaited()
        self.assertEqual(len(self.received), 1)

    async def test_response_limit_boundaries_no_proxy_or_retry(self):
        self.reply = b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n" + b"x" * 1000000
        with patch.dict("os.environ", {"HTTPS_PROXY": "https://unreachable.invalid"}):
            self.assertEqual(len((await self.send()).body), 1000000)
        self.assertEqual(len(self.received), 1)
        self.assertIn(b"host: probe.invalid", self.received[0][0].lower())

    async def test_bad_url_and_request_rejected_before_dns(self):
        for url in ("http://probe.invalid/", "https://me@probe.invalid/", "https://probe.invalid:444/",
                    "https://probe.invalid/#fragment", "https://probe.invalid/\nHeader"):
            with self.assertRaises(OSError):
                await http.download(url, monotonic() + 1, on_headers=None, on_chunk=None)
        transport = http.HTTPS(self.route, "https://probe.invalid", "fixture", monotonic() + 1)
        with self.assertRaises(ValueError):
            await transport.send(self.route, http.Request("POST", "/generate", b"{}", "text/plain\nX: bad"))
        self.resolve.assert_not_called()

    async def test_redirect_is_returned_without_following(self):
        self.reply = b"HTTP/1.1 302 Found\r\nLocation: https://unused.invalid\r\nContent-Length: 0\r\n\r\n"
        self.assertEqual((await self.send()).status, 302)
        self.assertEqual(len(self.received), 1)


class AsyncDNS(unittest.IsolatedAsyncioTestCase):
    async def test_dns_pinned_and_mixed_private_peers_denied(self):
        valid = (2, 1, 6, "", ("1.1.1.1", 443))
        private = (2, 1, 6, "", ("10.0.0.1", 443))
        with patch("socket.getaddrinfo", return_value=[valid, private]), self.assertRaises(OSError):
            await http._address("probe.invalid", monotonic() + 1)
        with patch("socket.getaddrinfo", return_value=[valid]) as resolve, \
                patch("asyncio.open_connection", side_effect=OSError("stop")) as connect:
            with self.assertRaises(OSError):
                await http.download("https://probe.invalid/file", monotonic() + 1,
                                    on_headers=None, on_chunk=None)
            resolve.assert_called_once()
            self.assertEqual(connect.await_args.args[:2], ("1.1.1.1", 443))
            self.assertEqual(connect.await_args.kwargs["server_hostname"], "probe.invalid")

    async def test_private_gateway_is_exact_and_does_not_extend_to_downloads(self):
        addr = '10.0.0.5'
        exact = (2,1,6,'',(addr,443))
        other = (2,1,6,'',('10.0.0.6',443))
        public = (2,1,6,'',('1.1.1.1',443))
        for invalid in (None,1,'10.0.0.0/8','10.0.0.05','127.0.0.1','169.254.169.254',
                        '100.64.0.1','172.32.1.1','::1','8.8.8.8','hostname.invalid'):
            with self.assertRaises(ValueError):
                http.validate_gateway_ipv4(invalid)
        for rows in ([other],[public],[exact,other],[exact,public]):
            with patch('socket.getaddrinfo',return_value=rows), self.assertRaises(OSError):
                await http._address('probe.invalid',monotonic()+2,gateway_ipv4=addr)
        with patch('socket.getaddrinfo',return_value=[exact]), patch('asyncio.open_connection',side_effect=OSError) as connect:
            with self.assertRaises(OSError):
                await http.download('https://probe.invalid/file',monotonic()+2,on_headers=None,on_chunk=None)
            connect.assert_not_awaited()
            with self.assertRaises(OSError):
                await http._exchange('https://probe.invalid/v1/api',http.Request('POST','/api',b'{}'),
                                     {},monotonic()+2,gateway_ipv4=addr)
            connect.assert_awaited_once()
            self.assertEqual(connect.await_args.args,(addr,443))
            self.assertEqual(connect.await_args.kwargs['server_hostname'],'probe.invalid')
            self.assertTrue(connect.await_args.kwargs['ssl'].check_hostname)

    async def test_cancel_while_resolving_never_connects(self):
        entered, release = Event(), Event()

        def slow(*args, **kwargs):
            entered.set()
            release.wait(timeout=3)
            return [(2, 1, 6, "", ("1.1.1.1", 443))]

        with patch("socket.getaddrinfo", side_effect=slow), patch("asyncio.open_connection") as connect:
            try:
                task = asyncio.create_task(http.download("https://probe.invalid/", monotonic() + 2,
                                                         on_headers=None, on_chunk=None))
                async with asyncio.timeout(1):
                    while not entered.is_set():
                        await asyncio.sleep(.005)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            connect.assert_not_called()

    async def test_expired_dns_holds_only_its_slot_until_resolver_returns(self):
        release = Event()
        slots = BoundedSemaphore(1)
        with patch.object(http, "_RESOLVERS", slots), patch("socket.getaddrinfo", side_effect=lambda *a, **k: release.wait(3)):
            try:
                with self.assertRaises(TimeoutError):
                    await http._address("probe.invalid", monotonic() + .05)
                with self.assertRaisesRegex(OSError, "busy"):
                    await http._address("probe.invalid", monotonic() + 1)
            finally:
                release.set()
            for _ in range(50):
                if slots.acquire(False):
                    slots.release()
                    return
                await asyncio.sleep(.01)
            self.fail("DNS slot not returned")
