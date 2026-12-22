"""ASGI tracing that leaves streaming and upload backpressure intact."""
from shared.error_diagnostics import exception_details
import logging
import re
from time import perf_counter
from uuid import uuid4

from starlette.responses import JSONResponse
from pymysql.err import OperationalError
from shared import telemetry as obs
from shared.errors import Failure, from_exception, exception_site
from shared.runtime_config import value
from .auth import AUTH_DIAGNOSTICS


class TraceMiddleware:
    def __init__(self, app):
        self.app = app
        self.rejected = {}
        self.rejection_reasons = {}
        self.rejected_at = perf_counter()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        supplied = headers.get(b"traceparent", b"").decode(errors="ignore")
        trace = supplied.split("-")[1] if re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", supplied) else uuid4().hex
        client_message=headers.get(b"x-client-message-id",b"").decode(errors="ignore")
        client_message=client_message if re.fullmatch(r"[A-Za-z0-9_-]{8,80}",client_message) else None
        request = uuid4().hex
        method = scope["method"]
        status = 500
        path = scope["path"]
        content_type = headers.get(b"content-type", b"").decode(errors="replace")
        response_type = ""
        api = path.startswith("/api/")
        credits = path.startswith('/api/credits/')
        attachment = method == 'POST' and re.fullmatch(r'/api/conversations/[^/]+/assets(?:/prepare|/status|/commit|/abort)?/?', path)
        capture = api and not credits and not attachment and obs.debug_enabled() and not (
            path.endswith(("/assets/import", "/export", "/workspace-export"))
        )
        inbound = obs.Body() if capture else None
        outbound = obs.Body() if capture else None
        clock = perf_counter()
        incoming_logged = False
        response_started = False
        response_complete=False
        response_bytes=0
        client_disconnected=False

        def capture_request():
            nonlocal incoming_logged
            if inbound is not None and not incoming_logged:
                obs.capture("http.server", "input", inbound.sample(content_type), fields={"method": method})
                incoming_logged = True

        async def receive_body():
            nonlocal client_disconnected
            message = await receive()
            if message["type"]=="http.disconnect":client_disconnected=True
            if inbound is not None and message["type"] == "http.request":
                inbound.add(message.get("body", b""))
                if not message.get("more_body"):
                    capture_request()
            return message

        async def send_body(message):
            nonlocal status,response_type,response_started,response_complete,response_bytes
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                response_type = dict(message["headers"]).get(b"content-type", b"").decode(errors="replace")
                message["headers"] += [(b"x-request-id", request.encode()), (b"x-trace-id", trace.encode())]
                if credits:
                    message["headers"] = [(k, v) for k, v in message["headers"] if k.lower() != b'cache-control']
                    message["headers"].append((b'cache-control', b'private, no-store'))
                if response_type.startswith("text/event-stream"):
                    obs.event("http.sse.open", status=status)
            elif outbound is not None and message["type"] == "http.response.body":
                outbound.add(message.get("body", b""))
            await send(message)
            if message["type"]=="http.response.body":
                response_bytes+=len(message.get("body",b""))
                if not message.get("more_body",False):response_complete=True

        with obs.bind(trace_id=trace,request_id=request,client_message_id=client_message):
            try:
                await self.app(scope, receive_body, send_body)
            except Exception as error:
                if isinstance(error, OperationalError) and error.args and error.args[0] in (1040, 2002, 2003, 2006, 2013):
                    failure = Failure("database_unavailable", "系统暂时无法查询任务或文件状态", "infrastructure",
                                      "稍后刷新查看原任务状态，再决定是否重试", True)
                    if scope.get("xiaobai_auth_failure") == "session_database_read_failed":
                        failure = Failure("session_database_unavailable", "暂时无法读取登录状态", "authorization",
                                          "请稍后重试，无需重新登录", True)
                else:
                    failure = from_exception(error, "internal")
                if isinstance(error, ValueError):
                    # Request parsing has its own handler. A stray ValueError is an internal fault.
                    failure = Failure('internal_value_error', '服务内部处理失败', 'internal',
                                      '请先核对原任务状态并提供排查编号', False, 'unknown')
                obs.event("http.server.error", level=logging.ERROR, error_type=type(error).__name__, **exception_details(error),
                          error_code=failure.code, error_phase=failure.phase, error_site=exception_site(error))
                if not credits and not attachment:
                    obs.capture("http.server.error", "output", {"error": str(error)})
                if response_started:
                    raise
                status = {"state_service_unavailable": 503, "database_busy": 503, "storage_capacity": 503, "database_unavailable": 503, "session_database_unavailable": 503, "bos_unconfigured": 503, "uploaded_object_mismatch": 422,
                          "stored_file_missing": 404, "storage_access_denied": 503, "storage_read_failed": 503,
                          "material_not_found": 404, "material_reference_unbound": 404,
                          "material_preview_file_missing": 404, "material_path_conflict": 409,
                          "storage_write_failed": 503, "stored_file_corrupt": 502,
                          "invalid_transfer_url": 400, "transfer_address_denied": 400,
                          "transfer_too_large": 413, "transfer_timeout": 504}.get(
                              failure.code, 502 if failure.phase == "file_transfer" else 500)
                await JSONResponse({"detail": failure.message, "error": failure.public()},
                                   status_code=status, headers={"Retry-After": str(value("QUEUE_RETRY_SECONDS"))} if status==503 else None)(scope, receive, send_body)
            finally:
                if api:
                    capture_request()
                    route = getattr(scope.get("route"), "path", None)
                    if outbound is not None:
                        obs.capture("http.server", "output", outbound.sample(response_type),
                                    fields={"status": status, "route": route})
                    params=scope.get('path_params') or {}
                    identifiers={name:str(params[key])[:128] for name,key in (('conversation_id','cid'),('turn_id','tid'),('job_id','jid'),('run_id','rid'),('asset_id','asset_id'),('material_id','ident')) if params.get(key) is not None}
                    auth_reason = scope.get('xiaobai_auth_failure')
                    if auth_reason in AUTH_DIAGNOSTICS:
                        identifiers['auth_rejection_reason'] = auth_reason
                        identifiers['error_phase'] = 'authorization'
                    sse_reason = scope.get('xiaobai_sse_rejection')
                    if isinstance(sse_reason, str) and sse_reason in ('owner','conversation','local','cluster','database'):
                        identifiers['sse_rejection_reason'] = sse_reason
                    failure = scope.get('xiaobai_http_failure')
                    if isinstance(failure, Failure):
                        identifiers.update(error_phase=failure.phase, error_code=failure.code,
                                           side_effect_state=failure.side_effect_state, retryable=failure.retryable)
                    if scope.get('xiaobai_admitted'):
                        obs.event("http.server.end", method=method, route=route, status=status,
                                  duration_ms=round((perf_counter()-clock)*1000),timing_scope="http_response",response_complete=response_complete,response_bytes=response_bytes,client_disconnected=client_disconnected,**identifiers)
                    else:
                        self.rejected[status] = self.rejected.get(status,0)+1
                        diagnostic = scope.get('xiaobai_rejection') or {}
                        category = diagnostic.get('category')
                        reason = diagnostic.get('reason')
                        if category not in ('read','resource','control','write','submit','login','register','sse'):
                            category = 'unknown'
                        if reason not in ('upload_capacity','control_reserve','request_capacity','ordinary_capacity',
                                          'rate_disabled','rate','resource_connections'):
                            reason = 'unknown'
                        # Fixed vocabulary: at most 9 categories x 8 reasons, never URL/account labels.
                        label = category + '.' + reason
                        self.rejection_reasons[label] = self.rejection_reasons.get(label,0)+1
                        if perf_counter()-self.rejected_at >= value('API_REJECTION_LOG_SECONDS'):
                            obs.event('http.admission.rejected',status_counts=dict(self.rejected),
                                      rejection_counts=dict(self.rejection_reasons),
                                      window_seconds=round(perf_counter()-self.rejected_at,3))
                            self.rejected.clear();self.rejection_reasons.clear();self.rejected_at=perf_counter()
