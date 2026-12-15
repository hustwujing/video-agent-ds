"""Bounded native failure evidence available without enabling model captures."""
import hashlib
import json
import re
import time

from . import failure_diagnostics, telemetry as obs
from .errors import safe_reason


def record(reason, *, input_id):
    reason = reason if isinstance(reason, dict) else {}
    error = reason.get('error')
    error = error if isinstance(error, dict) else {}
    kind = reason.get('kind')
    code = error.get('code')
    kind = kind if isinstance(kind, str) and re.fullmatch(r'[a-z_]{1,48}', kind) else 'unclassified'
    code = code if isinstance(code, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,63}', code) else 'unclassified'
    context = {key: val[:128] for key, val in obs.context.get().items()
               if key in ('trace_id', 'conversation_id', 'turn_id') and isinstance(val, str)}
    if isinstance(input_id, str) and re.fullmatch(r'[0-9a-f]{32}', input_id):
        context['turn_id'] = input_id
    summary = {**context, 'error_code': 'dsh_execution_failed', 'native_reason': kind, 'native_error_code': code}
    try:
        # Select scalar error metadata only. Never serialize native events,
        # model response bodies, tool arguments, stacks or additional fields.
        row = {'ts': time.time(), **summary, 'native_message': safe_reason(error.get('message'))}
        raw = (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        if len(raw) > failure_diagnostics.MAX_RECORD_BYTES:
            raise ValueError('Director diagnostic exceeds byte bound')
        failure_diagnostics._append(raw, name='director-failures.jsonl')
        summary.update(evidence_saved=True, evidence_sha256=hashlib.sha256(raw).hexdigest())
    except Exception as failure:
        summary.update(evidence_saved=False, evidence_error_type=type(failure).__name__)
    obs.event('director.native_failure', **summary)
