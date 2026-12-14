"""Bounded private sync failure details; INFO logs retain a stable reference."""
import hashlib
import json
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
        chain = failure_diagnostics.exception_chain(error)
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
