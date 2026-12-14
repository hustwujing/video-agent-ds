"""Bounded partial-search evidence; never turns failed sources into an empty success."""
from contextvars import ContextVar
from functools import wraps
from threading import Lock
import hashlib
import json
import time
import uuid

from .errors import Failure
from . import failure_diagnostics, telemetry


_current = ContextVar('discovery_diagnostics', default=None)
MAX_WARNINGS = 16
_MESSAGES = {
    'discovery_source_unavailable': '部分检索来源未能返回可用结果',
    'discovery_image_unavailable': '部分参考图片未能下载或通过校验',
    'discovery_filter_unavailable': '图片智能筛选未完成，保留原候选顺序',
    'discovery_preview_unavailable': '参考图拼图未能生成，仍可查看单张图片',
}


class _Diagnostics:
    def __init__(self):
        self.lock = Lock()
        self.records = {}
        self.count = 0

    def add(self, code, source, error):
        if code not in _MESSAGES:
            raise ValueError('Unknown discovery diagnostic code')
        # Call sites supply fixed source labels; no queries, URLs or error text.
        key = (code, str(source)[:48])
        first = False
        with self.lock:
            self.count += 1
            if key not in self.records and len(self.records) < MAX_WARNINGS:
                self.records[key] = {'count': 0, 'error_type': type(error).__name__[:64] if error else ''}
                first = True
            if key in self.records:
                self.records[key]['count'] += 1
        if first and error is not None:
            evidence = _evidence(error, code, key[1])
            with self.lock:
                self.records[key].update(evidence)

    def snapshot(self):
        with self.lock:
            return self.count, [(code, source, dict(value)) for (code, source), value in self.records.items()]


def record(code, source, error=None):
    current = _current.get()
    if current is not None:
        current.add(code, source, error)


def _evidence(error, code, source):
    reference = uuid.uuid4().hex
    result = {'reference':reference}
    try:
        context = {key:str(value)[:128] for key, value in telemetry.context.get().items()
                   if key in ('trace_id', 'conversation_id', 'job_id', 'turn_id')}
        row = {'ts':time.time(), **context, 'reference':reference, 'code':code, 'source':source,
               'exceptions':failure_diagnostics.exception_chain(error)}
        raw = (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        if len(raw) > failure_diagnostics.MAX_RECORD_BYTES:
            raise ValueError('Discovery diagnostic exceeds byte bound')
        failure_diagnostics._append(raw, name='discovery-failures.jsonl')
        result.update(evidence_saved=True, evidence_sha256=hashlib.sha256(raw).hexdigest())
    except Exception as failure:
        result.update(evidence_saved=False, evidence_error_type=type(failure).__name__)
    return result


def observe(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        existing = _current.get()
        diagnostics = existing if existing is not None else _Diagnostics()
        token = _current.set(diagnostics)
        try:
            result = fn(*args, **kwargs)
            count, records = diagnostics.snapshot()
            result['partial_result'] = bool(count)
            result['warning_count'] = count
            result['warnings'] = [dict(
                Failure(code, _MESSAGES[code], 'reference_research',
                        '可继续选择已返回的候选；需要补充时由用户决定新的检索或上传').public(),
                reference=detail.get('reference') or telemetry.context.get().get('trace_id'),
                source=source, count=detail['count']) for code, source, detail in records]
            if count:
                if result.get('status') == 'no_image_found':
                    result['status'] = 'search_incomplete'
                result['next_action_rule'] = (
                    '部分检索或筛选未完成，请明确说明缺项；不能断言不存在相关素材，也不要自动重复模型请求。'
                    + result.get('next_action_rule', ''))
            return result
        finally:
            _current.reset(token)
            if existing is None:
                count, records = diagnostics.snapshot()
                if count:
                    telemetry.event('discovery.partial_result', warning_count=count,
                                    warnings=[dict(code=c, source=s, **d) for c, s, d in records])
    return call
