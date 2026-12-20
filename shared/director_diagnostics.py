"""Bounded native failure evidence available without enabling model captures."""
import hashlib
import json
import re
import time

from . import failure_diagnostics, telemetry as obs
from .errors import safe_reason


def record_upstream(raw, *, status, request_id, provider_id, capture_state):
    """Retain selected error metadata; return safe detail only to the native SDK."""
    selected = {}
    try:
        value = json.loads(raw) if capture_state == 'complete' else None
        error = value.get('error') if isinstance(value, dict) else None
        if isinstance(error, dict) and isinstance(error.get('message'), str):
            selected['message'] = obs.scrub(error['message'][:4096])
            for key in ('type', 'code'):
                item = error.get(key)
                if isinstance(item, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,63}', item):
                    selected[key] = item
            selected.setdefault('type', 'invalid_request_error')
    except (ValueError, UnicodeError, RecursionError):
        pass
    context = {key: val[:128] for key, val in obs.context.get().items()
               if key in ('trace_id', 'conversation_id', 'turn_id') and isinstance(val, str)}
    provider_id = provider_id if isinstance(provider_id, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', provider_id) else None
    summary = {**context, 'model_request_id': request_id, 'provider_request_id': provider_id,
               'http_status': status, 'capture_state': capture_state, 'captured_bytes': len(raw),
               'captured_sha256': hashlib.sha256(raw).hexdigest(),
               'provider_error_type': selected.get('type'), 'provider_error_code': selected.get('code')}
    try:
        row = {'ts': time.time(), 'phase': 'provider_http', **summary,
               'provider_message': safe_reason(selected.get('message'))}
        encoded = (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        if len(encoded) > failure_diagnostics.MAX_RECORD_BYTES:
            raise ValueError('Director HTTP diagnostic exceeds byte bound')
        failure_diagnostics._append(encoded, name='director-failures.jsonl')
        summary.update(evidence_saved=True, evidence_sha256=hashlib.sha256(encoded).hexdigest())
    except Exception as error:
        summary.update(evidence_saved=False, evidence_error_type=type(error).__name__)
    obs.event('director.upstream_failure', **summary)
    return selected or None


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
    summary = {**context, 'error_code': 'dsh_execution_failed', 'error_phase': 'execution',
               'native_reason': kind, 'native_error_code': code, 'reason': code, 'retryable': False,
               'side_effect_state': 'unknown'}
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
    obs.event('director.native_failure', result_count=int(summary['evidence_saved']), **summary)
