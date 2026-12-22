"""Local protocol doubles only. No live submission, credentials or SQL."""

import asyncio
import base64
from dataclasses import replace
import json
import hashlib
from time import monotonic
from threading import Event, get_ident
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from shared import direct_media
from shared.direct_media import DirectMediaAdapter, MediaIntent
from shared.direct_media_http import HTTPS, Response
from shared.media_capabilities import capabilities
from shared.media_errors import Scope
from shared.media_routes import AcceptedRequest, Adapter, CANDIDATE_POLICIES, MediaRoute, RouteRef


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
                       upstream_id=upstream, capability_version="v1", price_version="v1",
                       reconciliation=CANDIDATE_POLICIES[name])
    return DirectMediaAdapter(route, SCOPE)


def intents(name):
    role, _, model, _ = PROFILES[name]
    for row in capabilities(role, model, route=name)["samples"]:
        if row['mode'] in ('image_to_video', 'reference_to_video', 'design_to_video', 'continuation_to_video',
                           'dual_reference_to_video', 'batch_edit_image', 'template_to_video'):
            continue  # Reference inputs require real bytes. See the inline, tail, dual and chain tests.
        yield MediaIntent(row["mode"], PROMPT, row["resolution"], row["aspect_ratio"],
                          quality=row.get("quality"), duration_sec=row.get("duration_sec"),
                          enable_audio=row.get("enable_audio"),
                          reference_png=PNG if row["reference_images"] else None)


def fake(body, status=200):
    transport = Mock(send=AsyncMock())
    transport.send.return_value = Response(status, json.dumps(body).encode())
    return transport


class DirectAdapters(unittest.IsolatedAsyncioTestCase):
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
                        ratio="16:9", duration=intent.duration_sec, audio=intent.enable_audio, output_format="mp4", watermark=False))
                elif name == "ark-video":
                    self.assertEqual(body["content"], [dict(type="text", text=PROMPT)])
                    self.assertEqual((body["duration"], body["generate_audio"]), (intent.duration_sec, intent.enable_audio))
                else:
                    self.assertEqual((body["duration"], body["quality"], body["generate_audio_switch"]), (3, "480p", False))
        self.assertEqual(seen, 16)

    async def test_never_drop_unverified_fields_or_references(self):
        transport = Mock(send=AsyncMock())
        for name in PROFILES:
            api = adapter(name)
            intent = next(intents(name))
            for fields in (dict(resolution="auto"), dict(prompt=" "), dict(prompt="\udfff"), dict(enable_audio=0),
                           dict(duration_sec=True), dict(quality="high"), dict(reference_png=PNG),
                           dict(mode="edit_image"), dict(reference_png=b"bad", mode="edit_image")):
                with self.subTest(name=name, fields=fields), self.assertRaises(ValueError):
                    await api.submit(replace(intent, **fields), transport)
        transport.send.assert_not_called()

    async def test_execution_mode_and_query_capability_are_enforced_before_io(self):
        for name in PROFILES:
            api = adapter(name)
            policy = api.route.reconciliation
            wrong = replace(policy, execution_mode="sync" if policy.execution_mode == "async" else "async")
            with self.assertRaises(ValueError):
                replace(api, route=replace(api.route, reconciliation=wrong))
            if policy.execution_mode == "async":
                disabled = replace(policy, supports_task_query=False)
                disabled_api = replace(api, route=replace(api.route, reconciliation=disabled))
                original = AcceptedRequest(disabled_api.route, SCOPE.request, "123")
                transport = fake({})
                with self.assertRaises(ValueError):
                    await disabled_api.query(original, transport, prompt=PROMPT)
                transport.send.assert_not_called()

    async def test_synchronous_transport_is_never_invoked(self):
        api = adapter("ark-video")
        transport = Mock()
        with self.assertRaises(TypeError):
            await api.submit(next(intents("ark-video")), transport)
        with self.assertRaises(TypeError):
            await api.query(AcceptedRequest(api.route, SCOPE.request, "123"), transport, prompt=PROMPT)
        transport.send.assert_not_called()

    async def test_cancellation_interrupts_pending_exchange_without_repeating(self):
        api = adapter("ark-video")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        for submit in (True, False):
            started, closed = asyncio.Event(), asyncio.Event()

            async def send(route, request):
                self.assertEqual(request.method, "POST" if submit else "GET")
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()

            transport = Mock(send=AsyncMock(side_effect=send))
            action = (api.submit(next(intents("ark-video")), transport) if submit
                      else api.query(original, transport, prompt=PROMPT))
            job = asyncio.create_task(action)
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                # The blocked exchange must leave other work runnable.
                result = await asyncio.wait_for(api.query(original, fake(dict(id="123", status="running")),
                                                          prompt=PROMPT), timeout=2)
                self.assertEqual(result.state, "pending")
            finally:
                job.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await job
            self.assertTrue(closed.is_set())
            transport.send.assert_awaited_once()

    async def test_cancel_while_preparing_reference_cannot_start_network(self):
        api = adapter("openai-image")
        intent = next(i for i in intents("openai-image") if i.reference_png)
        transport = fake({})
        loop = asyncio.get_running_loop()
        started, release, finished = asyncio.Event(), Event(), Event()
        multipart = direct_media._multipart

        def prepare(*args):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=3):
                raise TimeoutError()
            request = multipart(*args)
            finished.set()
            return request

        with patch.object(direct_media, "_multipart", prepare):
            job = asyncio.create_task(api.submit(intent, transport))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
            finally:
                job.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await job
        self.assertTrue(finished.is_set())
        transport.send.assert_not_called()

    async def test_image_encoding_and_receipt_decoding_are_off_loop(self):
        api = adapter("openai-image")
        intent = next(i for i in intents("openai-image") if i.reference_png)
        large = PNG + bytes(1_000_000)
        encoded = base64.b64encode(large).decode()
        transport = fake(dict(data=[dict(b64_json=encoded)], quality="low", output_format="png",
                              size=intent.resolution))
        loop_thread = get_ident()
        threads = {}

        def watch(name, fn):
            def record(*args, **kwargs):
                threads[name] = get_ident()
                return fn(*args, **kwargs)
            return record

        with patch.object(direct_media, "_multipart", watch("prepare", direct_media._multipart)), \
                patch.object(direct_media, "_parse", watch("json", direct_media._parse)), \
                patch.object(base64, "b64decode", watch("decode", base64.b64decode)):
            result = await api.submit(replace(intent, reference_png=large), transport)
        self.assertEqual(result.artifact, large)
        self.assertEqual(set(threads), {"prepare", "json", "decode"})
        self.assertNotIn(loop_thread, threads.values())
        transport.send.assert_awaited_once()

    async def test_gpt_model_echo_is_exact_and_scoped_to_one_route(self):
        body = dict(data=[dict(b64_json=base64.b64encode(PNG).decode())],
                    size="1024x1024", quality="low", output_format="png")
        snapshot = "gpt-image-2-2026-04-21"
        for name, echo, allowed in (
            ("openai-image", "gpt-image-2", True), ("openai-image", snapshot, True),
            ("openai-image", snapshot + "-other", False), ("openai-image", "gpt-image-2-2026-04-22", False),
            ("openai-image", None, False), ("openai-image", [snapshot], False),
            ("ark-image", snapshot, False),
        ):
            with self.subTest(name=name, echo=echo):
                result = await adapter(name).submit(next(intents(name)), fake(body | dict(model=echo)))
                if allowed:
                    self.assertEqual((result.state, result.artifact), ("succeeded", PNG))
                else:
                    self.assertEqual((result.state, result.issue, result.artifact), ("unknown", "model_mismatch", None))

    async def test_sync_success_requires_one_verified_result(self):
        gpt = dict(data=[dict(b64_json=base64.b64encode(PNG).decode())], quality="low",
                   output_format="png", size="1024x1024", usage=dict(total_tokens=35,
                       output_tokens_details=dict(reasoning_tokens=0, image_tokens=23)))
        ark = dict(data=[dict(url=URL, size="2048x2048", output_format="jpeg")])
        for name, body, expected in (("openai-image", gpt, PNG), ("ark-image", ark, URL)):
            api = adapter(name)
            intent = next(intents(name))
            self.assertEqual((await api.submit(intent, fake(body))).artifact, expected)
            for altered in (dict(data=[]), dict(data=body["data"] * 2), dict(error={}), dict(model="other")):
                self.assertEqual((await api.submit(intent, fake(body | altered))).state, "unknown")
            with self.assertRaises(ValueError):
                await api.query(AcceptedRequest(api.route, SCOPE.request, "task"), Mock(), prompt=PROMPT)
        invalid = fake(gpt | dict(data=[dict(b64_json="!")]))
        result = await adapter("openai-image").submit(next(intents("openai-image")), invalid)
        self.assertEqual((result.state, result.incident.failure().side_effect_state), ("completed", "completed"))
        self.assertIsNone(result.artifact)
        self.assertEqual(dict(result.reported), {"usage.total_tokens": 35})

    async def test_usage_paths_are_specific_to_each_protocol(self):
        from shared.direct_media import _REPORT_PATHS, _reported
        self.assertEqual(set(_REPORT_PATHS), set(PROFILES))
        self.assertTrue(all(0 < len(paths) <= 64 for paths in _REPORT_PATHS.values()))
        body = dict(usage=dict(prompt_tokens=0, prompt_tokens_details=dict(image_tokens=72),
                               input_tokens=4, output_video_duration=2, tool_usage=dict(web_search=1)),
                    Resp=dict(credits=24), duration=4)
        expected = {
            "ark-image": {"usage.prompt_tokens": 0, "usage.prompt_tokens_details.image_tokens": 72},
            "openai-image": {"usage.input_tokens": 4},
            "ark-video": {"usage.tool_usage.web_search": 1, "duration": 4},
            "happywan": {"usage.output_video_duration": 2},
            "pixverse-v7": {"Resp.credits": 24},
        }
        for route, fields in expected.items():
            with self.subTest(route=route):
                self.assertEqual(dict(_reported(adapter(route).route, body)), fields)
        original = adapter("ark-video").route
        for other in (adapter("happywan").route.adapter, replace(original.adapter, version="v2")):
            self.assertFalse(direct_media.safe_report_field(replace(original, adapter=other), "usage.total_tokens", 1))
        for name in ("ark-image", "openai-image"):
            self.assertEqual(_reported(adapter(name).route, {"usage.prompt_tokens": 7}), ())

    async def test_ai_tool_usage_precedence_and_missing_fields(self):
        ark = adapter("ark-image")
        row = dict(url=URL, size="2048x2048", output_format="jpeg")
        for raw, expected, reported in (
            (dict(completion_tokens=0, output_tokens=8), {"completion_tokens": 0}, {"usage.completion_tokens": 0}),
            (dict(output_tokens=8), {"completion_tokens": 8}, {"usage.output_tokens": 8}),
            (dict(input_images=2, generated_images=1), {}, {}),
        ):
            response = await ark.submit(next(intents("ark-image")), fake(dict(data=[row], usage=raw)))
            self.assertEqual(response.state, "succeeded")
            self.assertEqual(dict(response.usage), expected)
            self.assertEqual(dict(response.reported), reported)
        api = adapter("ark-video")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        result = await api.query(original, fake(dict(id="123", status="succeeded", output=dict(duration=4),
                                 duration=4, content=dict(video_url=URL))), prompt=PROMPT)
        self.assertEqual(dict(result.reported), {"output.duration": 4})
        self.assertEqual(dict(result.usage), {"duration": 4})

    async def test_original_duration_and_submission_evidence(self):
        api = adapter('ark-video')
        intent = MediaIntent('text_to_video', PROMPT, '480p', '16:9', duration_sec=8, enable_audio=False)
        exchange = fake(dict(id='123'))
        accepted = await api.submit(intent, exchange)
        wire = api.prepare(intent).body
        self.assertEqual((accepted.state, accepted.body_sha256, accepted.body_bytes),
                         ('accepted', hashlib.sha256(wire).hexdigest(), len(wire)))
        exchange.send.assert_awaited_once()
        for duration in (True, 0, -1, 46, '8'):
            with self.assertRaises(ValueError):
                await api.query(accepted.accepted, exchange, prompt=PROMPT, duration_sec=duration)
        exchange.send.assert_awaited_once()
        for seconds in (8, 4, 8.0, '8'):
            response = fake(dict(id='123', duration=seconds, status='succeeded', content=dict(video_url=URL)))
            result = await api.query(accepted.accepted, response, prompt=PROMPT, duration_sec=8)
            self.assertIsNone(result.body_sha256)
            if type(seconds) is int and seconds == 8:
                self.assertEqual(result.artifact, URL)
            else:
                self.assertEqual(result.issue, 'video_spec_mismatch')
                self.assertIsNone(result.artifact)

    def test_price_and_currency_guesses_are_not_usage(self):
        fields = dict(price=1, unit_price=1, total_price=1, cost=1, total_cost=1, amount=1,
                      fee=1, currency="CNY", unit="USD", price_unit="CNY", cost_unit="CNY")
        for name in PROFILES:
            body = dict(fields, usage=fields, output=fields, Resp=fields, credits=123)
            self.assertEqual(direct_media._reported(adapter(name).route, body), (), name)

    async def test_exact_provider_fields_require_a_consistent_receipt(self):
        api = adapter("ark-video")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        transport = fake({})
        transport.send.return_value = Response(200, (
            b'{"id":"123","status":"succeeded","duration":4,"content":{"video_url":"https://output.invalid/v"},'
            b'"usage":{"total_tokens":40594,"completion_tokens":40594,"cost":0.000123456789123400,'
            b'"currency":"USD","unit_price":"1.200","amount":0,"fee":true,"price":-5,'
            b'"unit":"private still life prompt","private":12},"usage.cost":123,"cost":"https://unsafe.invalid"}'))
        result = await api.query(original, transport, prompt=PROMPT)
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(dict(result.reported), {
            "duration": 4, "usage.total_tokens": 40594, "usage.completion_tokens": 40594})
        self.assertEqual(dict(result.usage), {"duration": 4, "total_tokens": 40594, "completion_tokens": 40594})
        for changes in (dict(id="different"), dict(model="other"), dict(status="unknown"),
                        dict(status="running", error=dict(code="bad"))):
            body = dict(id="123", status="running", price="0.1", usage=dict(total_tokens=12))
            result = await api.query(original, fake(body | changes), prompt=PROMPT)
            self.assertTrue(result.issue)
            self.assertFalse(result.reported)
        for bad in (True, -1, 2**63, ["USD"], dict(secret="unused"), "1" * 200, "NaN", "1e999", URL):
            result = await api.query(original, fake(dict(id="123", status="running", cost=bad)), prompt=PROMPT)
            self.assertEqual((result.state, result.reported), ("pending", ()))

    async def test_video_usage_only_from_successful_query(self):
        api = adapter("pixverse-v7")
        reply = await api.submit(next(intents("pixverse-v7")), fake(dict(ErrCode=0, Resp=dict(video_id=123, credits=24))))
        self.assertIsNone(reply.report_source)
        self.assertFalse(reply.reported)
        for status, state in ((5, "pending"), (1, "succeeded"), (7, "failed")):
            row = dict(id=123, status=status, credits=24)
            if status == 1:
                row["url"] = URL
            result = await api.query(reply.accepted, fake(dict(ErrCode=0, Resp=row)), prompt=PROMPT)
            self.assertEqual(result.state, state)
            self.assertEqual(result.report_source, "query" if status == 1 else None)
            self.assertEqual(dict(result.reported), {"Resp.credits": 24} if status == 1 else {})
        wan = adapter("happywan")
        usage = dict(duration=4, input_video_duration=2, output_video_duration=2, video_count=1, SR=480, fps=24)
        result = await wan.query(AcceptedRequest(wan.route, SCOPE.request, "123"), fake(dict(
            output=dict(task_id="123", task_status="SUCCEEDED", video_url=URL), usage=usage)), prompt=PROMPT)
        self.assertEqual(dict(result.reported), {"usage.output_video_duration": 2})

    async def test_async_submission_and_original_poll(self):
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
            result = await api.submit(next(intents(name)), fake(receipt))
            self.assertEqual(result.state, "accepted")
            self.assertEqual(result.accepted.provider_task_id, "123")
            for reply, expected in ((pending, "pending"), (success, "succeeded")):
                transport = fake(reply)
                polled = await api.query(result.accepted, transport, prompt=PROMPT)
                self.assertEqual(polled.state, expected)
                self.assertEqual(polled.accepted, result.accepted)
                request = transport.send.await_args.args[1]
                self.assertEqual((request.method, request.path, request.body), ("GET", path, None))
                if expected == "succeeded":
                    self.assertEqual(polled.artifact, URL)
                    self.assertNotIn(URL, repr(polled))

    async def test_ambiguous_submit_never_repeats_or_claims_rejection(self):
        api = adapter("ark-video")
        intent = next(intents("ark-video"))
        for response in (TimeoutError(), Response(200, b'{'), Response(200, b'{"id":"a","id":"b"}'),
                         Response(200, b'{"id":"a","task_id":"b"}'), Response(302, b'{}'),
                         Response(500, b'{"id":"candidate"}'), Response(200, b'x' * 1_000_001)):
            transport = Mock(send=AsyncMock())
            transport.send.side_effect = [response]
            result = await api.submit(intent, transport)
            transport.send.assert_awaited_once()
            self.assertEqual(result.state, "unknown")
            self.assertFalse(result.incident.failure().retryable)
            self.assertIsNone(result.accepted)
            if type(response) is Response and response.status == 500:
                self.assertEqual(result.candidate_task_id, "candidate")

    async def test_original_route_request_and_receipt_identity_are_required(self):
        api = adapter("pixverse-v7")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        transport = Mock(send=AsyncMock())
        for changed in (replace(original, request_id="different"), replace(original, provider_task_id="not-number"),
                        replace(original, route=replace(api.route, account_scope="other"))):
            with self.assertRaises(ValueError):
                await api.query(changed, transport, prompt=PROMPT)
        transport.send.assert_not_called()
        for changes in (dict(id=124), dict(model="other"), dict(video_id=124), dict(status=True), dict(status=0), dict(status=99)):
            result = await api.query(original, fake(dict(ErrCode=0, Resp=dict(id=123, status=1, url=URL) | changes)),
                               prompt=PROMPT)
            self.assertEqual((result.state, result.accepted, result.artifact), ("pending", original, None))
            self.assertEqual(result.incident.failure().side_effect_state, "accepted")
        wrong_key = fake(dict(ErrCode=0, Resp=dict(video_id=123, status=1, url=URL)))
        self.assertEqual((await api.query(original, wrong_key, prompt=PROMPT)).state, "pending")
        result = await api.query(original, fake(dict(ErrCode=0, Resp=dict(id=123, status=1, url="file:///private"))),
                           prompt=PROMPT)
        self.assertEqual((result.state, result.artifact), ("completed", None))

    async def test_malformed_payload_position_is_private_and_never_includes_payload(self):
        api = adapter("ark-video")
        for raw, category in ((b'{"task_id":"secret" ', 'json'), (b'secret\xff', 'utf8')):
            transport = Mock(send=AsyncMock(return_value=Response(200, raw)))
            with patch.object(direct_media, 'report') as report:
                result = await api.submit(next(intents("ark-video")), transport)
            self.assertEqual((result.state, result.issue), ('unknown', 'invalid_response_body'))
            info = report.call_args.kwargs
            self.assertEqual((info['parser'], info['reference']), (category, result.incident.reference))
            self.assertNotIn('secret', str(info))
            self.assertEqual(info['received_bytes'], len(raw))
            if category == 'utf8':
                self.assertEqual(info['utf8_offset'], 6)
            else:
                self.assertEqual(info['exception_chain'][0]['json_pos'], len(raw))

    async def test_nested_task_identity_never_changes_owner_or_attaches_foreign_diagnostics(self):
        for name, body, task_id in [
            ("ark-video", dict(id="123", status="failed"), "123"),
            ("happywan", dict(output=dict(task_id="123", task_status="FAILED")), "123"),
            ("pixverse-v7", dict(ErrCode=0, Resp=dict(id=123, status=7)), "123"),
        ]:
            api = adapter(name)
            original = AcceptedRequest(api.route, SCOPE.request, task_id)
            for extra in (dict(data=dict(task_id="456")), dict(task=dict(id="456")),
                          dict(error=dict(message="foreign note", data=[dict(video_id=456)]))):
                result = await api.query(original, fake(body | extra), prompt=PROMPT)
                self.assertEqual((result.state, result.issue, result.accepted), ("pending", "conflicting_identity", original))
                self.assertEqual(result.incident.causes, ())
                self.assertIsNone(result.artifact)
        api = adapter("ark-video")
        bad = dict(id="123", error=dict(data=dict(task_id="456"), message="foreign note"))
        result = await api.submit(next(intents("ark-video")), fake(bad))
        self.assertEqual((result.state, result.issue, result.candidate_task_id), ("unknown", "conflicting_identity", None))
        self.assertEqual(result.incident.causes, ())

    async def test_nested_failure_keeps_cause_and_acceptance(self):
        api = adapter("happywan")
        original = AcceptedRequest(api.route, SCOPE.request, "123")
        body = dict(output=dict(task_id="123", task_status="FAILED", code="InvalidParameter",
                                message=f"invalid duration {PROMPT} {URL}"))
        result = await api.query(original, fake(body), prompt=PROMPT)
        self.assertEqual((result.state, result.incident.failure().side_effect_state), ("failed", "accepted"))
        self.assertEqual(result.incident.causes[0].code, "InvalidParameter")
        self.assertNotIn("InvalidParameter", str(result.incident.public()))
        for private in (PROMPT, URL):
            self.assertNotIn(private, str(result.incident.private_record()))
        for changes in (dict(code="conflict"), dict(model="unrelated")):
            result = await api.query(original, fake(body | changes), prompt=PROMPT)
            self.assertEqual(result.state, "pending")
            self.assertFalse(result.incident.failure().retryable)

    async def test_confirmed_rejections_are_protocol_specific(self):
        for name, status, code in (("ark-video", 400, "InvalidParameter"), ("ark-image", 400, "InvalidParameter"),
                                   ("openai-image", 400, "invalid_value"), ("openai-image", 429, "RateLimitReached")):
            api = adapter(name)
            transport = fake(dict(error=dict(code=code)), status)
            result = await api.submit(next(intents(name)), transport)
            self.assertEqual(result.state, "rejected")
            self.assertEqual(result.incident.failure().side_effect_state, "none")
            self.assertEqual(result.incident.causes[0].code, code)
            ambiguous = fake(dict(error=dict(code=code), id="unresolved"), status)
            self.assertEqual((await api.submit(next(intents(name)), ambiguous)).state, "unknown")

    async def test_https_is_single_hop_and_credentials_are_route_bound(self):
        for name in PROFILES:
            api = adapter(name)
            transport = HTTPS(api.route, "https://proxy.invalid/v1", "test-only", monotonic() + 5)
            self.assertNotIn("test-only", repr(transport))
            with patch("shared.direct_media_http._exchange", return_value=Response(302, b"{}")) as exchange:
                result = await api.submit(next(intents(name)), transport)
            self.assertEqual(result.state, "unknown")
            exchange.assert_awaited_once()
            headers = exchange.await_args.args[2]
            self.assertEqual("X-DashScope-Async" in headers, name == "happywan")
            self.assertEqual("Ai-trace-id" in headers, name == "pixverse-v7")
            self.assertNotIn("X-Client-Request-Id", headers)
            self.assertNotIn("X-DashScope-Custom-Data", headers)
            if name == "pixverse-v7":
                self.assertEqual(UUID(headers["Ai-trace-id"]).version, 4)
            self.assertEqual("Authorization" in headers, name != "pixverse-v7")
            with self.assertRaises(ValueError):
                await api.submit(next(intents(name)), replace(transport, route=replace(api.route, region="other")))

    def test_submission_trace_requires_canonical_uuid4(self):
        api = adapter("pixverse-v7")
        trace = "702e0384-6281-4b90-8a30-9b9dfd631416"
        with patch("shared.direct_media_http._exchange") as exchange:
            for invalid in (True, 42, "", trace.upper(), trace.replace("-", ""), "{" + trace + "}",
                            trace.replace("-4b90", "-5b90"), trace.replace("-8a30", "-ca30"),
                            trace + "\r\nX-Other: invalid", trace + "\n"):
                with self.assertRaises(ValueError):
                    HTTPS(api.route, "https://proxy.invalid/v1", "test-only", monotonic() + 5,
                          submission_trace=invalid)
            exchange.assert_not_called()

    async def test_trace_is_protocol_specific_and_cannot_establish_acceptance(self):
        headers_by_route = {"openai-image": "X-Client-Request-Id", "happywan": "X-DashScope-Custom-Data",
                            "pixverse-v7": "Ai-trace-id"}
        trace = "702e0384-6281-4b90-8a30-9b9dfd631416"
        for name in PROFILES:
            api = adapter(name)
            transport = HTTPS(api.route, "https://proxy.invalid/v1", "test-only", monotonic() + 5,
                              submission_trace=trace)
            self.assertNotIn(trace, repr(transport))
            with patch("shared.direct_media_http._exchange", return_value=Response(200, b"{}")) as exchange:
                result = await api.submit(next(intents(name)), transport)
                self.assertEqual((result.state, result.accepted), ("unknown", None))
                exchange.assert_awaited_once()
                headers = exchange.await_args.args[2]
                self.assertEqual({k: headers[k] for k in headers_by_route.values() if k in headers},
                                 {headers_by_route[name]: trace} if name in headers_by_route else {})
                self.assertNotIn("Idempotency-Key", headers)
                self.assertNotIn(trace.encode(), exchange.await_args.args[1].body)
                if api.route.adapter.role == "image":
                    continue
                original = AcceptedRequest(api.route, SCOPE.request, "123")
                seen = {trace}
                for _ in range(2):
                    await api.query(original, transport, prompt=PROMPT)
                    headers = exchange.await_args.args[2]
                    self.assertNotIn("X-DashScope-Custom-Data", headers)
                    self.assertNotIn("X-Client-Request-Id", headers)
                    if name == "pixverse-v7":
                        fresh = headers["Ai-trace-id"]
                        self.assertEqual(UUID(fresh).version, 4)
                        self.assertNotIn(fresh, seen)
                        seen.add(fresh)
                    else:
                        self.assertNotIn("Ai-trace-id", headers)

    async def test_retired_or_cross_model_receipts_cannot_rebind(self):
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
            result = await api.query(original, fake(receipt | change), prompt=PROMPT)
            self.assertEqual((result.state, result.artifact), (expected, None))
            self.assertNotIn("other owner data", str(result.incident.private_record()))
            self.assertEqual(result.incident.private_record()['adapter_issue'], result.issue)
            self.assertNotIn(result.issue, str(result.incident.public()))
        cancelled = await api.query(original, fake(dict(id="original", status="cancelled")), prompt=PROMPT)
        self.assertEqual(cancelled.state, "cancelled")
        self.assertEqual(cancelled.incident.failure().side_effect_state, "accepted")

    async def test_timeout_after_acceptance_is_not_execution_failure(self):
        api = adapter("happywan")
        original = AcceptedRequest(api.route, SCOPE.request, "task")
        transport = Mock(send=AsyncMock())
        transport.send.side_effect = TimeoutError()
        result = await api.query(original, transport, prompt=PROMPT)
        self.assertEqual((result.state, result.issue, result.accepted), ("pending", "timeout", original))
        self.assertEqual(result.incident.failure().side_effect_state, "accepted")
        transport.send.assert_awaited_once()
