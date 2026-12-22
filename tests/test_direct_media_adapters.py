"""Local protocol doubles only. No live submission, credentials or SQL."""

import base64
from contextlib import contextmanager
from dataclasses import replace
import json
from time import monotonic
from threading import BoundedSemaphore, Event
from shared import direct_media_http
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID

from shared.direct_media import DirectMediaAdapter, MediaIntent
from shared.direct_media_http import HTTPS, Response
from shared.media_capabilities import capabilities
from shared.media_errors import Scope
from shared.media_routes import AcceptedRequest, Adapter, MediaRoute, RouteRef


PROFILES = {
    "openai-image": ("image", "openai_image", "gpt-image-2", "gpt-image-2"),
    "ark-image": ("image", "ark_image", "seedream-5.0-pro", "doubao-seedream-5-0-pro-260628"),
    "ark-video": ("video", "ark_video", "sed2", "ep-private-example"),
    "happywan": ("video", "happywan_video", "happywan", "happywan"),
    "pixverse-v7": ("video", "pixverse_video", "paiwo-v7", "v7"),
}
SCOPE = Scope("owner", "job", "item", "revision", "attempt", "request", "v1")
PROMPT = "private still life prompt"
URL = "https://output.invalid/result?signature=not-for-logs"
# Stub header only. File decoding and delivery belong to the collector.
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (1024).to_bytes(4, "big") * 2 + bytes(12)


def adapter(name):
    role, protocol, model, upstream = PROFILES[name]
    route = MediaRoute(ref=RouteRef(name, "v1"), adapter=Adapter(role, protocol, "v1"),
                       model=model, provider="provider", region="region", account_scope="account",
                       endpoint_ref="endpoint", upstream_kind="deployment" if name == "ark-video" else "model",
                       upstream_id=upstream, capability_version="v1", price_version="v1")
    return DirectMediaAdapter(route, SCOPE)


def intents(name):
    role, _, model, _ = PROFILES[name]
    for row in capabilities(role, model, route=name)["samples"]:
        yield MediaIntent(row["mode"], PROMPT, row["resolution"], row["aspect_ratio"],
                          quality=row.get("quality"), duration_sec=row.get("duration_sec"),
                          enable_audio=row.get("enable_audio"),
                          reference_png=PNG if row["reference_images"] else None)


def fake(body, status=200):
    transport = Mock()
    transport.send.return_value = Response(status, json.dumps(body).encode())
    return transport


class DirectAdapters(unittest.TestCase):
    def test_only_observed_combinations_compile(self):
        seen = 0
        for name in PROFILES:
            api = adapter(name)
            for intent in intents(name):
                seen += 1
                request = api.prepare(intent)
                self.assertNotIn(PROMPT, repr(request))
                self.assertEqual(request.method, "POST")
                if name == "openai-image" and intent.reference_png:
                    self.assertEqual(request.path, "/images/edits")
                    self.assertIn(b'name="image[]"', request.body)
                    self.assertIn(PNG, request.body)
                    self.assertIn(b'name="quality"\r\n\r\nlow', request.body)
                    continue
                body = json.loads(request.body)
                self.assertEqual(body["model"], api.route.upstream_id)
                if name == "ark-image":
                    self.assertEqual(body["response_format"], "url")
                    self.assertIs(body["watermark"], False)
                    if intent.reference_png:
                        self.assertEqual(body["image"], "data:image/png;base64," + base64.b64encode(PNG).decode())
                elif name == "openai-image":
                    self.assertEqual((body["quality"], body["n"], body["size"]), ("low", 1, intent.resolution))
                elif name == "happywan":
                    self.assertEqual(body["parameters"], dict(reference_task_type="auto", resolution="480P",
                        ratio="16:9", duration=2, audio=False, output_format="mp4", watermark=False))
                elif name == "ark-video":
                    self.assertEqual(body["content"], [dict(type="text", text=PROMPT)])
                    self.assertEqual((body["duration"], body["generate_audio"]), (4, False))
                else:
                    self.assertEqual((body["duration"], body["quality"], body["generate_audio_switch"]), (3, "480p", False))
        self.assertEqual(seen, 11)

    def test_never_drop_unverified_fields_or_references(self):
        transport = Mock()
        for name in PROFILES:
            api = adapter(name)
            intent = next(intents(name))
            for fields in (dict(resolution="auto"), dict(prompt=" "), dict(prompt="\udfff"), dict(enable_audio=0),
                           dict(duration_sec=True), dict(quality="high"), dict(reference_png=PNG),
                           dict(mode="edit_image"), dict(reference_png=b"bad", mode="edit_image")):
                with self.subTest(name=name, fields=fields), self.assertRaises(ValueError):
                    api.submit(replace(intent, **fields), transport)
        transport.send.assert_not_called()

    def test_sync_success_requires_one_verified_result(self):
        gpt = dict(data=[dict(b64_json=base64.b64encode(PNG).decode())], quality="low",
                   output_format="png", size="1024x1024", usage=dict(total_tokens=35))
        ark = dict(data=[dict(url=URL, size="2048x2048", output_format="jpeg")])
        for name, body, expected in (("openai-image", gpt, PNG), ("ark-image", ark, URL)):
            api = adapter(name)
            intent = next(intents(name))
            self.assertEqual(api.submit(intent, fake(body)).artifact, expected)
            for altered in (dict(data=[]), dict(data=body["data"] * 2), dict(error={}), dict(model="other")):
                self.assertEqual(api.submit(intent, fake(body | altered)).state, "unknown")
            with self.assertRaises(ValueError):
                api.query(AcceptedRequest(api.route, SCOPE.request, "task"), Mock(), prompt=PROMPT)
        result = adapter("openai-image").submit(next(intents("openai-image")), fake(gpt | dict(data=[dict(b64_json="!")])))
        self.assertEqual((result.state, result.incident.failure().side_effect_state), ("completed", "completed"))
        self.assertIsNone(result.artifact)

    def test_async_submission_and_original_poll(self):
        for name, receipt, pending, success, path in (
            ("ark-video", dict(id="123"), dict(id="123", status="running"),
             dict(id="123", status="succeeded", content=dict(video_url=URL)), "/contents/generations/tasks/123"),
            ("happywan", dict(output=dict(task_id="123", task_status="PENDING")),
             dict(output=dict(task_id="123", task_status="RUNNING")),
             dict(output=dict(task_id="123", task_status="SUCCEEDED", video_url=URL)), "/tasks/123"),
            ("pixverse-v7", dict(ErrCode=0, Resp=dict(video_id=123, credits=24)),
             dict(ErrCode=0, Resp=dict(id=123, status=5)),
             dict(ErrCode=0, Resp=dict(id=123, status=1, url=URL, credits=24)), "/video/result/123"),
        ):
            api = adapter(name)
            result = api.submit(next(intents(name)), fake(receipt))
            self.assertEqual(result.state, "accepted")
            self.assertEqual(result.accepted.provider_task_id, "123")
            for reply, expected in ((pending, "pending"), (success, "succeeded")):
                transport = fake(reply)
                polled = api.query(result.accepted, transport, prompt=PROMPT)
                self.assertEqual(polled.state, expected)
                self.assertEqual(polled.accepted, result.accepted)
                request = transport.send.call_args.args[1]
                self.assertEqual((request.method, request.path, request.body), ("GET", path, None))
                if expected == "succeeded":
                    self.assertEqual(polled.artifact, URL)
                    self.assertNotIn(URL, repr(polled))

    def test_ambiguous_submit_never_repeats_or_claims_rejection(self):
        api = adapter("ark-video")
        intent = next(intents("ark-video"))
        for response in (TimeoutError(), Response(200, b'{'), Response(200, b'{"id":"a","id":"b"}'),
                         Response(200, b'{"id":"a","task_id":"b"}'), Response(302, b'{}'),
                         Response(500, b'{"id":"candidate"}'), Response(200, b'x' * 1_000_001)):
            transport = Mock()
            transport.send.side_effect = [response]
            result = api.submit(intent, transport)
            transport.send.assert_called_once()
            self.assertEqual(result.state, "unknown")
            self.assertFalse(result.incident.failure().retryable)
            self.assertIsNone(result.accepted)
            if type(response) is Response and response.status == 500:
                self.assertEqual(result.candidate_task_id, "candidate")

    def test_original_route_request_and_receipt_identity_are_required(self):
        api = adapter("pixverse-v7")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        transport = Mock()
        for changed in (replace(original, request_id="different"), replace(original, provider_task_id="not-number"),
                        replace(original, route=replace(api.route, account_scope="other"))):
            with self.assertRaises(ValueError):
                api.query(changed, transport, prompt=PROMPT)
        transport.send.assert_not_called()
        for changes in (dict(id=124), dict(model="other"), dict(video_id=124), dict(status=True), dict(status=0), dict(status=99)):
            result = api.query(original, fake(dict(ErrCode=0, Resp=dict(id=123, status=1, url=URL) | changes)),
                               prompt=PROMPT)
            self.assertEqual((result.state, result.accepted, result.artifact), ("pending", original, None))
            self.assertEqual(result.incident.failure().side_effect_state, "accepted")
        wrong_key = fake(dict(ErrCode=0, Resp=dict(video_id=123, status=1, url=URL)))
        self.assertEqual(api.query(original, wrong_key, prompt=PROMPT).state, "pending")
        result = api.query(original, fake(dict(ErrCode=0, Resp=dict(id=123, status=1, url="file:///private"))),
                           prompt=PROMPT)
        self.assertEqual((result.state, result.artifact), ("completed", None))

    def test_nested_failure_keeps_cause_and_acceptance(self):
        api = adapter("happywan")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        body = dict(output=dict(task_id="123", task_status="FAILED", code="InvalidParameter",
                                message=f"invalid duration {PROMPT} {URL}"))
        result = api.query(original, fake(body), prompt=PROMPT)
        self.assertEqual((result.state, result.incident.failure().side_effect_state), ("failed", "accepted"))
        self.assertEqual(result.incident.causes[0].code, "InvalidParameter")
        self.assertNotIn("InvalidParameter", str(result.incident.public()))
        for private in (PROMPT, URL):
            self.assertNotIn(private, str(result.incident.private_record()))
        for changes in (dict(code="conflict"), dict(model="unrelated")):
            result = api.query(original, fake(body | changes), prompt=PROMPT)
            self.assertEqual(result.state, "pending")
            self.assertFalse(result.incident.failure().retryable)

    def test_confirmed_rejections_are_protocol_specific(self):
        for name, status, code in (("ark-video", 400, "InvalidParameter"), ("ark-image", 400, "InvalidParameter"),
                                   ("openai-image", 400, "invalid_value"), ("openai-image", 429, "RateLimitReached")):
            api = adapter(name)
            transport = fake(dict(error=dict(code=code)), status)
            result = api.submit(next(intents(name)), transport)
            self.assertEqual(result.state, "rejected")
            self.assertEqual(result.incident.failure().side_effect_state, "none")
            self.assertEqual(result.incident.causes[0].code, code)
            ambiguous = fake(dict(error=dict(code=code), id="unresolved"), status)
            self.assertEqual(api.submit(next(intents(name)), ambiguous).state, "unknown")

    def test_dns_stall_holds_only_its_slot_and_never_sends(self):
        resume = Event()
        slots = BoundedSemaphore(1)
        with patch.object(direct_media_http, "_RESOLVERS", slots), \
                patch("socket.getaddrinfo", side_effect=lambda *_a, **_k: resume.wait(3)), \
                patch("http.client.HTTPSConnection") as connection:
            try:
                with self.assertRaises(TimeoutError):
                    with direct_media_http.connection("https://proxy.invalid/v1", monotonic() + 0.05):
                        self.fail("must not connect")
                with self.assertRaisesRegex(OSError, "busy"):
                    direct_media_http._address("proxy.invalid", monotonic() + 1)
                connection.assert_not_called()
            finally:
                resume.set()
            self.assertTrue(slots.acquire(timeout=1))
            slots.release()

    def test_dns_pinned_and_private_peers_denied(self):
        valid = (2, 1, 6, "", ("1.1.1.1", 443))
        private = (2, 1, 6, "", ("10.0.0.1", 443))
        with patch("socket.getaddrinfo", return_value=[valid, private]), self.assertRaises(OSError):
            direct_media_http._address("proxy.invalid", monotonic() + 2)
        with patch("socket.getaddrinfo", return_value=[valid]) as resolve, patch("socket.create_connection") as connect:
            with direct_media_http.connection("https://proxy.invalid/v1", monotonic() + 2) as (client, path):
                self.assertEqual((client.host, path), ("proxy.invalid", "/v1"))
                client._create_connection(None, 1, None)
                self.assertEqual(connect.call_args.args[0], ("1.1.1.1", 443))
                resolve.assert_called_once()

    def test_https_is_single_hop_and_credentials_are_route_bound(self):
        client = MagicMock()
        reply = client.getresponse.return_value.__enter__.return_value
        reply.status = 302
        reply.length = 2
        reply.read.return_value = b'{}'
        reply.getheader.return_value = None

        @contextmanager
        def local(url, deadline):
            yield client, url

        for name in PROFILES:
            client.reset_mock()
            api = adapter(name)
            transport = HTTPS(api.route, "https://proxy.invalid/v1", "test-only", monotonic() + 5)
            self.assertNotIn("test-only", repr(transport))
            with patch("shared.direct_media_http.connection", local):
                result = api.submit(next(intents(name)), transport)
            self.assertEqual(result.state, "unknown")
            client.request.assert_called_once()
            headers = client.request.call_args.kwargs["headers"]
            self.assertEqual("X-DashScope-Async" in headers, name == "happywan")
            self.assertEqual("Ai-trace-id" in headers, name == "pixverse-v7")
            self.assertNotIn("X-Client-Request-Id", headers)
            self.assertNotIn("X-DashScope-Custom-Data", headers)
            if name == "pixverse-v7":
                self.assertEqual(UUID(headers["Ai-trace-id"]).version, 4)
            self.assertEqual("Authorization" in headers, name != "pixverse-v7")
            with self.assertRaises(ValueError):
                api.submit(next(intents(name)), replace(transport, route=replace(api.route, region="other")))

    def test_submission_trace_requires_canonical_uuid4(self):
        api = adapter("pixverse-v7")
        trace = "702e0384-6281-4b90-8a30-9b9dfd631416"
        with patch("shared.direct_media_http.connection") as connect:
            for invalid in (True, 42, "", trace.upper(), trace.replace("-", ""), "{" + trace + "}",
                            trace.replace("-4b90", "-5b90"), trace.replace("-8a30", "-ca30"),
                            trace + "\r\nX-Other: invalid", trace + "\n"):
                with self.assertRaises(ValueError):
                    HTTPS(api.route, "https://proxy.invalid/v1", "test-only", monotonic() + 5,
                          submission_trace=invalid)
            connect.assert_not_called()

    def test_trace_is_protocol_specific_and_cannot_establish_acceptance(self):
        headers_by_route = {"openai-image": "X-Client-Request-Id", "happywan": "X-DashScope-Custom-Data",
                            "pixverse-v7": "Ai-trace-id"}
        trace = "702e0384-6281-4b90-8a30-9b9dfd631416"
        for name in PROFILES:
            api = adapter(name)
            transport = HTTPS(api.route, "https://proxy.invalid/v1", "test-only", monotonic() + 5,
                              submission_trace=trace)
            self.assertNotIn(trace, repr(transport))
            with patch("shared.direct_media_http.connection") as connect:
                client = MagicMock()
                connect.return_value.__enter__.return_value = client, "/original"
                reply = client.getresponse.return_value.__enter__.return_value
                reply.status, reply.length = 200, 2
                reply.read.return_value = b"{}"
                reply.getheader.return_value = None
                result = api.submit(next(intents(name)), transport)
                self.assertEqual((result.state, result.accepted), ("unknown", None))
                client.request.assert_called_once()
                headers = client.request.call_args.kwargs["headers"]
                self.assertEqual({k: headers[k] for k in headers_by_route.values() if k in headers},
                                 {headers_by_route[name]: trace} if name in headers_by_route else {})
                self.assertNotIn("Idempotency-Key", headers)
                self.assertNotIn(trace.encode(), client.request.call_args.kwargs["body"])
                if api.route.adapter.role == "image":
                    continue
                original = AcceptedRequest(api.route, SCOPE.request, "123")
                seen = {trace}
                for _ in range(2):
                    api.query(original, transport, prompt=PROMPT)
                    headers = client.request.call_args.kwargs["headers"]
                    self.assertNotIn("X-DashScope-Custom-Data", headers)
                    self.assertNotIn("X-Client-Request-Id", headers)
                    if name == "pixverse-v7":
                        fresh = headers["Ai-trace-id"]
                        self.assertEqual(UUID(fresh).version, 4)
                        self.assertNotIn(fresh, seen)
                        seen.add(fresh)
                    else:
                        self.assertNotIn("Ai-trace-id", headers)

    def test_retired_or_cross_model_receipts_cannot_rebind(self):
        api = adapter("ark-video")
        with self.assertRaises(ValueError):
            replace(api, route=replace(api.route, upstream_id="doubao-seedance-2-0-260128"))
        with self.assertRaises(ValueError):
            replace(api, route=replace(api.route, model="happywan"))
        with self.assertRaises(ValueError):
            replace(api, scope=replace(SCOPE, route_version="v2"))
        original = AcceptedRequest(api.route, SCOPE.request, "original")
        receipt = dict(id="original", model="doubao-seedance-2-0-260128", status="succeeded",
                       content=dict(video_url=URL))
        for change, expected in (
            (dict(model="other"), "pending"), (dict(generate_audio=True), "completed"),
            (dict(task_id="someone-else", error=dict(message="other owner data")), "pending"),
            (dict(status="failed"), "pending"), (dict(duration=True), "completed"),
        ):
            result = api.query(original, fake(receipt | change), prompt=PROMPT)
            self.assertEqual((result.state, result.artifact), (expected, None))
            self.assertNotIn("other owner data", str(result.incident.private_record()))
        cancelled = api.query(original, fake(dict(id="original", status="cancelled")), prompt=PROMPT)
        self.assertEqual(cancelled.state, "cancelled")
        self.assertEqual(cancelled.incident.failure().side_effect_state, "accepted")

    def test_timeout_after_acceptance_is_not_execution_failure(self):
        api = adapter("happywan")
        original = AcceptedRequest(api.route, SCOPE.request, "task")
        transport = Mock()
        transport.send.side_effect = TimeoutError()
        result = api.query(original, transport, prompt=PROMPT)
        self.assertEqual((result.state, result.issue, result.accepted), ("pending", "timeout", original))
        self.assertEqual(result.incident.failure().side_effect_state, "accepted")
        transport.send.assert_called_once()
