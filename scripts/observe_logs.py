"""Bounded, read-only summaries of complete structured log records.

An error signal describes one attempt, not the authoritative task outcome.
Callers own bounded file reads and persist their cursor only after success.
"""

from collections import Counter
import json
import math
import re

from shared.telemetry import scrub

MAX_CHUNK_BYTES = 256 * 1024
MAX_SAMPLES = 20
MAX_LABELS = 128
LABEL = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
ERROR_WORDS = ('error', 'fail', 'timeout', 'deadlock', 'retry', 'reject')
FAILED_STATES = ('failed', 'error', 'interrupted', 'timed_out')
OBSERVED_STATES = FAILED_STATES + ('unknown', 'accepted', 'started', 'running',
                                  'completed', 'cancelled', 'pending')
SAMPLE_LABELS = ('event', 'operation', 'code', 'phase', 'error_code',
                 'error_phase', 'error_type', 'side_effect_state', 'trace_id',
                 'conversation_id', 'turn_id', 'job_id')


class ObservationError(ValueError):
    pass


def complete_prefix(raw):
    """Retain a trailing partial record for the next read; never stall silently."""
    if not isinstance(raw, bytes) or len(raw) > MAX_CHUNK_BYTES:
        raise ObservationError('log_chunk_limit')
    end = raw.rfind(b'\n') + 1
    if not end and len(raw) == MAX_CHUNK_BYTES:
        raise ObservationError('log_record_exceeds_chunk_limit')
    return raw[:end]


def _label(value):
    if not isinstance(value, str):
        return '_invalid'
    clean = scrub(value)
    return clean if LABEL.fullmatch(clean) else '_invalid'


def _integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,10}', value):
        return int(value)
    return None


def error_signals(row):
    signals = []
    for field in ('error_code', 'error_type'):
        if row.get(field) not in (None, '', False):
            signals.append(field)
    for field in ('status', 'outcome'):
        if row.get(field) in FAILED_STATES:
            signals.append('failed_' + field)
        elif row.get(field) == 'unknown':
            signals.append('unknown_' + field)
    levelno = _integer(row.get('levelno'))
    if (any(isinstance(row.get(field), str)
            and row[field].upper() in ('ERROR', 'CRITICAL', 'FATAL')
            for field in ('level', 'levelname', 'severity'))
            or (levelno is not None and 40 <= levelno <= 50)):
        signals.append('error_severity')
    status = _integer(row.get('status'))
    if status is not None and 400 <= status <= 599:
        signals.append('http_status')
    for field in ('returncode', 'exit_code'):
        code = _integer(row.get(field))
        if code is not None and code != 0:
            signals.append(field)
    if (row.get('ok') is False or row.get('success') is False
            or row.get('isError') is True or row.get('is_error') is True):
        signals.append('explicit_failure')
    if row.get('response_complete') is False:
        signals.append('incomplete_response')
    event = row.get('event')
    if isinstance(event, str) and any(word in event.lower() for word in ERROR_WORDS):
        signals.append('event_name')
    return signals


def _increment(counter, label):
    # The overflow bucket is reserved, so cardinality stays <= MAX_LABELS + 1.
    if label not in counter and len(counter) >= MAX_LABELS:
        label = '_other'
    counter[label] += 1


def _sample(row, signals):
    sample = {key: _label(row[key]) for key in SAMPLE_LABELS if key in row}
    if row.get('outcome') in OBSERVED_STATES:
        sample['outcome'] = row['outcome']
    for key in ('ts', 'duration_ms', 'status', 'returncode', 'exit_code'):
        value = row.get(key)
        if type(value) is int and -(2**63) <= value < 2**63:
            sample[key] = value
        elif type(value) is float and math.isfinite(value):
            sample[key] = value
        elif key == 'status' and isinstance(value, str):
            sample[key] = _label(value)
    sample['signals'] = signals
    return sample


def summarize_log_chunk(raw):
    if complete_prefix(raw) != raw:
        raise ObservationError('incomplete_log_chunk')
    events, errors, codes = Counter(), Counter(), Counter()
    samples, tracebacks, malformed = [], 0, 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            malformed += 1
            tracebacks += int(b'Traceback' in line)
            continue
        if not isinstance(row, dict) or not isinstance(row.get('event'), str) or not row['event']:
            malformed += 1
            continue
        name = _label(row['event'])
        _increment(events, name)
        if name == 'http.server.end':
            status = _integer(row.get('status'))
            _increment(codes, str(status) if status is not None and 100 <= status <= 599 else '_invalid')
        signals = error_signals(row)
        if signals:
            _increment(errors, name)
            if len(samples) < MAX_SAMPLES:
                samples.append(_sample(row, signals))
    return {'events': dict(events), 'errors': dict(errors), 'http_status': dict(codes),
            'tracebacks': tracebacks, 'malformed_lines': malformed, 'samples': samples}
