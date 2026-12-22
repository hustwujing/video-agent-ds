"""One host model request under the existing global director admission ledger."""
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
from .error_diagnostics import ResponseProbe, exception_details, report
import json
import logging
import os
from pathlib import Path
import re
import socket
from threading import Event, Thread
from time import monotonic
from urllib.parse import urlsplit

from . import director_model_requests as ledger
from .agent_stream import ChatStream, reported_usage
from .errors import OperationError
from .runtime_config import value
from .settings import DATA
from .storyboards import failed
from .vision import _remaining


@contextmanager
def interruptible(client, deadline, check):
    """Watch the parent's in-memory cancellation flag, with no additional SQL."""
    stopped = Event()
    response = [None]
    interrupted = []

    def watch():
        while not stopped.wait(0.1):
            try:
                if check:
                    check()
                if monotonic() >= deadline:
                    raise TimeoutError('storyboard total deadline exceeded')
            except Exception as error:
                interrupted.append(error)
                sock = client.sock
                if sock is None and response[0] is not None:
                    sock = getattr(getattr(getattr(response[0], 'fp', None), 'raw', None), '_sock', None)
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                return

    watcher = Thread(target=watch, name='storyboard-stop', daemon=True)
    watcher.start()
    try:
        try:
            yield response
        except Exception:
            if interrupted:
                raise interrupted[0] from None
            raise
        if interrupted:
            raise interrupted[0]
    finally:
        stopped.set()
        watcher.join(timeout=1)


def role_options(role):
    if role == 'storyboard':
        return 'STORYBOARD', 'storyboard', '分镜', failed
    if role == 'script_writer':
        from .scriptwriters import failed as writer_failed
        return 'SCRIPT_WRITER', 'scriptwriter', '编剧', writer_failed
    raise ValueError('Unsupported host agent role')


def settings(*, role='storyboard', model=None):
    prefix, code_prefix, label, failure = role_options(role)
    model = model if model is not None else os.getenv('XIAOBAI_' + prefix + '_MODEL', 'hy4-flash').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,120}', model):
        raise ValueError('Invalid XIAOBAI_' + prefix + '_MODEL')
    endpoint = urlsplit(os.getenv('XIAOBAI_' + prefix + '_ENDPOINT',
                                  'https://llmapi.bilibili.co/v1/chat/completions'))
    if (endpoint.scheme != 'https' or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.query or endpoint.fragment):
        raise ValueError('Host agent endpoint must be an HTTPS URL without credentials or query')
    key = os.getenv('BILIBILI_LLM_GATEWAY_API_KEY', '')
    if not key:
        path = Path(os.getenv('XIAOBAI_VISION_API_KEY_FILE', str(DATA / 'vision-api-key')))
        if path.is_file():
            with path.open() as stream:
                key = stream.read(8193).strip()
    if not key or len(key) > 8192 or '\n' in key or '\r' in key:
        raise failure(code_prefix + '_unconfigured', label + '模型凭证未配置或格式不正确')
    return model, endpoint, key


def request_payload(model, messages, *, role='storyboard'):
    """Use identical wire bytes for admission and the single actual POST."""
    return _encode_request(model, messages, role)[0]


def _encode_request(model, messages, role):
    prefix, _, _, _ = role_options(role)
    ceiling = value(prefix + '_OUTPUT_TOKENS')
    return json.dumps({'model': model, 'messages': messages, 'stream': bool(value('CHILD_MODEL_STREAM_ENABLED')),
                       'response_format': {'type': 'json_object'},
                       'max_tokens': ceiling}, ensure_ascii=False).encode(), ceiling


def complete(messages, *, request_id, configuration, check=None, observation=None, role='storyboard', progress=None):
    """Caller has reserved both task and global budgets. Never retry this call."""
    prefix, code_prefix, label, failure = role_options(role)
    model, endpoint, key = configuration
    payload, ceiling = _encode_request(model, messages, role)
    maximum = value(prefix + '_INPUT_BYTES')
    if len(payload) > maximum:
        ledger.finish(request_id, 'rejected', code_prefix + '_input_limit')
        raise failure(code_prefix + '_input_limit', f'{label}请求 {len(payload)} 字节，超过上限 {maximum}')
    duration = value(prefix + '_STEP_SECONDS')
    deadline = monotonic() + duration
    sent = False
    outcome = 'rejected'
    code = None
    response_bytes = 0
    http_status = None
    probe = ResponseProbe()
    diagnostic = {}
    try:
        if check:
            check()
        client = HTTPSConnection(endpoint.hostname, port=endpoint.port,
                                 timeout=min(duration, value('DSH_PROXY_CONNECT_SECONDS')))
        with closing(client), interruptible(client, deadline, check) as observed:
            client.connect()
            if check:
                check()
            _remaining(client, deadline)
            sent = True  # Includes partial writes: the provider may already have accepted.
            outcome = 'unknown'
            probe.phase = 'send'
            client.request('POST', endpoint.path or '/v1/chat/completions', body=payload,
                           headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                                    'X-Client-Request-Id': request_id})
            _remaining(client, deadline)
            probe.phase = 'headers'
            with client.getresponse() as response:
                observed[0] = response
                http_status = response.status
                probe.status = response.status
                try:
                    ledger.record_identity(request_id, response.getheader('X-Request-Id'))
                except Exception as identity_error:
                    report(role + '.identity_record_failed', level=logging.ERROR, model_request_id=request_id,
                           http_status=http_status, error_type=type(identity_error).__name__,
                           **exception_details(identity_error))
                    if response.status == 200:
                        raise
                if response.status != 200:
                    if response.status in {400, 401, 403, 404, 422, 429}:
                        outcome = 'rejected'
                    code = code_prefix + '_http_rejected' if outcome == 'rejected' else code_prefix + '_outcome_unknown'
                    raise failure(code, f'{label}模型请求返回 HTTP {response.status}；原请求 {request_id}',
                                 side_effect='none' if outcome == 'rejected' else 'unknown')
                probe.phase = 'read'
                chunks = bytearray()
                limit = value(prefix + '_RESPONSE_BYTES')
                content_type = (response.getheader('Content-Type') or '').split(';', 1)[0].strip().lower()
                stream = (ChatStream(maximum_event_bytes=value('CHILD_MODEL_STREAM_EVENT_BYTES'),
                    maximum_events=value('CHILD_MODEL_STREAM_EVENT_LIMIT'), maximum_output_bytes=limit)
                    if content_type == 'text/event-stream' else None)
                while True:
                    if check:
                        check()
                    _remaining(client, deadline, response)
                    chunk = response.read1(min(16384, limit - response_bytes + 1))
                    if not chunk:
                        # Cancellation may arrive during the last blocking read,
                        # before the watchdog has observed the parent's flag.
                        if check and stream is not None and stream.finish_reason is None:
                            check()
                        break
                    response_bytes += len(chunk)
                    if response_bytes > limit:
                        code = code_prefix + '_response_limit'
                        raise failure(code, f'{label}响应超过 {limit} 字节；原请求 {request_id}', side_effect='unknown')
                    if stream is not None:
                        probe.phase = 'sse_frame'
                        try:
                            stream.feed(chunk)
                        finally:
                            if stream.finish_reason is not None:
                                outcome = 'completed'
                                probe.shape.update(finish_reason=stream.finish_reason,
                                    max_output_tokens=ceiling,
                                    visible_bytes=len(stream.output), stream_events=stream.events, **stream.usage)
                        if progress and stream.output:
                            progress(len(stream.output))
                        if stream.finish_reason is not None:
                            break
                    else:
                        chunks.extend(chunk)
                if stream is not None:
                    probe.phase = 'sse_terminal'
                    if stream.finish_reason in {'length', 'content_filter'}:
                        code = code_prefix + '_output_incomplete'
                        raise failure(code, f'{label}模型已结束但方案不完整：finish_reason={stream.finish_reason}；原请求 {request_id}',
                                     side_effect='completed')
                    return stream.answer()
                result = probe.require(probe.decode(chunks), dict, 'root')
                choices = probe.require(result.get('choices'), list, 'choices')
                probe.phase = 'first_choice'
                choice = probe.require(choices[0], dict, 'choice')
                probe.phase = 'finish_reason'
                reason = choice.get('finish_reason')
                if reason not in {'stop', 'length', 'content_filter'}:
                    raise ValueError('missing terminal finish_reason')
                outcome = 'completed'
                probe.shape.update(finish_reason=reason, max_output_tokens=ceiling,
                                   **reported_usage(result.get('usage')))
                if reason != 'stop':
                    code = code_prefix + '_output_incomplete'
                    raise failure(code, f'{label}模型已结束但方案不完整：finish_reason={reason}；原请求 {request_id}',
                                 side_effect='completed')
                message = probe.require(choice.get('message'), dict, 'message')
                probe.phase = 'content'
                answer = probe.require(message.get('content'), str, 'content')
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError('empty model content')
                return answer
    except OperationError as error:
        diagnostic = probe.snapshot(error)
        code = code or error.failure.code
        raise
    except Exception as error:
        diagnostic = probe.snapshot(error)
        from .errors import Cancelled
        from .db import LeaseLost
        if outcome == 'completed' and isinstance(error, ValueError) and probe.phase in {
                'message', 'content', 'sse_frame', 'sse_terminal'}:
            code = code_prefix + '_output_incomplete'
            reason = {'message': '缺少有效的 message 对象', 'content': 'content 为空或不是文本',
                      'sse_frame': '流式结束帧内容无效', 'sse_terminal': '流式响应没有可见正文'}[probe.phase]
            raise failure(code, f'{label}模型已结束，但{reason}；原请求 {request_id}',
                          side_effect='completed') from error
        code = code_prefix + '_outcome_unknown' if sent and outcome != 'completed' else code_prefix + '_request_failed'
        report(role + '.request_failed', level=logging.ERROR, model_request_id=request_id, error_code=code,
                  diagnostic=diagnostic, error_phase='model_request', reason='model_transport_'+type(error).__name__,
                  side_effect_state='none' if outcome == 'rejected' else outcome,
                  model_completed=outcome == 'completed',
                  error_type=type(error).__name__, model=model, request_bytes=len(payload),
                  response_bytes=response_bytes, timeout_seconds=duration, request_sent=sent)
        if isinstance(error, (Cancelled, LeaseLost)):
            raise
        raise failure(code, f'{label}模型请求未完成：{type(error).__name__}；原请求 {request_id}，'
                          f'请求 {len(payload)} 字节、已接收 {response_bytes} 字节、期限 {duration} 秒',
                     side_effect='unknown' if outcome == 'unknown' else outcome if outcome == 'completed' else 'none') from error
    finally:
        if observation is not None:
            observation.update(side_effect_state='none' if outcome == 'rejected' else outcome,
                               request_sent=sent, http_status=http_status, response_bytes=response_bytes,
                               request_bytes=len(payload))
        try:
            ledger.finish(request_id, outcome, code)
        except Exception as settlement_error:
            report(role + '.settlement_failed', level=logging.ERROR, model_request_id=request_id,
                   status=outcome, error_code=code, error_type=type(settlement_error).__name__,
                   **exception_details(settlement_error))
            if not code:
                raise failure(code_prefix + '_settlement_failed',
                              f'{label}模型已结束，但请求账本更新失败；请核对原请求 {request_id}',
                              side_effect='completed') from settlement_error
        report(role + '.request_result', level=logging.ERROR if code else logging.INFO,
                  model_request_id=request_id, model=model, status=outcome,
                  error_phase='model_request' if code else None,
                  reason='model_request_'+outcome if code else None,
                  side_effect_state='none' if outcome == 'rejected' else outcome,
                  model_completed=outcome == 'completed', request_sent=sent,
                  diagnostic=diagnostic or None, error_code=code, http_status=http_status, request_bytes=len(payload), response_bytes=response_bytes,
                  elapsed_ms=round((monotonic() - (deadline - duration)) * 1000))
