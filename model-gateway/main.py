"""Xiaobai sandbox model routes. Model traffic carries no storage capability."""

from hashlib import sha256
import json
import os
import re

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from shared import db, telemetry as obs
from shared.runtime_config import validate, value as configured

validate()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
ROUTES = {"deepseek": {"messages", "messages/count_tokens"},
          "claude": {"messages", "messages/count_tokens"},
          "codex": {"responses"}}
BODY_LIMIT = configured("GATEWAY_MAX_REQUEST_BYTES")


@app.get("/healthz")
def health():
    return {"status": "ok"}


def grant(token, harness):
    if not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{32}\.[0-9a-f]{64}", token):
        raise HTTPException(401, "invalid_capability")
    job_id, execution_id, _ = token.split(".")
    digest = sha256(token.encode()).hexdigest()
    with db.tx() as cur:
        cur.execute("SELECT m.payload FROM media_jobs m JOIN sandbox_agent_jobs a ON a.job_id=m.id "
                    "WHERE m.id=%s AND a.execution_id=%s AND a.capability_hash=%s AND m.sandbox_id IS NOT NULL AND m.kind='agent_edit' AND m.status='running' "
                    "AND m.cancel_requested IS NULL AND m.execution_deadline>UNIX_TIMESTAMP()", (job_id, execution_id, digest))
        row = cur.fetchone()
    spec = db.decode(row["payload"]) if row else None
    if not spec or spec["harness"] != harness:
        raise HTTPException(401, "invalid_capability")
    return job_id, execution_id, digest, spec["model"]


def reserve(job_id, execution_id, digest, input_tokens, maximum, *, count_only=False):
    with db.tx() as cur:
        cur.execute("SELECT a.requests_left,a.tokens_left FROM sandbox_agent_jobs a JOIN media_jobs m ON m.id=a.job_id "
                    "WHERE a.job_id=%s AND a.execution_id=%s AND a.capability_hash=%s AND m.status='running' "
                    "AND m.cancel_requested IS NULL AND m.execution_deadline>UNIX_TIMESTAMP() "
                    "FOR UPDATE", (job_id, execution_id, digest))
        budget = cur.fetchone()
        if budget is None:
            raise HTTPException(401, "invalid_capability")
        if budget["requests_left"] <= 0:
            raise HTTPException(429, "request_budget_exhausted", headers={"x-xiaobai-model-error": "model_budget_exhausted"})
        amount = 0
        if not count_only:
            remaining_output = budget["tokens_left"] - input_tokens
            if remaining_output < min(maximum, 1024):
                obs.event("sandbox.model_budget_rejected", job_id=job_id, input_token_estimate=input_tokens,
                          tokens_left=budget["tokens_left"], requests_left=budget["requests_left"])
                raise HTTPException(429, "context_exceeds_remaining_budget",
                                    headers={"x-xiaobai-model-error": "model_context_over_budget"})
            maximum = min(maximum, remaining_output)
            amount = input_tokens + maximum
        cur.execute("UPDATE sandbox_agent_jobs SET requests_left=requests_left-1,tokens_left=tokens_left-%s "
                    "WHERE job_id=%s", (amount, job_id))
        return amount, maximum


class StreamUsage:
    """Read native Messages and Responses usage from a bounded SSE line buffer."""

    def __init__(self):
        self.pending = b""
        self.usage = {}
        self.terminal = False

    def feed(self, fragment):
        frame = self.pending + fragment
        lines = frame.split(b"\n")
        self.pending = lines.pop()
        if len(self.pending) > 512 * 1024:
            self.pending = b""
        for line in lines:
            if not line.startswith(b"data:") or len(line) > 512 * 1024:
                continue
            try:
                event = json.loads(line[5:])
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            self.terminal |= kind in {"message_stop", "response.completed"}
            message = event.get("message") or event.get("response") or {}
            usage = event.get("usage") or (message.get("usage") if isinstance(message, dict) else None)
            if isinstance(usage, dict):
                self.usage.update(usage)

    def charged(self):
        if not self.terminal:
            return None
        usage = self.usage
        def count(value):
            return value if type(value) is int and value >= 0 else 0

        ordinary = count(usage.get("input_tokens"))
        output = count(usage.get("output_tokens"))
        read = count(usage.get("cache_read_input_tokens"))
        write = count(usage.get("cache_creation_input_tokens"))
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            read = min(ordinary, count(details.get("cached_tokens")))
            ordinary -= read
        elif "prompt_cache_hit_tokens" in usage or "prompt_cache_miss_tokens" in usage:
            read = count(usage.get("prompt_cache_hit_tokens"))
            if "prompt_cache_miss_tokens" in usage:
                ordinary = count(usage["prompt_cache_miss_tokens"])
            else:
                ordinary -= min(ordinary, read)
        if ordinary or output or read or write:
            # Same budget weighting as the Ali Gateway for provider-reported cache traffic.
            return ordinary + output + ((read * configured("GATEWAY_CACHE_READ_PERCENT") + 99) // 100
                                         + (write * configured("GATEWAY_CACHE_WRITE_PERCENT") + 99) // 100)
        return count(usage.get("total_tokens")) or None


def settle(job_id, reserved, actual):
    if actual is None or not reserved or actual == reserved:
        return
    with db.tx() as cur:
        cur.execute("UPDATE sandbox_agent_jobs SET tokens_left=GREATEST(0,tokens_left+%s) WHERE job_id=%s",
                    (reserved - actual, job_id))


@app.post("/v1/models/{harness}/v1/{route:path}")
async def forward(harness: str, route: str, request: Request):
    if route not in ROUTES.get(harness, ()):
        raise HTTPException(404, "model_route_not_found")
    token = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
    job_id, execution_id, digest, model = await run_in_threadpool(grant, token, harness)
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > BODY_LIMIT:
                raise HTTPException(413, "model_request_too_large")
            raw.extend(chunk)
    except ClientDisconnect:
        return Response(status_code=499)
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "invalid_model_request") from None
    if not isinstance(payload, dict) or payload.get("model") != model:
        obs.event("sandbox.model_rejected", job_id=job_id, harness=harness, reason="model_scope_invalid")
        raise HTTPException(403, "model_scope_invalid")
    key_name = "max_output_tokens" if harness == "codex" else "max_tokens"
    maximum = payload.get(key_name, configured("GATEWAY_DEFAULT_OUTPUT_TOKENS"))
    if type(maximum) is not int or maximum < 1:
        raise HTTPException(400, "model_output_budget_invalid")
    prefix = "XIAOBAI_GATEWAY_" + harness.upper()
    base = os.environ.get(prefix + "_UPSTREAM", "").rstrip("/")
    key = os.environ.get(prefix + "_KEY", "")
    if not base or not key:
        raise HTTPException(503, "model_route_unavailable")
    count_only = route.endswith("count_tokens")
    if harness == "deepseek":
        maximum = min(maximum, configured("GATEWAY_DEEPSEEK_OUTPUT_TOKENS"))
    amount, allowed_output = await run_in_threadpool(
        reserve, job_id, execution_id, digest, len(raw) // 2, min(maximum, configured("GATEWAY_MAX_OUTPUT_TOKENS")), count_only=count_only)
    if not count_only and allowed_output != payload.get(key_name):
        payload[key_name] = allowed_output
        raw = json.dumps(payload, ensure_ascii=False).encode()
    # Ali base URLs include their native /v1 suffix.
    headers = {"authorization": "Bearer " + key, "x-api-key": key, "content-type": "application/json"}
    for header in ("anthropic-version", "anthropic-beta", "accept"):
        if header in request.headers:
            headers[header] = request.headers[header]
    client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(configured("GATEWAY_READ_SECONDS"), connect=configured("GATEWAY_CONNECT_SECONDS")))
    try:
        upstream = await client.send(client.build_request("POST", base + "/" + route, content=bytes(raw), headers=headers), stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(502, "model_transport_unavailable") from None
    obs.event("sandbox.model_upstream", job_id=job_id, harness=harness, status=upstream.status_code)
    media = upstream.headers.get("content-type", "application/json")
    if upstream.status_code >= 400:
        status = upstream.status_code
        # Classify provider failures without logging provider request/response bodies.
        try:
            error_body = bytearray()
            async for fragment in upstream.aiter_bytes():
                if len(error_body) + len(fragment) > 16_384:
                    break
                error_body.extend(fragment)
            err = (json.loads(error_body).get("error") or {})
            code = err.get("code") or err.get("type") or ""
            if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", code):
                obs.event("sandbox.model_provider_error", job_id=job_id, harness=harness, status=status, code=code)
        except (ValueError, AttributeError, TypeError, httpx.HTTPError):
            pass
        await upstream.aclose()
        await client.aclose()
        if status in {400, 401, 403, 404, 422, 429}:
            await run_in_threadpool(settle, job_id, amount, 0)
        return Response(json.dumps({"error": {"message": f"模型请求失败（HTTP {status}）",
                                               "type": "model_upstream_error"}}),
                        status_code=status, media_type="application/json")

    async def stream():
        usage = StreamUsage()
        try:
            async for fragment in upstream.aiter_bytes():
                usage.feed(fragment)
                yield fragment
        finally:
            await upstream.aclose()
            await client.aclose()
            try:
                await run_in_threadpool(settle, job_id, amount, usage.charged())
            except Exception as error:
                obs.event("sandbox.model_settlement_failed", job_id=job_id, error_type=type(error).__name__)

    return StreamingResponse(stream(), media_type=media, headers={"Cache-Control": "no-cache"})
