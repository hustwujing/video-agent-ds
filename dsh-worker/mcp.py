"""A private socket bridges the trusted Python tool dispatcher to DSH's MCP stdio child."""
from contextlib import contextmanager
import json
import logging
import re
import socket
import socketserver
import sys
from threading import Thread, RLock
from time import perf_counter

from shared import db, telemetry as obs, turns
from shared.error_diagnostics import exception_details
from shared.errors import Failure, OperationError, from_exception, exception_site, safe_reason
from shared.runtime_config import value as configured

log = logging.getLogger("xiaobai.mcp")
LIMIT = 2 * 1024 * 1024


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        from tools import SCHEMAS

        self.request.settimeout(configured('DSH_TOOL_TIMEOUT_SECONDS'))
        request = json.loads(self.rfile.readline(LIMIT))
        if "id" not in request:
            return
        method = request["method"]
        params = request.get("params", {})
        error = None
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                      "serverInfo": {"name": "xiaobai", "version": "1.0"},
                      "capabilities": {"tools": {}}}
        elif method == "tools/list":
            result = {"tools": SCHEMAS}
        elif method == "tools/call":
            try:
                sid = request.get('session_id')
                with self.server.routes_lock:
                    route = self.server.routes.get(sid) if sid else self.server.active
                if not route:
                    raise ValueError("当前没有活跃对话")
                tools = route.for_input(request.get('input_id')) if hasattr(route, 'for_input') else route
                if sid and request.get('lease') != tools.lease:
                    raise ValueError('会话工具租约已失效')
                with tools.activity:
                    with self.server.routes_lock:
                        current = self.server.routes.get(sid) if sid else self.server.active
                    if current is not route:
                        raise ValueError("当前会话工具已经结束")
                    with obs.bind(trace_id=tools.trace_id, conversation_id=tools.cid, turn_id=tools.turn,root_turn_id=tools.root_turn_id,root_queued_at=tools.root_queued_at):
                        value = call_tool(tools, params)
            except Exception as exc:
                failure = from_exception(exc)
                result = {"isError": True, "content": [{"type": "text", "text": obs.packed(failure.public())}]}
            else:
                tool_error = isinstance(value, dict) and "__mcp_error__" in value
                text = json.dumps(value["__mcp_error__"] if tool_error else value, ensure_ascii=False)
                if len(text.encode()) > LIMIT - 4096:
                    failure = Failure("tool_result_too_large", "工具返回的结果超过大小限制", "result_validation",
                                      "缩小查询范围后重试")
                    obs.event("mcp.result_rejected", trace_id=tools.trace_id, error_code=failure.code)
                    text = json.dumps(failure.public(tools.trace_id), ensure_ascii=False)
                    tool_error = True
                result = {"isError": tool_error, "content": [{"type": "text", "text": text}]}
        elif method in {"resources/list", "resources/templates/list", "prompts/list"}:
            result = {method.split("/")[0] if method != "resources/templates/list" else "resourceTemplates": []}
        elif method == "ping":
            result = {}
        else:
            error = {"code": -32601, "message": "Unsupported method"}
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if error:
            reply["error"] = error
        else:
            reply["result"] = result
        self.wfile.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")


def call_tool(tools, params):
    # Reuse a trusted dispatcher/evidence context; model parameters cannot set it.
    call_id = obs.context.get().get('call_id')
    if not isinstance(call_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,160}', call_id):
        call_id = db.ident()
    with obs.bind(call_id=call_id):
        return _call_tool(tools, params)


def _call_tool(tools, params):
    from tools import TOOL_STAGES

    name = params["name"]
    clock = perf_counter()
    arguments=params.get('arguments') or {}
    if not isinstance(arguments,dict):arguments={}
    selectors={f'target_{key}':value for key,value in arguments.items() if key in {'job_id','run_id','approval_id','asset_id'} and isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',value)}
    obs.event("mcp.start",operation=name,outcome='started',**selectors)
    obs.capture("mcp", "input", params, fields={"operation": name})
    try:
        value = tools.call(name, params.get("arguments", {}))
    except Exception as error:
        failure = from_exception(error)
        if failure.code=='execution_failed' and not isinstance(error, OperationError):
            read_only={'catalog_search','catalog_get','editing_presets','asset_list','workspace_list','run_get','run_list','edit_context','job_status'}
            failure=(Failure('tool_read_unavailable','本次信息暂未读取完成','tool_read',
                             '系统会有限重试；仍未完成时保留排查编号并稍后继续',True)
                     if name in read_only else
                     Failure('tool_outcome_unknown','本次操作结果正在核对','reconciliation',
                             '不要重复提交；保留排查编号查询原操作结果',False,'unknown'))
        obs.capture("mcp", "output", {"detail": str(error), "error": failure.public()})
        obs.event("mcp.end",operation=name,result_count=0,error_code=failure.code,error_phase=failure.phase,**selectors,
                  outcome='unknown' if failure.side_effect_state == 'unknown' else 'failed',
                  side_effect_state=failure.side_effect_state,
                  reason=safe_reason(failure.message),
                  error_type=type(error).__name__, error_site=exception_site(error),
                  retryable=failure.retryable, **exception_details(error),
                  duration_ms=round((perf_counter() - clock) * 1000))
        # Freeze the reference before leaving the worker's trace context.
        result = failure.public()
        return {"__mcp_error__": result}
    finally:
        if name in TOOL_STAGES:
            try:
                with db.tx() as cur:
                    turns.assert_running(cur, tools.cid, tools.turn, tools.lease)
                    db.event(cur, tools.cid, "turn.progress", {"status": "working", "stage": "working"}, tools.turn)
            except Exception as error:
                failure = from_exception(error)
                obs.event("mcp.progress_failed", operation=name, error_type=type(error).__name__,
                          error_code=failure.code, error_phase='progress', **exception_details(error),
                          reason=safe_reason(failure.message), result_count=0)
    if name == "read_file":
        obs.capture("mcp", "output", {"size_bytes": value["size_bytes"], "next_offset": value["next_offset"]},
                    fields={"operation": name})
    else:
        obs.capture("mcp", "output", value, fields={"operation": name})
    obs.event("mcp.end",operation=name,outcome='completed',
              duration_ms=round((perf_counter()-clock)*1000),**selectors)
    return value


class Bridge(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    active = None

    def __init__(self, *args, **kwargs):
        self.routes = {}
        self.routes_lock = RLock()
        super().__init__(*args, **kwargs)

    @contextmanager
    def use(self, tools):
        sid = tools.conversation['session_id']
        with self.routes_lock:
            if sid in self.routes:
                raise RuntimeError('Session already attached to tool bridge')
            self.routes[sid] = tools
            self.active = tools if len(self.routes) == 1 else None
        try:
            yield tools
        finally:
            with self.routes_lock:
                if self.routes.get(sid) is tools:
                    self.routes.pop(sid)
                self.active = next(iter(self.routes.values())) if len(self.routes) == 1 else None
            with tools.input_lock if hasattr(tools, 'input_lock') else self.routes_lock:
                contexts = list(tools.inputs.values()) if hasattr(tools, 'inputs') else [tools]
            for context in contexts:
                with context.activity:
                    pass

    def __enter__(self):
        self.thread = Thread(target=self.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.shutdown()
        self.server_close()
        self.thread.join()


def stdio(address):
    for line in sys.stdin.buffer:
        request = json.loads(line)
        if "id" not in request:
            continue
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(configured('DSH_TOOL_TIMEOUT_SECONDS')+10)
            client.connect(address)
            client.sendall(line)
            reply = client.makefile("rb").readline(LIMIT * 2)
        sys.stdout.buffer.write(reply)
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    stdio(sys.argv[1])
