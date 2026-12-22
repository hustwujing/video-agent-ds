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

from shared import db, media_planning, telemetry as obs, turns
from shared.error_diagnostics import exception_details
from shared.errors import Failure, OperationError, from_exception, exception_site, safe_reason
from shared.runtime_config import value as configured

log = logging.getLogger("xiaobai.mcp")
LIMIT = 2 * 1024 * 1024


READ_ONLY = frozenset({*media_planning.FIELDS, 'catalog_search','catalog_get','editing_presets','asset_list','workspace_list',
                       'run_get','run_list','edit_context','job_status','read_file'})


def tool_packet(request_id, value, failed=False):
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    result = {"isError": failed, "content": [{"type": "text", "text": text}]}
    return json.dumps({"jsonrpc":"2.0", "id":request_id, "result":result}, ensure_ascii=False).encode() + b"\n"


def output_failure(name, code, message):
    read = name in READ_ONLY
    return OperationError(Failure(code, message, 'result_validation',
        '缩小查询范围后再读取' if read else '先核对原操作结果，禁止重复提交',
        False, 'none' if read else 'unknown'))


def checked_packet(request_id, name, value):
    try:
        if value is None or (name == 'read_file' and (
                not isinstance(value, dict) or not {'size_bytes','next_offset'} <= value.keys())):
            raise ValueError('missing result')
        packet = tool_packet(request_id, value)
    except (TypeError, ValueError, RecursionError) as error:
        raise output_failure(name, 'tool_result_invalid', '工具回执为空、缺少字段或无法编码为 JSON') from error
    if len(packet) > LIMIT:
        raise output_failure(name, 'tool_result_too_large', '工具回执编码后超过 2 MiB 限制')
    return packet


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
                if 'session_id' in request and (not isinstance(sid, str) or not sid):
                    raise OperationError(Failure('tool_session_invalid', '会话标识无效', 'routing', '请核对原会话'))
                if (not isinstance(params, dict) or not isinstance(params.get('name'), str)
                        or not isinstance(params.get('arguments', {}), dict)):
                    raise ValueError('工具名称或参数格式无效')
                with self.server.routes_lock:
                    route = self.server.routes.get(sid) if sid else self.server.active
                if not route:
                    raise OperationError(Failure('tool_session_inactive', '当前没有活跃对话', 'routing', '请核对原会话'))
                try:
                    tools = route.for_input(request.get('input_id')) if hasattr(route, 'for_input') else route
                except ValueError as error:
                    raise OperationError(Failure('tool_input_inactive', '当前消息没有有效工具上下文', 'routing',
                                                 '请核对消息所属会话')) from error
                if sid and request.get('lease') != tools.lease:
                    raise OperationError(Failure('tool_lease_expired', '会话工具租约已失效', 'routing', '请核对原会话'))
                with tools.activity:
                    with self.server.routes_lock:
                        current = self.server.routes.get(sid) if sid else self.server.active
                    if current is not route:
                        raise OperationError(Failure('tool_session_closed', '当前会话工具已经结束', 'routing', '请核对原会话'))
                    with obs.bind(trace_id=tools.trace_id, conversation_id=tools.cid, turn_id=tools.turn,root_turn_id=tools.root_turn_id,root_queued_at=tools.root_queued_at):
                        packet = call_tool(tools, params, request_id=request["id"])
            except Exception as exc:
                failure = from_exception(exc)
                obs.event('mcp.dispatch_failed', error_code=failure.code, error_phase=failure.phase,
                          error_type=type(exc).__name__, **exception_details(exc))
                packet = tool_packet(request["id"], failure.public(), True)
            self.wfile.write(packet)
            return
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


_DIRECT = object()


def call_tool(tools, params, *, request_id=_DIRECT):
    # Reuse a trusted dispatcher/evidence context; model parameters cannot set it.
    call_id = obs.context.get().get('call_id')
    if not isinstance(call_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,160}', call_id):
        call_id = db.ident()
    with obs.bind(call_id=call_id):
        return _call_tool(tools, params, request_id)


def _call_tool(tools, params, request_id):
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
        if request_id is not _DIRECT:
            packet = checked_packet(request_id, name, value)
    except Exception as error:
        failure = from_exception(error)
        if failure.code=='execution_failed' and not isinstance(error, OperationError):
            failure=(Failure('tool_read_unavailable','本次信息暂未读取完成','tool_read',
                             '系统会有限重试；仍未完成时保留排查编号并稍后继续',True)
                     if name in READ_ONLY else
                     Failure('tool_outcome_unknown','本次操作结果正在核对','reconciliation',
                             '不要重复提交；保留排查编号查询原操作结果',False,'unknown'))
        if isinstance(error, TimeoutError) and name not in READ_ONLY:
            failure = Failure('tool_timeout_unknown', '工具执行超时，操作结果尚未确认', 'reconciliation',
                              '请核对原任务，禁止重复提交', False, 'unknown')
        if failure.side_effect_state == 'unknown' and hasattr(tools, 'unsafe_tools'):
            tools.unsafe_tools.setdefault(name, failure)
        obs.capture("mcp", "output", {"error": failure.public()})
        obs.event("mcp.end",operation=name,result_count=0,error_code=failure.code,error_phase=failure.phase,**selectors,
                  outcome='unknown' if failure.side_effect_state == 'unknown' else 'failed',
                  side_effect_state=failure.side_effect_state,
                  reason=safe_reason(failure.message),
                  error_type=type(error).__name__, error_site=exception_site(error),
                  retryable=failure.retryable, **exception_details(error),
                  duration_ms=round((perf_counter() - clock) * 1000))
        # Freeze the reference before leaving the worker's trace context.
        result = failure.public()
        if request_id is not _DIRECT:
            return tool_packet(request_id, result, True)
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
    return value if request_id is _DIRECT else packet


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


def bridge_reply(address, request, line):
    sent = False
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(configured('DSH_TOOL_TIMEOUT_SECONDS')+10)
            client.connect(address)
            sent = True
            client.sendall(line)
            with client.makefile("rb") as stream:
                raw = stream.readline(LIMIT)
        if not raw.endswith(b"\n"):
            raise EOFError()
        reply = json.loads(raw)
        if not isinstance(reply, dict) or reply.get('jsonrpc') != '2.0':
            raise ValueError()
        if 'id' not in reply or type(reply['id']) is not type(request['id']) or reply['id'] != request['id']:
            code, message = 'tool_reply_mismatch', '工具回执编号与原调用不一致'
        elif ('result' in reply) == ('error' in reply):
            raise ValueError()
        else:
            if request['method'] == 'tools/call' and 'result' in reply:
                result = reply['result']
                content = result['content']
                if (type(result['isError']) is not bool or not isinstance(content, list) or len(content) != 1
                        or content[0]['type'] != 'text' or not isinstance(content[0]['text'], str)
                        or json.loads(content[0]['text']) is None):
                    raise ValueError()
            return raw
    except TimeoutError:
        code, message = 'tool_bridge_timeout', '工具连接或等待回执超时'
    except EOFError:
        code, message = 'tool_bridge_closed', '未收到完整的工具回执'
    except OSError:
        code, message = 'tool_bridge_connection_failed', '工具连接异常'
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        code, message = 'tool_reply_invalid', '工具回执格式或内容无效'
    failure = Failure(code, message, 'tool_bridge', '请核对原操作结果，不要重复提交' if sent else '工具未发送，请检查连接',
                      False, 'unknown' if sent else 'none')
    if request.get('method') == 'tools/call':
        return tool_packet(request['id'], failure.public(), True)
    return json.dumps({'jsonrpc':'2.0', 'id':request['id'], 'error':{'code':-32603, 'message':message}}).encode()+b'\n'


def stdio(address):
    while line := sys.stdin.buffer.readline(LIMIT):
        if not line.endswith(b'\n'):
            raise ValueError('MCP request missing delimiter or exceeding byte limit')
        request = json.loads(line)
        if "id" not in request:
            continue
        sys.stdout.buffer.write(bridge_reply(address, request, line))
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    stdio(sys.argv[1])
