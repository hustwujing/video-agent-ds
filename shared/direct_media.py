"""Offline-capable, single-attempt adapters for the five observed wire protocols.

The host owns authorization, admission, fencing, durable intent, receipt storage,
download and delivery. Never serialize these private request/result objects to UI.
"""

import base64
import hashlib
from dataclasses import dataclass
from http.client import HTTPException
from inspect import iscoroutinefunction
import json
import re
from time import monotonic, monotonic_ns
from typing import Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from . import direct_chain, direct_clips, direct_gesture
from .direct_local import run_local
from .direct_media_http import HTTPS, Request, Response
from .error_diagnostics import exception_details, report
from .errors import OperationError
from .media_capabilities import CANDIDATE_PROMPT_LIMIT, CANDIDATE_ROUTES
from .media_errors import MediaIncident, Scope, capture
from .media_routes import AcceptedRequest, Adapter, MediaRoute
from .media_validation import validate


class Transport(Protocol):
    async def send(self, route: MediaRoute, request: Request) -> Response: ...


@dataclass(frozen=True, slots=True, repr=False)
class MediaIntent:
    mode: str
    prompt: str
    resolution: str
    aspect_ratio: str
    quality: str | None = None
    duration_sec: int | None = None
    enable_audio: bool | None = None
    reference_png: bytes | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Result:
    """Evidence of one exchange, never permission to resubmit or settle credits."""

    state: str
    accepted: AcceptedRequest | None = None
    artifact: str | bytes | None = None
    usage: tuple[tuple[str, int], ...] = ()
    incident: MediaIncident | None = None
    issue: str | None = None
    candidate_task_id: str | None = None
    elapsed_ms: int = 0
    # Original field paths for the private SQL observation, outside artifact
    # metadata, telemetry usage counters and settlement authority.
    reported: tuple[tuple[str, int | str], ...] = ()
    report_source: str | None = None
    body_sha256: str | None = None
    body_bytes: int = 0


# An Ark private deployment is addressed by its deployment ID. Its responses
# identify the backing model separately. Neither can stand in for the other.
_BINDINGS = {
    "openai-image": (Adapter("image", "openai_image", "v1"), "gpt-image-2"),
    "ark-image": (Adapter("image", "ark_image", "v1"), "doubao-seedream-5-0-pro-260628"),
    "ark-video": (Adapter("video", "ark_video", "v1"), "doubao-seedance-2-0-260128"),
    "happywan": (Adapter("video", "happywan_video", "v1"), "happywan"),
    "pixverse-v7": (Adapter("video", "pixverse_video", "v1"), "v7"),
}
_ASYNC_PATHS = {
    "ark-video": ("/contents/generations/tasks", "/contents/generations/tasks/"),
    "happywan": ("/services/aigc/video-generation/video-synthesis", "/tasks/"),
    "pixverse-v7": ("/video/text/generate", "/video/result/"),
}
# Each v1 protocol owns its paths. Do not infer quantities from similarly named
# fields on other routes. See deploy/providers/direct-bills.md for provenance.
# ai-tool a4a004cba6, common/generation/providers. Insertion order
# expresses the primary field before its fallback for the same counter.
_REPORT_PATHS = {
    "openai-image": {
        "usage.input_tokens": "prompt_tokens",
        "usage.output_tokens": "completion_tokens",
        "usage.total_tokens": "total_tokens",
    },
    "ark-image": {
        "usage.prompt_tokens": "prompt_tokens",
        "usage.completion_tokens": "completion_tokens",
        "usage.output_tokens": "completion_tokens",
        "usage.total_tokens": "total_tokens",
        "usage.prompt_tokens_details.image_tokens": "image_tokens",
    },
    "ark-video": {
        "usage.completion_tokens": "completion_tokens",
        "usage.total_tokens": "total_tokens",
        "usage.tool_usage.web_search": "web_search",
        "output.duration": "duration",
        "duration": "duration",
    },
    "happywan": {"usage.output_video_duration": "output_video_duration"},
    "pixverse-v7": {"Resp.credits": "credits"},
}
_DECIMAL = re.compile(r"[0-9]{1,19}(?:\.[0-9]{1,18})?(?:[eE][+-]?[0-9]{1,2})?")


@dataclass(frozen=True, slots=True)
class _DecimalLiteral:
    # Keep the exact JSON decimal spelling. Never pass it through a float.
    text: str


def safe_report_field(route: MediaRoute, path, value):
    """Enforce the same allowlist on extraction, SQL writes and private reads."""
    name = route.ref.route_id
    binding = _BINDINGS.get(name)
    if (not binding or route.adapter != binding[0] or type(path) is not str
            or path not in _REPORT_PATHS[name]):
        return False
    if type(value) is int:
        return 0 <= value < 2**63
    if not path.endswith("duration"):
        return False
    return type(value) is str and bool(_DECIMAL.fullmatch(value))


def _reported(route: MediaRoute, body):
    fields = []
    seen = set()
    for path, counter in _REPORT_PATHS[route.ref.route_id].items():
        if counter in seen:
            continue
        # Walk only declared components. A dotted top-level key cannot impersonate a nested field.
        value = body
        for key in path.split("."):
            value = value.get(key) if type(value) is dict else None
        if type(value) is _DecimalLiteral:
            value = value.text
        if safe_report_field(route, path, value):
            fields.append((path, value))
            seen.add(counter)
    return tuple(sorted(fields))


def _json(path, fields):
    return Request("POST", path, json.dumps(fields, ensure_ascii=False, allow_nan=False).encode())


def _multipart(fields, png):
    boundary = uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    parts.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="image[]"; filename="reference.png"\r\n'
                  'Content-Type: image/png\r\n\r\n'.encode(), png, f'\r\n--{boundary}--\r\n'.encode()))
    return Request("POST", "/images/edits", b"".join(parts), "multipart/form-data; boundary=" + boundary)


def _image(route, intent, clips):
    if intent.mode == direct_chain.MODE:
        if (route.ref.route_id != 'ark-image' or intent.reference_png is not None
                or type(clips) is not tuple or len(clips) != 1 or type(clips[0]) is not bytes
                or not 32 < len(clips[0]) <= direct_chain.LIMIT or not direct_clips.design_jpeg(clips[0])):
            raise ValueError('同批原图必须为单张已交付的 2048×2048 JPEG')
        url = 'data:image/jpeg;base64,' + base64.b64encode(clips[0]).decode('ascii')
        return _json('/images/generations', dict(model=route.upstream_id, prompt=intent.prompt,
                     response_format='url', size=intent.resolution, image=[url], watermark=False, output_format='png'))
    gpt = route.ref.route_id == "openai-image"
    png = intent.reference_png
    if intent.mode == "edit_image":
        if direct_clips.png_size(png) != "1024x1024" or len(png) > 1_316_572:
            raise ValueError("编辑模式需要已核验的单张参考图和匹配的输出尺寸")
    elif png is not None:
        raise ValueError("文生图不接受参考素材")
    fields = dict(model=route.upstream_id, prompt=intent.prompt, size=intent.resolution)
    if gpt:
        fields.update(n=1, quality="low", output_format="png")
        if png:
            return _multipart(fields, png)
    else:
        fields.update(watermark=False, response_format="url")
        if png:
            fields["image"] = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return _json("/images/generations", fields)


def _inline(intent, clips):
    kinds = direct_clips.kinds(intent)
    if type(clips) is not tuple or len(kinds) != len(clips):
        raise ValueError("需要与报价一致的参考素材")
    if intent.mode == direct_gesture.MODE:
        direct_gesture.check_bytes(clips)
    data = {}
    for kind, blob in zip(kinds, clips, strict=True):
        direct_clips.verify_transport(intent, kind, blob)
        data['image' if kind in ('design', 'tail') else kind] = 'data:' + direct_clips.MIMES[kind] + ';base64,' + base64.b64encode(blob).decode('ascii')
    return data


def _video(route, intent, clips):
    name = route.ref.route_id
    duration = intent.duration_sec
    media = _inline(intent, clips)
    fields = dict(model=route.upstream_id)
    if name == "ark-video":
        fields.update(content=[dict(type="text", text=intent.prompt)], duration=duration,
                      ratio="16:9", resolution="480p", generate_audio=intent.enable_audio)
        if media:
            fields["watermark"] = False
        for kind, url in media.items():
            key = kind + '_url'
            role = 'first_frame' if intent.mode == 'continuation_to_video' else 'reference_' + kind
            fields['content'].append({'type': key, 'role': role, key: {'url': url}})
    elif name == "happywan":
        fields.update(input=dict(prompt=intent.prompt), parameters=dict(
            reference_task_type="auto", resolution=intent.resolution.upper(), ratio=intent.aspect_ratio, duration=duration,
            audio=intent.enable_audio, output_format="mp4", watermark=False))
        if media:
            fields['parameters']['reference_task_type'] = 'reference'
            fields['input']['media'] = [dict(type='reference_' + kind, url=url) for kind, url in media.items()]
    else:
        fields.update(prompt=intent.prompt, duration=duration, quality="480p",
                      aspect_ratio="16:9", generate_audio_switch=False)
    return _json(_ASYNC_PATHS[name][0], fields)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _parse(raw, limit):
    if type(raw) is not bytes or len(raw) > limit:
        raise ValueError("response size")
    # Bound parsing overhead even for a large base64 image response.
    if raw.count(b",") + raw.count(b"{") + raw.count(b"[") > 2048:
        raise ValueError("response structure")
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_number,
                      parse_float=_DecimalLiteral)
    if type(body) is not dict:
        raise ValueError("response type")
    return body


def _invalid_number(_):
    raise ValueError("invalid JSON number")


def _url(value):
    if (type(value) is not str or len(value) > 8192 or "\\" in value
            or not re.fullmatch(r"[!-~]+", value)):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and parsed.port in (None, 443) and not parsed.fragment and "%" not in parsed.netloc):
            return value
    except ValueError:
        pass
    return None


def _task(name, source, *, query):
    fields = ("id", "video_id") if name == "pixverse-v7" else ("id", "task_id")
    required = "video_id" if name == "pixverse-v7" else "task_id" if name == "happywan" else "id"
    if name == "pixverse-v7" and query:
        required = "id"
    if required not in source:
        return None
    values = [source[k] for k in fields if k in source]
    if not values or any(type(v) is not type(values[0]) or v != values[0] for v in values):
        return None
    value = values[0]
    if name == "pixverse-v7":
        return str(value) if type(value) is int and 0 < value < 10**20 else None
    return value if type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) else None


def _unexpected_identity(name, body):
    """Only the documented task envelope may bind an ID. Scan bounded parsed
    JSON iteratively so errors, nested tasks and arrays cannot assert another
    identity or provide diagnostic text for an unrelated owner's task.
    """
    source = {"pixverse-v7": body.get("Resp"), "happywan": body.get("output"), "ark-video": body}.get(name)
    pending = [body]
    while pending:
        node = pending.pop()
        if type(node) is list:
            pending.extend(node)
        elif type(node) is dict:
            if node is not source and any(key in node for key in ("task_id", "video_id", "id")):
                return True
            pending.extend(node.values())
    return False


def _bad_envelope(body):
    return (any(key in body for key in ("error", "Error", "code"))
            or ("ErrCode" in body and (type(body["ErrCode"]) is not int or body["ErrCode"] != 0)))


def _rejected(name, status, body):
    # Only the observed envelopes are positive evidence of refusal. A status alone is insufficient.
    error = body.get("error")
    if (type(error) is not dict or not body.keys() <= {"error", "cluster"}
            or not error.keys() <= {"code", "message", "param", "type"}):
        return False
    code = error.get("code")
    return (name == "openai-image" and (status, code) in ((400, "invalid_value"), (429, "RateLimitReached"))
            or name in ("ark-image", "ark-video") and status == 400 and code == "InvalidParameter")


@dataclass(frozen=True, slots=True, repr=False)
class DirectMediaAdapter:
    route: MediaRoute
    scope: Scope

    def __post_init__(self):
        if (type(self.route) is not MediaRoute or type(self.scope) is not Scope
                or self.scope.route_version != self.route.ref.version):
            raise ValueError("生成路线与请求版本不符")
        name = self.route.ref.route_id
        binding = _BINDINGS.get(name)
        mode = "async" if self.route.adapter.role == "video" else "sync"
        if (not binding or self.route.adapter != binding[0]
                or self.route.reconciliation.execution_mode != mode
                or CANDIDATE_ROUTES.get((self.route.adapter.role, self.route.model)) != name):
            raise ValueError("未识别的生成路线或协议版本")
        if name == "ark-video":
            if self.route.upstream_kind != "deployment" or not re.fullmatch(r"ep-[A-Za-z0-9_-]+", self.route.upstream_id):
                raise ValueError("视频路线需要原私有部署绑定")
        elif self.route.upstream_kind != "model" or self.route.upstream_id != binding[1]:
            raise ValueError("生成路线与已验证的上游模型不符")

    def validate_profile(self, intent: MediaIntent, *, reference_images: int) -> None:
        """Validate declared parameters, without reading or preparing any reference."""
        if type(reference_images) is not int or reference_images not in (0, 1):
            raise ValueError("不支持该参考图数量")
        if (type(intent) is not MediaIntent or type(intent.prompt) is not str
                or not 0 < len(intent.prompt) <= CANDIDATE_PROMPT_LIMIT or not intent.prompt.strip()):
            raise ValueError(f"请提供非空生成描述，当前适配器最多接收 {CANDIDATE_PROMPT_LIMIT} 个字符")
        try:
            intent.prompt.encode("utf-8")
        except UnicodeError:
            raise ValueError("生成描述包含无效字符") from None
        values = dict(mode=intent.mode, resolution=intent.resolution, aspect_ratio=intent.aspect_ratio,
                      reference_images=reference_images, reference_videos=int('video' in direct_clips.kinds(intent)),
                      reference_audios=int(intent.mode in direct_clips.MODES and intent.enable_audio is True))
        for key in ("duration_sec", "enable_audio", "quality"):
            if getattr(intent, key) is not None:
                values[key] = getattr(intent, key)
        # The plan validator accepts partial requests. A paid wire request needs all choices.
        if self.route.adapter.role == "video" and (intent.duration_sec is None or intent.enable_audio is None):
            raise ValueError("请明确视频时长与声音设置")
        if self.route.ref.route_id == "openai-image" and intent.quality is None:
            raise ValueError("请明确图片质量")
        check = validate(self.route.adapter.role, self.route.model, values, route=self.route.ref.route_id)
        if not check["valid"]:
            raise ValueError(check["issues"][0]["message"])

    def prepare(self, intent: MediaIntent, *, clips=()) -> Request:
        """Compile exactly one observed combination. There is no model or mode fallback."""
        has_reference = type(intent) is MediaIntent and intent.reference_png is not None
        if type(intent) is not MediaIntent or (clips and self.route.adapter.role != "video"
                and intent.mode != direct_chain.MODE) or (
                self.route.adapter.role == "video" and has_reference):
            raise ValueError("参考素材与生成类型不一致")
        self.validate_profile(intent, reference_images=direct_clips.image_count(intent) if self.route.adapter.role == 'video' else int(has_reference or intent.mode == direct_chain.MODE))
        return _image(self.route, intent, clips) if self.route.adapter.role == "image" else _video(self.route, intent, clips)

    async def submit(self, intent: MediaIntent, transport: Transport, *, clips=()) -> Result:
        """Call once after the host's fenced, committed authorization to submit."""
        request = await run_local(self.prepare, intent, clips=clips)
        return await self._exchange(request, transport, intent=intent)

    async def query(self, accepted: AcceptedRequest, transport: Transport, *, prompt: str, enable_audio=False, duration_sec=None) -> Result:
        """One GET. Supply the original prompt only for private diagnostic redaction."""
        name = self.route.ref.route_id
        if (type(accepted) is not AcceptedRequest or accepted.route != self.route
                or accepted.request_id != self.scope.request or not accepted.provider_task_id
                or name not in _ASYNC_PATHS or not self.route.reconciliation.supports_task_query
                or type(prompt) is not str or not 0 < len(prompt) <= CANDIDATE_PROMPT_LIMIT):
            raise ValueError("无法核对原生成任务与路线，请勿重新提交")
        if name == "pixverse-v7" and not re.fullmatch("[1-9][0-9]{0,19}", accepted.provider_task_id):
            raise ValueError("视频任务编号无效")
        request = Request("GET", _ASYNC_PATHS[name][1] + accepted.provider_task_id)
        if duration_sec is not None and (type(duration_sec) is not int or not 1 <= duration_sec <= 45):
            raise ValueError("原视频时长无效")
        if type(enable_audio) is not bool:
            raise ValueError("原视频声音设置无效")
        return await self._exchange(request, transport, accepted=accepted, prompt=prompt, intent=None,
                                    enable_audio=enable_audio, duration_sec=duration_sec)

    async def _exchange(self, request, transport, *, intent=None, accepted=None, prompt="", enable_audio=False, duration_sec=None):
        started = monotonic()
        send = getattr(transport, "send", None)
        if not iscoroutinefunction(send):
            raise TypeError("生成传输必须使用异步 send")
        task_id = accepted.provider_task_id if accepted else None
        sensitive = (self.route.account_scope, self.route.endpoint_ref, self.route.upstream_id,
                     intent.prompt if intent else prompt, task_id or "")
        if isinstance(transport, HTTPS):
            sensitive += (transport.secret, transport.root)

        try:
            intervals = direct_chain.INTERVALS.get()
            start_ns = monotonic_ns()
            reply = await send(self.route, request)
            if intervals is not None and request.method == 'POST':
                intervals[self.scope.request] = (start_ns, monotonic_ns())
        except (OSError, OperationError, HTTPException) as error:
            report("media.transport_failed", transport_phase="status" if accepted else "submission",
                   error_type=type(error).__name__, **exception_details(error))
            timeout = isinstance(error, TimeoutError) or (
                isinstance(error, OperationError) and error.failure.code == "transfer_timeout")
            return await run_local(self._interpret, request, None, started, sensitive, intent, accepted,
                                   transport_issue="timeout" if timeout else "transport_failed")

        # Keep the single network exchange on the event loop. The local pool
        # handles bounded JSON parsing and image decoding without any I/O.
        return await run_local(self._interpret, request, reply, started, sensitive, intent, accepted, enable_audio=enable_audio, duration_sec=duration_sec)

    def _interpret(self, request, reply, started, sensitive, intent, accepted, *, transport_issue=None, enable_audio=False, duration_sec=None):
        body = {}
        status = wait = None

        def finish(state, **kwargs):
            # Video providers extract usage on success, never at submission
            # or from a progress response. A local validation error can follow
            # a successful upstream response.
            valid = state in ("succeeded", "completed")
            fields = _reported(self.route, body) if valid else ()
            operation = {"GET": "query", "POST": "submit"}[request.method] if fields else None
            counters = _REPORT_PATHS[self.route.ref.route_id]
            usage = tuple((counters[k], v) for k, v in fields if type(v) is int)
            wire_body = request.body
            return Result(state, body_sha256=hashlib.sha256(wire_body).hexdigest() if wire_body else None,
                          body_bytes=len(wire_body) if wire_body else 0, elapsed_ms=round((monotonic() - started) * 1000),
                          reported=fields, report_source=operation, usage=usage, **kwargs)

        def fail(issue, *, candidate=None, outcome=None):
            outcome = outcome or ("pending" if accepted else "unknown")
            phase = {"failed": "execution", "completed": "collection"}.get(
                outcome, "status" if accepted else "submission")
            # Never attach another task's diagnostic text to the current owner's record.
            foreign = issue in ("task_identity_mismatch", "conflicting_identity", "model_mismatch")
            incident = capture(self.scope, phase=phase, outcome=outcome, body={} if foreign else body,
                               http_status=status,
                               transport_issue=transport_issue, adapter_issue=None if transport_issue else issue,
                               sensitive=sensitive + (candidate or "",), wait_seconds=wait)
            state = "cancelled" if issue == "remote_cancelled" else outcome
            return finish(state, issue=issue, incident=incident, accepted=accepted,
                          candidate_task_id=candidate)

        if transport_issue:
            return fail(transport_issue)
        if type(reply) is not Response or type(reply.status) is not int or not 100 <= reply.status <= 599:
            return fail("invalid_http_response")
        status = reply.status
        if type(reply.retry_after) is int and 0 < reply.retry_after <= 86400:
            wait = reply.retry_after
        try:
            body = _parse(reply.body, request.response_limit)
        except (ValueError, RecursionError) as exc:
            result = fail("invalid_response_body")
            category = ('utf8' if isinstance(exc, UnicodeDecodeError) else 'json' if isinstance(exc, json.JSONDecodeError)
                        else 'depth' if isinstance(exc, RecursionError) else 'structure')
            report("media.response_invalid", request_key=self.scope.request, reference=result.incident.reference,
                   parser=category, expected="json_object", received_bytes=len(reply.body) if type(reply.body) is bytes else None,
                   utf8_offset=exc.start if isinstance(exc, UnicodeDecodeError) else None, **exception_details(exc))
            return result
        name = self.route.ref.route_id
        if _unexpected_identity(name, body):
            return fail("conflicting_identity")
        # The image gateway can echo the exact snapshot behind the approved
        # alias. Never use prefix matching or change the outbound model.
        snapshot = name == "openai-image" and body.get("model") == "gpt-image-2-2026-04-21"
        if "model" in body and body["model"] != _BINDINGS[name][1] and not snapshot:
            return fail("model_mismatch")
        if not accepted and _rejected(name, status, body):
            return fail("rejected", outcome="rejected")
        if self.route.adapter.role == "image":
            return self._image_result(intent, status, body, finish, fail)
        return self._video_result(accepted, status, body, finish, fail, enable_audio, duration_sec)

    def _image_result(self, intent, status, body, finish, fail):
        gpt = self.route.ref.route_id == "openai-image"
        rows = body.get("data")
        if (status != 200 or _bad_envelope(body) or type(rows) is not list or len(rows) != 1
                or type(rows[0]) is not dict or _bad_envelope(rows[0])
                or any(key in body for key in ("id", "task_id", "video_id", "status", "output", "Resp"))):
            return fail("invalid_image_receipt")
        row = rows[0]
        if gpt:
            if "url" in row or type(row.get("b64_json")) is not str:
                return fail("invalid_image_result")
            try:
                artifact = base64.b64decode(row["b64_json"], validate=True)
            except ValueError:
                return fail("invalid_base64", outcome="completed")
            if (direct_clips.png_size(artifact) != intent.resolution or body.get("size") != intent.resolution
                    or body.get("output_format") != "png" or body.get("quality") != "low"):
                return fail("image_spec_mismatch", outcome="completed")
        else:
            if "b64_json" in row or not row.get("url"):
                return fail("invalid_image_result")
            artifact = _url(row["url"])
            if not artifact or row.get("size") != intent.resolution or row.get("output_format") != (
                    "png" if intent.mode == direct_chain.MODE else "jpeg"):
                return fail("image_spec_mismatch", outcome="completed")
        return finish("succeeded", artifact=artifact)

    def _video_result(self, accepted, status, body, finish, fail, enable_audio, duration_sec):
        name = self.route.ref.route_id
        pix = name == "pixverse-v7"
        wan = name == "happywan"
        source = body.get("Resp") if pix else body.get("output") if wan else body
        if type(source) is not dict:
            return fail("missing_task_envelope")
        if "model" in source and source["model"] != _BINDINGS[name][1]:
            return fail("model_mismatch")
        task_id = _task(name, source, query=bool(accepted))
        if not task_id:
            if any(k in source for k in ("id", "task_id", "video_id")):
                return fail("conflicting_identity")
            return fail("missing_task_identity")
        if accepted and task_id != accepted.provider_task_id:
            return fail("task_identity_mismatch")
        if (source is not body and any(k in body for k in ("id", "task_id", "video_id", "status", "task_status"))
                or ("task_id" if pix else "video_id") in source
                or ("status" if wan else "task_status") in source):
            return fail("conflicting_identity")
        candidate = None if accepted else task_id
        if (status != 200 or (pix and "ErrCode" not in body)
                or (source is not body and _bad_envelope(body))):
            return fail("conflicting_receipt", candidate=candidate)
        state = source.get("task_status" if wan else "status")
        content = body.get("content")
        location = (source.get("url") if pix else source.get("video_url") if wan else
                    content.get("video_url") if type(content) is dict else None)
        if not accepted:
            expected = "PENDING" if wan else None
            if _bad_envelope(source) or state != expected or location is not None:
                return fail("conflicting_submission", candidate=task_id)
            return finish("accepted", accepted=AcceptedRequest(self.route, self.scope.request, task_id))
        if pix:
            if type(state) is not int:
                return fail("invalid_status")
            pending, failed, success = (3, 4, 5, 9, 10), (7, 8), 1
        elif wan:
            pending, failed, success = ("PENDING", "RUNNING"), ("FAILED", "CANCELED"), "SUCCEEDED"
        else:
            pending, failed, success = ("queued", "running"), ("failed", "cancelled", "expired"), "succeeded"
        if state in failed:
            if location is not None or ("error" in source and "code" in source):
                return fail("conflicting_terminal")
            if state in ("CANCELED", "cancelled"):
                return fail("remote_cancelled", outcome="failed")
            return fail("remote_terminal", outcome="failed")
        if _bad_envelope(source):
            return fail("conflicting_status")
        if state in pending and location is None:
            return finish("pending", accepted=accepted)
        if state != success:
            return fail("unknown_status")
        if name == "ark-video" and any(
                key in body and (type(body[key]) is not type(expected) or body[key] != expected)
                for key, expected in (("generate_audio", enable_audio), ("ratio", "16:9"), ("resolution", "480p"),
                                      ("output_format", "mp4"), ("duration", duration_sec if duration_sec is not None else 4))):
            return fail("video_spec_mismatch", outcome="completed")
        artifact = _url(location)
        if not artifact:
            return fail("invalid_video_url", outcome="completed")
        return finish("succeeded", accepted=accepted, artifact=artifact)
