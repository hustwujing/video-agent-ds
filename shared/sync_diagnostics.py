"""Bounded private sync failure details; INFO logs retain a stable reference."""
import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from . import failure_diagnostics, telemetry as obs


class SyncFailure(RuntimeError):
    def __init__(self, code, phase, message, **details):
        super().__init__(message)
        self.code, self.phase, self.details = code, phase, details


def record(error, *, phase, node, service, trace_id=None):
    reference = trace_id or uuid.uuid4().hex
    code = error.code if isinstance(error, SyncFailure) else 'material_sync_failed'
    phase = error.phase if isinstance(error, SyncFailure) else phase
    summary = {'trace_id':reference, 'node':node, 'sync_service':service,
               'phase':phase, 'error_code':code, 'error_type':type(error).__name__}
    try:
        chain, seen, current = [], set(), error
        while current is not None and id(current) not in seen and len(chain) < 3:
            seen.add(id(current))
            # No source lines, locals, exception arguments or SQL/request bodies.
            frames, tb, walked = [], current.__traceback__, 0
            while tb is not None and walked < 64:
                frames.append({'file':Path(tb.tb_frame.f_code.co_filename).name[:120],
                               'function':tb.tb_frame.f_code.co_name[:120], 'line':tb.tb_lineno})
                frames = frames[-8:]
                tb = tb.tb_next
                walked += 1
            message = re.sub(r'''(?i)\b(?:password|secret|api[_-]?key|authorization|cookie|token|credential|access[_-]?key|signature)["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)''',
                             '[REDACTED]', str(current)[:8192])
            message = obs.scrub(message)
            message = re.sub(r'(?:https?|mysql|postgres(?:ql)?|redis)://\S+', '[URL omitted]', message)
            message = re.sub(r'(?i)\b(?:token|credential|access[_-]?key|signature)\s*[:=]\s*[^\s,]+',
                             '[REDACTED]', message)
            chain.append({'type':type(current).__name__[:120],
                          'message':failure_diagnostics._text(message, 2048), 'frames':frames,
                          'stack_truncated':tb is not None})
            current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        details = {}
        if isinstance(error, SyncFailure):
            for key in ('current_revision', 'applied_revision'):
                if type(error.details.get(key)) is int:details[key] = error.details[key]
        row = {'ts':time.time(), **summary, **details, 'exceptions':chain}
        raw = (json.dumps(row,ensure_ascii=False,separators=(',',':')) + '\n').encode()
        if len(raw) > failure_diagnostics.MAX_RECORD_BYTES:raise ValueError('Sync diagnostic record exceeds bound')
        failure_diagnostics._append(raw, name='material-sync-failures.jsonl')
        summary.update(evidence_saved=True, evidence_sha256=hashlib.sha256(raw).hexdigest(), **details)
    except Exception as capture_error:
        summary.update(evidence_saved=False, evidence_error_type=type(capture_error).__name__)
    return summary
