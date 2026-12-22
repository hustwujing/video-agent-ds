"""Xiaobai sandbox model routes. Model traffic carries no storage capability."""

import asyncio
import anyio
from hashlib import sha256
import json
import os
import re

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from shared import db, model_requests, telemetry as obs
from shared.runtime_config import validate, value as configured
from shared.errors import exception_site
from shared.model_calibration import Calibration
from shared.error_diagnostics import ResponseProbe, exception_details, report as diagnostic_event

validate()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
ROUTES = {"deepseek": {"messages", "messages/count_tokens"},
          "claude": {"messages", "messages/count_tokens"},
          "codex": {"responses"}}
calibration = Calibration()
BODY_LIMIT = configured("GATEWAY_MAX_REQUEST_BYTES")


@app.on_event('startup')
def startup():
    from shared.v4_schema import require_ready
    require_ready()


@app.get("/healthz")
def health():
    return {"status": "ok"}


def grant(token, harness):
    if not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{32}\.[0-9a-f]{64}", token):
        raise HTTPException(401, "invalid_capability")
    job_id, execution_id, _ = token.split(".")
    digest = sha256(token.encode()).hexdigest()
    with db.tx() as cur:
        cur.execute('SELECT auth_harness,auth_model FROM sandbox_agent_jobs WHERE job_id=%s AND execution_id=%s '
                    'AND capability_hash=%s AND auth_expires_at>UNIX_TIMESTAMP() AND is_deleted=0', (job_id, execution_id, digest))
        row = cur.fetchone()
    if not row or row['auth_harness']!=harness or not row['auth_model']:
        raise HTTPException(401, "invalid_capability")
    return job_id, execution_id, digest, row['auth_model']


class StreamUsage:
    """Read native Messages and Responses usage from a bounded SSE line buffer."""

    def __init__(self):
        self.pending = b""
        self.usage = {}
        self.terminal = False
        self.diagnostic = None
        self.parse_failures = 0
        self.error_code = None

    def provider_failure(self, status, error, probe):
        if status in ('failed', 'incomplete', 'cancelled'):
            self.terminal = True
            self.error_code = self.error_code or 'model_response_' + status
        elif error:
            self.error_code = self.error_code or 'model_stream_error'
        else:
            return
        probe.provider_error(error)
        self.note_failure(probe)

    def note_failure(self, probe, error=None):
        self.parse_failures += 1
        if self.diagnostic is None:
            self.diagnostic = probe.snapshot(error)

    def feed(self, fragment):
        frame = self.pending + fragment
        lines = frame.split(b"\n")
        self.pending = lines.pop()
        if len(self.pending) > 512 * 1024:
            probe = ResponseProbe(); probe.phase = 'sse_line_budget'; probe.raw = self.pending
            self.note_failure(probe)
            self.pending = b""
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            if line[5:].strip() == b'[DONE]':
                continue  # Does not replace native Messages/Responses terminal evidence.
            probe = ResponseProbe()
            if len(line) > 512 * 1024:
                probe.phase = 'sse_line_budget'; probe.raw = line
                self.note_failure(probe)
                continue
            try:
                event = probe.require(probe.decode(line[5:]), dict, 'event')
            except (ValueError, UnicodeError, RecursionError) as error:
                self.note_failure(probe, error)
                continue
            kind = event.get("type")
            if kind is not None and not isinstance(kind, str):
                probe.phase = 'event_type'
                self.note_failure(probe)
                continue
            response = event.get('response')
            nested = response if isinstance(response, dict) else {}
            status = kind.removeprefix('response.') if kind and kind.startswith('response.') else None
            self.provider_failure(status, event.get('error') or nested.get('error') or kind == 'error', probe)
            self.terminal |= kind in {"message_stop", "response.completed"}
            message = event.get("message") or event.get("response") or {}
            usage = event.get("usage") or (message.get("usage") if isinstance(message, dict) else None)
            if isinstance(usage, dict):
                self.usage.update(usage)
            elif usage is not None:
                self.note_failure(probe)

    def logical_input(self):
        """Unweighted input only. Partial and ambiguous counters cannot seed a later call."""
        if not self.terminal or self.parse_failures:
            return None
        usage = self.usage
        def valid(n):
            return type(n) is int and 0 <= n <= 64 * 1024**2

        ordinary = usage.get('input_tokens')
        output = usage.get('output_tokens')
        if not valid(output):
            return None
        read = usage.get('cache_read_input_tokens', 0)
        write = usage.get('cache_creation_input_tokens', 0)
        if not valid(read) or not valid(write):
            return None
        if 'input_tokens_details' in usage:
            details = usage['input_tokens_details']
            if not isinstance(details, dict) or read or write or not valid(ordinary):
                return None
            cached = details.get('cached_tokens', 0)
            return ordinary if valid(cached) and cached <= ordinary else None
        if 'prompt_cache_hit_tokens' in usage or 'prompt_cache_miss_tokens' in usage:
            hit = usage.get('prompt_cache_hit_tokens', 0)
            miss = usage.get('prompt_cache_miss_tokens')
            if not valid(hit) or read or write:
                return None
            if 'prompt_cache_miss_tokens' in usage:
                return hit + miss if valid(miss) else None
            return ordinary if valid(ordinary) and hit <= ordinary else None
        return ordinary + read + write if valid(ordinary) else None

    def charged(self):
        if not self.terminal:
            return None
        usage = self.usage
        def valid(n):
            return type(n) is int and 0 <= n <= 64 * 1024**2

        counters = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens',
                    'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens', 'total_tokens')
        if any(key in usage and not valid(usage[key]) for key in counters):
            return None
        details = usage.get('input_tokens_details')
        has_split = 'prompt_cache_hit_tokens' in usage or 'prompt_cache_miss_tokens' in usage
        if ('input_tokens_details' in usage or has_split) and (
                usage.get('cache_read_input_tokens') or usage.get('cache_creation_input_tokens')):
            return None
        if 'input_tokens_details' in usage and (has_split or not isinstance(details, dict)
                or not valid(details.get('cached_tokens', 0))
                or details.get('cached_tokens', 0) > usage.get('input_tokens', 0)):
            return None
        if ('prompt_cache_hit_tokens' in usage and 'prompt_cache_miss_tokens' not in usage
                and usage['prompt_cache_hit_tokens'] > usage.get('input_tokens', 0)):
            return None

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


class GatewayEntry:
    """Reject before body/SQL, with equal cluster shares and no wait queue."""
    def __init__(self, app):
        self.app=app
        self.active=0
        self.limit=configured('GATEWAY_ENTRY_LIMIT')//configured('GATEWAY_INSTANCE_COUNT')

    async def __call__(self, scope, receive, send):
        if scope['type']!='http' or scope.get('path')=='/healthz':
            return await self.app(scope,receive,send)
        if self.active>=self.limit:
            return await Response(status_code=503,headers={'x-xiaobai-model-error':'model_capacity'})(scope,receive,send)
        self.active+=1
        try:
            await self.app(scope,receive,send)
        finally:self.active-=1


app.add_middleware(GatewayEntry)


async def complete(upstream,client,request_id,*,state,actual=None,code=None):
    # Starlette client-disconnect cancellation must not skip durable settlement.
    with anyio.CancelScope(shield=True):
        for target, resource in (('upstream', upstream), ('client', client)):
            if resource is None:
                continue
            try:
                with anyio.fail_after(1):
                    await resource.aclose()
            except Exception as error:
                diagnostic_event('sandbox.model_close_failed', model_request_id=request_id,
                                 reason=target, error_type=type(error).__name__, **exception_details(error))
        with anyio.move_on_after(10):
            try:
                await run_in_threadpool(model_requests.finish,request_id,state=state,actual_tokens=actual,error_code=code)
                return True
            except Exception as error:
                diagnostic_event('sandbox.model_settlement_failed',model_request_id=request_id,error_type=type(error).__name__,**exception_details(error),exception_site=exception_site(error))
    return False


class ModelStream(StreamingResponse):
    def __init__(self,upstream,client,request_id,deadline,*,estimate=None,**kwargs):
        self.estimate = estimate
        self.upstream,self.client,self.request_id,self.deadline=upstream,client,request_id,deadline
        self.usage=StreamUsage();self.total=0;self.received=bytearray();self.done=False
        self.probe=ResponseProbe();self.probe.phase='read';self.probe.status=upstream.status_code
        self.settlement_started = self.settled = False
        self.is_sse='text/event-stream' in upstream.headers.get('content-type','')
        super().__init__(self.fragments(),**kwargs)

    async def fragments(self):
        async for fragment in self.upstream.aiter_bytes():
            self.total+=len(fragment)
            if self.total>configured('GATEWAY_MAX_RESPONSE_BYTES'):
                self.probe.phase='response_budget'
                raise ValueError('model_response_too_large')
            if self.is_sse:
                self.usage.feed(fragment)
                if not self.usage.terminal:
                    yield fragment
                    continue
            # Hold only the SSE terminal suffix or the already bounded JSON body.
            # A native client may start its next request before reading HTTP EOF.
            self.received.extend(fragment)
        if self.is_sse and self.usage.pending:
            self.usage.feed(b"\n")
        if not self.is_sse:
            try:
                body=self.probe.require(self.probe.decode(self.received),dict,'root')
                self.usage.provider_failure(body.get('status'), body.get('error'), self.probe)
                usage=self.probe.require(body.get('usage'),dict,'usage')
                self.usage.usage = usage
                if body.get('status') in (None, 'completed') and not body.get('error'):
                    self.usage.terminal = True
            except (ValueError,AttributeError,TypeError,RecursionError) as error:
                self.usage.note_failure(self.probe,error)
        self.done = self.usage.terminal
        if not await self.settle():
            raise ValueError('model_settlement_unconfirmed')
        for offset in range(0, len(self.received), 65536):
            yield bytes(self.received[offset:offset+65536])

    async def settle(self):
        self.settlement_started = True
        actual = self.usage.charged() if self.done else None
        code = self.usage.error_code
        if self.done and actual is None and self.request_id:
            code = code or 'model_usage_unconfirmed'
            diagnostic_event('sandbox.model_usage_unconfirmed', model_request_id=self.request_id,
                             error_code=code, error_phase='settlement', side_effect_state='completed')
        self.settled = await complete(self.upstream, self.client, self.request_id,
                              state='completed' if self.done else 'unknown', actual=actual,
                              code=code or (None if self.done else 'model_outcome_unknown'))
        if self.estimate:
            try:
                logical = self.usage.logical_input() if self.settled and self.done and not code and self.upstream.is_success else None
                calibration.finish(self.estimate, logical)
                diagnostic_event('sandbox.model_input_estimate', model_request_id=self.request_id,
                                 logical_input_tokens=logical, **self.estimate.metrics())
            except Exception as error:
                diagnostic_event('sandbox.model_calibration_failed', model_request_id=self.request_id,
                                 error_type=type(error).__name__, **exception_details(error))
        return self.settled

    async def __call__(self,scope,receive,send):
        code=None
        try:
            async with asyncio.timeout_at(self.deadline):
                await super().__call__(scope,receive,send)
        except (TimeoutError,httpx.HTTPError,ValueError,OSError) as error:
            code = ('model_delivery_failed' if self.settled else 'model_settlement_unconfirmed'
                    if self.settlement_started else 'model_outcome_unknown')
            if not self.settlement_started and isinstance(error, (TimeoutError, httpx.TimeoutException)):
                self.usage.error_code = self.usage.error_code or 'model_response_timeout'
            diagnostic_event('sandbox.model_stream_failed',model_request_id=self.request_id,
                      error_type=type(error).__name__,code=code,error_code=code,
                      side_effect_state='completed' if self.done else 'unknown',
                      response_bytes=self.total,diagnostic=self.probe.snapshot(error),exception_site=exception_site(error))
        finally:
            if self.usage.diagnostic or not self.done:
                diagnostic=self.usage.diagnostic or self.probe.snapshot()
                if not self.usage.diagnostic and not code:diagnostic['parse_phase']='terminal'
                diagnostic_event('sandbox.model_response_diagnostic',model_request_id=self.request_id,
                          diagnostic=diagnostic,parse_failures=self.usage.parse_failures,
                          terminal_received=self.done,response_bytes=self.total,
                          side_effect_state='completed' if self.done else 'unknown')
            if not self.settlement_started:
                await self.settle()


@app.post("/v1/models/{harness}/v1/{route:path}")
async def forward(harness: str, route: str, request: Request):
    if route not in ROUTES.get(harness, ()):
        raise HTTPException(404, "model_route_not_found")
    token = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
    job_id, execution_id, digest, model = await run_in_threadpool(grant, token, harness)
    raw = bytearray()
    try:
        async with asyncio.timeout(configured('GATEWAY_BODY_SECONDS')):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > BODY_LIMIT:raise HTTPException(413, "model_request_too_large")
                raw.extend(chunk)
    except ClientDisconnect:return Response(status_code=499)
    except TimeoutError:raise HTTPException(408,'model_request_body_timeout') from None
    try:payload = json.loads(raw)
    except (ValueError, UnicodeError):raise HTTPException(400, "invalid_model_request") from None
    if not isinstance(payload, dict) or payload.get("model") != model:
        obs.event("sandbox.model_rejected", job_id=job_id, harness=harness, reason="model_scope_invalid")
        raise HTTPException(403, "model_scope_invalid")
    key_name = "max_output_tokens" if harness == "codex" else "max_tokens"
    maximum = payload.get(key_name, configured("GATEWAY_DEFAULT_OUTPUT_TOKENS"))
    if type(maximum) is not int or maximum < 1:raise HTTPException(400, "model_output_budget_invalid")
    prefix = "XIAOBAI_GATEWAY_" + harness.upper()
    base = os.environ.get(prefix + "_UPSTREAM", "").rstrip("/")
    key = os.environ.get(prefix + "_KEY", "")
    if not base or not key:raise HTTPException(503, "model_route_unavailable")
    count_only = route.endswith("count_tokens")
    if harness == "deepseek":maximum = min(maximum, configured("GATEWAY_DEEPSEEK_OUTPUT_TOKENS"))
    request_hash=sha256((route+'\n'+json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False)).encode()).hexdigest()
    estimate = None
    if not count_only:
        scope = (job_id, execution_id, digest, harness, model, base, route,
                 request.headers.get("anthropic-version"), request.headers.get("anthropic-beta"),
                 request.headers.get("accept"))
        estimate = await calibration.begin(scope, payload, len(raw), f"{harness}/{model}")
    input_tokens = estimate.candidate if estimate and estimate.applied else len(raw) // 2
    try:
        reservation=await run_in_threadpool(model_requests.reserve,job_id,execution_id,digest,input_tokens,
                    min(maximum,configured('GATEWAY_MAX_OUTPUT_TOKENS')),harness=harness,
                    request_hash=request_hash,count_only=count_only)
    except model_requests.Rejected as error:
        if isinstance(error, model_requests.BudgetRejected):
            # reserve has already released the job lock. No upstream intent exists.
            obs.event('sandbox.model_budget_rejected', job_id=job_id, execution_id=execution_id,
                      harness=harness, count_only=count_only, status=error.status,
                      error_code=error.code, error_phase='model_request', side_effect_state='none',
                      requests_left=error.requests_left, budget_left=error.budget_left,
                      input_estimate=error.input_estimate, output_floor=error.output_floor,
                      **(estimate.metrics() if estimate else {}))
        raise HTTPException(error.status,error.code,headers={'x-xiaobai-model-error':error.code}) from None
    request_id=reservation['request_id'];allowed_output=reservation['allowed_output']
    if not count_only and allowed_output != payload.get(key_name):
        payload[key_name] = allowed_output
        raw = json.dumps(payload, ensure_ascii=False).encode()
    headers = {"authorization": "Bearer " + key, "x-api-key": key, "content-type": "application/json"}
    if request_id:headers['x-client-request-id']=request_id
    for header in ("anthropic-version", "anthropic-beta", "accept"):
        if header in request.headers:headers[header] = request.headers[header]
    client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(configured("GATEWAY_READ_SECONDS"), connect=configured("GATEWAY_CONNECT_SECONDS")))
    deadline=asyncio.get_running_loop().time()+configured('GATEWAY_TOTAL_SECONDS');upstream=None
    try:
        async with asyncio.timeout_at(deadline):
            upstream = await client.send(client.build_request("POST", base + "/" + route, content=bytes(raw), headers=headers), stream=True)
            try:
                await run_in_threadpool(model_requests.record_identity,request_id,
                                       upstream.headers.get('request-id') or upstream.headers.get('x-request-id'))
            except Exception as error:
                diagnostic_event('sandbox.model_identity_failed', model_request_id=request_id,
                                 http_status=upstream.status_code, error_type=type(error).__name__, **exception_details(error))
                if upstream.status_code < 400:
                    raise
            diagnostic_event("sandbox.model_upstream", job_id=job_id, harness=harness, status=upstream.status_code,model_request_id=request_id)
            if upstream.status_code >= 400:
                status=upstream.status_code
                known=status in {400,401,403,404,422,429}
                code='model_throttled' if status==429 else 'model_request_rejected' if known else 'model_outcome_unknown'
                await complete(upstream,client,request_id,state='rejected' if known else 'unknown',actual=0 if known else None,code=code)
                return Response(json.dumps({'error':{'message':f'模型请求失败（HTTP {status}）','type':code}}),
                                status_code=status if known else 409,media_type='application/json',headers={'x-xiaobai-model-error':code})
    except (httpx.ConnectError,httpx.ConnectTimeout,httpx.PoolTimeout) as error:
        diagnostic_event('sandbox.model_preconnect_failed',job_id=job_id,model_request_id=request_id,
                  **exception_details(error))
        await complete(upstream,client,request_id,state='rejected',actual=0,code='model_preconnect_failed')
        raise HTTPException(503,'model_preconnect_failed',headers={'x-xiaobai-model-error':'model_preconnect_failed'}) from None
    except (Exception,asyncio.CancelledError) as error:
        cause = 'model_response_timeout' if isinstance(error, (TimeoutError, httpx.TimeoutException)) else 'model_outcome_unknown'
        await complete(upstream,client,request_id,state='unknown',code=cause)
        obs.event('sandbox.model_transport_failed',job_id=job_id,model_request_id=request_id,error_type=type(error).__name__,**exception_details(error),exception_site=exception_site(error))
        if isinstance(error,asyncio.CancelledError):raise
        raise HTTPException(409,'model_outcome_unknown',headers={'x-xiaobai-model-error':'model_outcome_unknown'}) from None
    return ModelStream(upstream,client,request_id,deadline,estimate=estimate,media_type=upstream.headers.get('content-type','application/json'),
                       headers={'Cache-Control':'no-cache','x-xiaobai-model-request-id':request_id or ''})
