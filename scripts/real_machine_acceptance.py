"""Independent process-evidence gate for every cataloged real-machine case.

Business completion is necessary but insufficient. Suites emit one bounded
acceptance record per selector; absent or incomplete evidence remains reviewable,
never silently converted into a release pass by a successful exit code.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re

from shared.errors import safe_reason
from shared.error_diagnostics import observed_boundary
from shared.sandbox_issues import runner_failure, safe_failure
from scripts import corrupt_video_evidence, message_rejections, v4_live_denials


HASH = re.compile(r'[0-9a-f]{64}')
MAX_RECORD_BYTES = 128 * 1024
REVIEW_REQUIRED_EXIT = 3
REQUIRED_CHECKS = ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved')


def evidence_record(selector, output):
    found = []
    for line in output.splitlines():
        if len(line.encode('utf-8')) > MAX_RECORD_BYTES:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict) and record.get('case') == selector and 'acceptance' in record:
            found.append(record['acceptance'])
    # A later success cannot erase an earlier audit or conflicting report.
    if len(found) != 1:
        return None
    return found[0]


def _sources(part):
    sources = part.get('sources')
    if not isinstance(sources, list) or not 1 <= len(sources) <= 32:
        return False
    for source in sources:
        if not isinstance(source, dict) or source.get('complete') is not True:
            return False
        if not HASH.fullmatch(str(source.get('sha256', ''))):
            return False
        if source.get('kind') not in ('journal', 'process_output', 'sql_receipts', 'sandbox_events', 'browser_events'):
            return False
        if type(source.get('records')) is not int or source['records'] < 0:
            return False
        if not isinstance(source.get('scope'), str) or not source['scope'].strip():
            return False
    return True


def evaluate(case, evidence):
    issues, missing = [], []
    if not isinstance(evidence, dict) or type(evidence.get('schema_version')) is not int or evidence['schema_version'] != 1:
        return {'status': 'needs_review', 'reasons': ['missing_process_and_tool_evidence']}
    policy = case.get('acceptance_policy')
    if not isinstance(policy, dict) or type(policy.get('schema_version')) is not int or policy['schema_version'] != 1:
        return {'status': 'needs_review', 'reasons': ['missing_catalog_acceptance_policy']}
    logs = evidence.get('process_logs')
    if not isinstance(logs, dict) or logs.get('complete') is not True or not _sources(logs):
        missing.append('incomplete_process_logs')
    if isinstance(logs, dict):
        coverage = logs.get('phases')
        phases = policy.get('log_phases')
        if (not isinstance(coverage, list) or not all(isinstance(p, str) for p in coverage)
                or not isinstance(phases, list) or not phases or not all(isinstance(p, str) for p in phases)
                or not set(phases) <= set(coverage)):
            missing.append('missing_process_phase_coverage')
        errors = logs.get('errors')
        if not isinstance(errors, list) or len(errors) > 100:
            missing.append('missing_or_unbounded_error_observations')
        else:
            rules = policy.get('expected_errors')
            if (not isinstance(rules, list) or len(rules) > 100 or any(
                    not isinstance(rule, dict) or not isinstance(rule.get('code'), str)
                    or not isinstance(rule.get('phase'), str) or type(rule.get('max_count')) is not int
                    or rule['max_count'] < 1 for rule in rules)):
                missing.append('invalid_expected_error_policy')
                rules = []
            counts = {}
            for error in errors:
                if not isinstance(error, dict):
                    missing.append('invalid_error_observation')
                    continue
                rule = next((rule for rule in rules if error.get('code') == rule['code']
                             and error.get('phase') == rule['phase'] and (not error.get('injection_point') or rule.get('injection_point')==error['injection_point'])), None)
                if rule is None:
                    issues.append('unexpected_process_error')
                    continue
                count = error.get('count')
                identity = (rule['code'], rule['phase'], error.get('injection_point'))
                if type(count) is not int or count < 1:
                    missing.append('invalid_error_count')
                else:
                    counts[identity] = counts.get(identity, 0) + count
                    if counts[identity] > rule['max_count']:
                        issues.append('expected_error_count_exceeded')
                if not error.get('reason') or not isinstance(error.get('data'), dict) or not error['data']:
                    missing.append('expected_error_missing_reason_or_data')
                if error.get('recovery_asserted') is not True:
                    missing.append('expected_error_recovery_not_asserted')
    routing = evidence.get('tool_routing')
    if not isinstance(routing, dict) or routing.get('complete') is not True or not _sources(routing):
        missing.append('incomplete_tool_path_evidence')
    elif routing.get('mode') == 'not_applicable':
        if (type(routing.get('agent_calls')) is not int or routing['agent_calls'] != 0
                or not isinstance(routing.get('reason'), str) or not routing['reason'].strip()
                or routing.get('absence_asserted') is not True):
            missing.append('tool_path_not_applicable_without_evidence')
        if policy.get('agent_required'):
            issues.append('required_agent_was_not_exercised')
    elif routing.get('mode') in ('agent', 'direct_tools'):
        if routing.get('mode') == 'direct_tools' and policy.get('agent_required'):
            issues.append('required_agent_was_not_exercised')
        calls = routing.get('calls')
        if not isinstance(calls, list) or not 1 <= len(calls) <= 512:
            missing.append('missing_or_unbounded_tool_calls')
        else:
            ids = [call.get('id') for call in calls if isinstance(call, dict)]
            if len(ids) != len(calls) or any(not isinstance(key, str) or not key for key in ids) or len(set(ids)) != len(ids):
                missing.append('tool_call_identities_not_unique')
            if any(not isinstance(call, dict) or not isinstance(call.get('name'), str) or not call['name'].strip() or call.get('outcome') not in
                   ('completed', 'rejected', 'failed', 'unknown', 'cancelled') for call in calls):
                missing.append('tool_call_outcome_missing')
        checks = routing.get('checks')
        if not isinstance(checks, dict):
            missing.append('missing_tool_path_assertions')
        else:
            for name in REQUIRED_CHECKS:
                check = checks.get(name)
                if not isinstance(check, dict) or not isinstance(check.get('evidence'), str) or not check['evidence'].strip():
                    missing.append('unsubstantiated_' + name)
                elif check.get('passed') is False:
                    issues.append(name)
                elif check.get('passed') is not True:
                    missing.append('unasserted_' + name)
    else:
        missing.append('tool_path_applicability_unknown')
    return {'status': 'failed' if issues else 'needs_review' if missing else 'passed',
            'reasons': sorted(set(issues + missing))}

# Collection is deliberately independent of suite verdicts. No final PASS line
# substitutes for logs, identities, receipts, or a tool-path assertion.
IDENTITY_FIELDS = ('conversation_id', 'turn_id', 'origin_turn_id', 'job_id', 'request_key', 'execution_id',
                   'execution_revision', 'trace_id', 'request_id', 'call_id', 'gate_id', 'approval_id', 'task_id', 'model_request_id', 'provider_task_id', 'provider_job_id', 'provider_node_id', 'run_id')
SAFE_ID = re.compile(r'[A-Za-z0-9_.:/-]{1,160}')
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_OBSERVATIONS = 4096


def _identifier(value):
    return value if isinstance(value, str) and SAFE_ID.fullmatch(value) else None


def _identities(record):
    if not isinstance(record, dict): return {}
    return {key: str(record[key]) for key in IDENTITY_FIELDS
            if key in record and record[key] is not None and _identifier(str(record[key]))}



ADMISSION_CATEGORIES = frozenset({'read','resource','control','write','submit','login','register','sse'})
ADMISSION_REASONS = frozenset({'upload_capacity','control_reserve','request_capacity','ordinary_capacity',
                              'rate_disabled','rate','resource_connections'})
ADMISSION_METRICS = tuple('rejection_'+category+'_'+reason for category in sorted(ADMISSION_CATEGORIES)
                          for reason in sorted(ADMISSION_REASONS))


def _admission_event(record):
    """Normalize only the existing bounded HTTP capacity aggregation contract."""
    if not isinstance(record,dict) or record.get('event')!='http.admission.rejected':return record
    statuses,reasons=record.get('status_counts'),record.get('rejection_counts')
    duration=record.get('window_seconds')
    if (not isinstance(statuses,dict) or not 1<=len(statuses)<=2 or set(statuses)-{'429','503'} or
        not isinstance(reasons,dict) or not 1<=len(reasons)<=56 or
        type(duration) not in (int,float) or not 0<duration<=3600):return record
    if any(type(value) is not int or not 0<value<=2**63-1 for value in [*statuses.values(),*reasons.values()]):return record
    labels=[]
    for label in reasons:
        if not isinstance(label,str) or label.count('.')!=1:return record
        category,reason=label.split('.')
        if category not in ADMISSION_CATEGORIES or reason not in ADMISSION_REASONS:return record
        labels.append((label,'rejection_'+category+'_'+reason))
    total=sum(statuses.values())
    if total!=sum(reasons.values()) or total>2**63-1:return record
    normalized={**record,'error_code':'http_admission_rejected','error_phase':'admission',
        'reason':'bounded_http_admission_backpressure','injection_point':'http_admission_backpressure',
        'rejected_total':total,'rejected_429':statuses.get('429',0),'rejected_503':statuses.get('503',0),
        'window_ms':round(duration*1000),**{metric:reasons[label] for label,metric in labels}}
    if len(statuses)==1:normalized['http_status']=int(next(iter(statuses)))
    return normalized


class ProcessCollector:
    """Hash exact bytes; retain only bounded, public lifecycle observations.

    Suites may reference the resulting source_id, never supply their own hash.
    Unknown output is hashed but not persisted as content. A malformed/oversized
    structured line or exhausted budget makes coverage incomplete.
    """
    def __init__(self, *, observation_limit=MAX_OBSERVATIONS):
        if type(observation_limit) is not int or not 1 <= observation_limit <= 16384:
            raise ValueError('Observation budget must be 1..16384')
        self.observation_limit = observation_limit
        self.sources = {}
        self.observations = []
        self.claims = {}
        self.missing = set()
        self._queue_pairs = {}

    def add_source(self, source_id, kind='process_output', **cursor):
        if len(self.sources) >= 32:
            raise ValueError('At most 32 process evidence sources are allowed')
        self.sources[source_id] = {'kind': kind, 'source_id': source_id, 'scope': source_id,
            'records': 0, 'bytes': 0, 'complete': True, **cursor,
            '_hash': hashlib.sha256(), '_buffer': bytearray(), '_discard': False, '_scanned': 0}

    def feed(self, source_id, chunk):
        source = self.sources[source_id]
        source['_hash'].update(chunk)
        source['bytes'] += len(chunk)
        remaining = MAX_SCAN_BYTES - source['_scanned']
        if len(chunk) > remaining:
            source['complete'] = False
            self.missing.add('observation_scan_limit')
        chunk = chunk[:max(0, remaining)]
        source['_scanned'] += len(chunk)
        for part in chunk.splitlines(keepends=True):
            ended = part.endswith(b'\n')
            if not source['_discard']:
                source['_buffer'].extend(part)
                if len(source['_buffer']) > MAX_RECORD_BYTES:
                    source['_buffer'].clear()
                    source['_discard'] = True
                    source['complete'] = False
                    self.missing.add('oversized_log_record')
            if ended:
                source['records'] += 1
                if not source['_discard']:
                    self._line(source, bytes(source['_buffer']))
                source['_buffer'].clear()
                source['_discard'] = False

    def _line(self, source, raw):
        text = raw.decode('utf-8', errors='replace').strip()
        # unittest writes an unterminated selector prefix before test/setup logs.
        # Parse the actual structured suffix, but hash the original full line.
        prefixed = re.fullmatch(r'[A-Za-z0-9_.]+ \([A-Za-z0-9_.]+\) \.\.\. (\{.*)', text)
        if prefixed: text = prefixed[1]
        try:
            record = json.loads(text)
        except (ValueError, RecursionError):
            record = None
            if text.startswith('{'):
                source['complete'] = False
                self.missing.add('malformed_structured_log')
        if isinstance(record, dict) and 'acceptance' in record:
            selector = _identifier(record.get('case'))
            if selector:
                # Keep only in memory for verification; never persist assertions
                # or arbitrary nested report bodies as captured log content.
                if selector in self.claims:
                    self.claims[selector] = None
                elif len(self.claims) < 4096:
                    self.claims[selector] = record['acceptance']
                else:
                    self.missing.add('claim_count_limit')
            return
        record = _admission_event(record)
        if isinstance(record, dict) and record.get('event') in {'tool.correction.allowed','tool.correction.blocked'}:
            record = {**record,'error_phase':record.get('error_phase') or 'input_validation',
                      'reason':record.get('reason') or 'tool_parameter_correction'}
        if isinstance(record, dict) and type(record.get('exit_code')) is int and record['exit_code'] != 0 and not record.get('error_code'):
            record = {**record,'error_code':'subprocess_nonzero_exit','error_phase':'execution','reason':'subprocess_exited_nonzero'}
        event = _identifier(record.get('event')) if isinstance(record, dict) else None
        signals = []
        if isinstance(record, dict):
            level = str(record.get('level', record.get('levelname', ''))).upper()
            if level in {'ERROR', 'CRITICAL', 'FATAL'}: signals.append('log_level')
            nested_error = record.get('error')
            if isinstance(nested_error, dict):
                record = {**record, 'error_code': record.get('error_code') or nested_error.get('code'),
                          'error_phase': record.get('error_phase') or nested_error.get('phase')}
            if (record.get('error_code') or record.get('error_type') or record.get('isError') is True
                    or nested_error or isinstance(record.get('result'), dict) and record['result'].get('isError') is True):
                signals.append('structured_error')
            if record.get('status') in ('failed', 'rejected', 'unknown') or record.get('outcome') in ('failed', 'rejected', 'unknown'):
                signals.append('failed_or_unknown_outcome')
            for key in ('http_status', 'status_code', 'status'):
                if type(record.get(key)) is int and record[key] >= 400: signals.append(key)
            if type(record.get('exit_code')) is int and record['exit_code'] != 0: signals.append('exit_code')
            if event and (event.endswith(('.failed', '.error', '.rejected'))): signals.append('failed_event')
        elif re.search(r'\b(ERROR|CRITICAL|Traceback|AssertionError)\b|^FAIL:', text):
            signals.append('unstructured_error')
        if not event and not signals:
            return
        if len(self.observations) >= self.observation_limit:
            source['complete'] = False
            self.missing.add('observation_count_limit')
            return
        record = record if isinstance(record, dict) else {}
        observation = {'source_id': source['source_id'], 'line': source['records'],
                       'sha256': hashlib.sha256(raw).hexdigest(), 'event': event or 'unstructured_error',
                       'identities': _identities(record), 'signals': sorted(set(signals))}
        for key in ('case', 'operation', 'error_code', 'error_phase', 'phase', 'outcome', 'status', 'side_effect_state', 'injection_point', 'result_category'):
            if value := _identifier(record.get(key)):
                observation[key] = value
        observation['data'] = {key: record[key] for key in ('http_status', 'status_code', 'status', 'exit_code',
            'attempt', 'submit_count', 'resource_count', 'timeout_ms', 'result_count', 'result_revision',
            'matched_count', 'expected_count', 'byte_limit', 'actual_bytes', 'revision', 'model_completed', 'request_sent', 'response_bytes', 'failed_attempt', 'failed_count', 'blocked_count', 'locked_slots', 'retry_limit', 'actual_rows', 'expected_rows', 'used', 'requested', 'limit', 'object_bytes', 'maximum_bytes', 'path_exists', 'total', 'rejected_total', 'rejected_429', 'rejected_503', 'window_ms') + ADMISSION_METRICS if type(record.get(key)) in (int, bool)}
        if event == 'material.export.stage' and record.get('service') == 'media-worker':
            observation['export_worker'] = True
        if (event == 'http.server.end' and record.get('service') == 'api'
                and record.get('route') == '/api/library/exports' and record.get('method') == 'GET'
                and record.get('status') == 401 and record.get('response_complete') is True
                and record.get('client_disconnected') is False and record.get('timing_scope') == 'http_response'
                and record.get('auth_rejection_reason') == 'session_not_found'
                and record.get('error_phase') == 'authorization' and signals == ['status']):
            observation['export_revoked_session'] = True
        if event == 'updream.generate.invoked':
            if record.get('invocation_state') in {'returned', 'timeout'}:
                observation['invocation_state'] = record['invocation_state']
            digest = record.get('params_sha256')
            if isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest):
                observation['params_sha256'] = digest
        # Only the original journal cursor orders calls across Worker log files.
        # Boolean/string coercion must not manufacture a valid sequence.
        if type(record.get('sequence')) is int and 0 < record['sequence'] <= 2**63-1:
            observation['data']['sequence'] = record['sequence']
        if signals:
            if event == 'tool.end' and record.get('outcome') == 'failed':
                if detail := safe_failure(record.get('script_failure')):
                    observation['script_failure'] = detail
            if event in {'sandbox.agent_failed','sandbox.delivery_failed'}:
                if detail := runner_failure(record.get('runner_failure')):
                    observation['runner_failure'] = detail
            if detail := observed_boundary(record):
                observation['boundary'] = detail
            if type(record.get('retryable')) is bool:
                observation['retryable'] = record['retryable']
            # reason is a public error field; arbitrary body/message/text is never read.
            observation['reason'] = safe_reason(record.get('reason', ''))
        if (event == 'job.result.prepared' and record.get('service') == 'media-worker'
                and record.get('kind') == 'video_read' and record.get('error_code') == 'video_probe_failed'
                and type(record.get('result_count')) is int and record['result_count'] == 0):
            observation['failed_video_probe'] = True
        if event in ('http.server.end', 'admission.rejected'):
            message_rejections.observe(record, observation)
            v4_live_denials.observe(record, observation)
        self.observations.append(observation)
        self._queue_observe(record, observation)

    def _queue_observe(self, record, observation):
        """Attribute an actual queue rejection only to its exact completed 503."""
        trace,request=record.get('trace_id'),record.get('request_id')
        if any(not isinstance(value,str) or not re.fullmatch(r'[0-9a-f]{32}',value) for value in (trace,request)):return
        event=record.get('event')
        if event=='admission.rejected':
            if (record.get('category')!='dialogue' or record.get('reason')!='queue_count_or_age' or
                type(record.get('total')) is not int or not 0<=record['total']<=2**63-1 or
                type(record.get('limit')) is not int or not 0<record['limit']<=2**63-1):return
            # The nonlocking diagnostic snapshot may precede other owners'
            # commits. Retain the actual total and only attest the explicit
            # quota decision, never an age rejection or an invalid counter.
            if record.get('detail') == 'quota_full_or_busy' and record['total'] <= record['limit']:
                observation['data']['quota_full_or_busy'] = 1
            kind='admission'
        elif event=='http.server.end':
            route=record.get('route')
            if (record.get('status')!=503 or record.get('method')!='POST' or
                not isinstance(route,str) or not re.fullmatch(r'/api/conversations/(?:\{cid\}|[A-Za-z0-9_-]{1,64})/messages',route) or
                record.get('timing_scope')!='http_response' or record.get('response_complete') is not True or
                record.get('client_disconnected') is not False):return
            kind='response'
        else:return
        key=(trace,request)
        entry=self._queue_pairs.setdefault(key,{})
        if kind in entry:
            entry['ambiguous']=True
            self.missing.add('ambiguous_queue_rejection_pair')
            for stored in ('admission','response'):
                if stored in entry:
                    target,original=entry[stored]
                    target.clear();target.update(original)
            return
        entry[kind]=(observation,copy.deepcopy(observation))
        if entry.get('ambiguous') or 'admission' not in entry or 'response' not in entry:return
        for name,other in (('admission','response'),('response','admission')):
            target=entry[name][0]
            target.update(error_code='queue_admission_rejected',error_phase='admission',
                          reason='queue_count_or_age',injection_point='queue_admission_backpressure',
                          related_observation_ref=entry[other][0]['sha256'])
            target['signals']=sorted(set(target['signals'])|{'structured_error'})

    def finish_source(self, source_id, complete=True):
        source = self.sources[source_id]
        if source['_buffer'] and not source['_discard']:
            source['records'] += 1
            self._line(source, bytes(source['_buffer']))
        source['_buffer'].clear()
        source['complete'] = source['complete'] and complete

    def report(self):
        return {'sources': [{**{key: value for key, value in source.items() if not key.startswith('_')},
                             'sha256': source['_hash'].hexdigest()} for source in self.sources.values()],
                'observations': self.observations, 'missing': sorted(self.missing |
                    ({'unpaired_queue_admission_rejection'} if any('admission' not in pair or 'response' not in pair
                        for pair in self._queue_pairs.values()) else set()))}


class FileLogCapture:
    """Read only bytes appended during a suite; never scan historical logs."""
    def __init__(self, paths, collector):
        if len(paths) > 31:
            raise ValueError('At most 31 additional log sources are allowed')
        from scripts.process_evidence_files import error_code, open_start
        self.files, self.collector, self.gates = [], collector, {}
        for index, path in enumerate(paths):
            source_id = 'service_log_' + str(index)
            fd = None
            try:
                fd, info, anchor, gate = open_start(path)
                collector.add_source(source_id, 'journal', inode=info.st_ino, device=info.st_dev,
                                     start_offset=info.st_size,
                                     path_sha256=hashlib.sha256(os.fsencode(os.path.abspath(path))).hexdigest())
                self.gates[source_id] = gate
                self.files.append((source_id, Path(path), fd, info, anchor))
            except OSError as error:
                if fd is not None: os.close(fd)
                collector.add_source(source_id, 'journal', start_offset=None, capture_error_code=error_code(error))
                collector.finish_source(source_id, False)
                collector.missing.add('unreadable_service_log')

    def finish(self, *, directory=None):
        from scripts.process_evidence_files import RawEvidence, error_code, rotation_snapshot
        budget = MAX_SCAN_BYTES
        for source_id, path, fd, start, anchor in self.files:
            complete, sink, segments = True, None, []
            source = self.collector.sources[source_id]
            try:
                segments = rotation_snapshot(path, fd, start, anchor, self.gates[source_id])
                size = sum(item['info'].st_size - item['start'] for item in segments)
                complete = size <= budget
                if not complete: source['capture_error_code'] = 'service_log_byte_budget_exceeded'
                source['end_offset'] = segments[-1]['info'].st_size
                source['available_bytes'] = size
                source['rotation_segments'] = []
                if len(segments) > 1:
                    source['rotation_protocol'] = 'locked_role_numeric_chain_v1'
                    source['rotation_gate_identity'] = list(self.gates[source_id])
                if directory is not None:
                    sink = RawEvidence(Path(directory) / (source_id + '.raw.log'), MAX_SCAN_BYTES)
                for item in segments:
                    info, offset = item['info'], item['start']
                    segment_hash = hashlib.sha256()
                    available = info.st_size - offset
                    remaining = min(available, budget)
                    budget -= remaining
                    while remaining:
                        chunk = os.pread(item['fd'], min(65536, remaining), offset)
                        if not chunk:
                            complete = False
                            break
                        if sink is not None: sink.feed(chunk)
                        segment_hash.update(chunk)
                        self.collector.feed(source_id, chunk)
                        remaining -= len(chunk)
                        offset += len(chunk)
                    if offset != info.st_size or os.fstat(item['fd']).st_size < info.st_size:
                        complete = False
                    if len(segments) > 1 and available and os.pread(item['fd'], 1, info.st_size - 1) != b'\n':
                        complete = False
                        self.collector.missing.add('rotation_segment_partial_line')
                    source['rotation_segments'].append({'device': info.st_dev, 'inode': info.st_ino,
                        'start_offset': item['start'], 'end_offset': info.st_size, 'captured_end_offset': offset,
                        'bytes': offset - item['start'], 'sha256': segment_hash.hexdigest(),
                        'path_sha256': hashlib.sha256(os.fsencode(str(item['path'].absolute()))).hexdigest()})
                    source['captured_end_offset'] = offset
            except OSError as error:
                complete = False
                source['capture_error_code'] = error_code(error)
            finally:
                if sink is not None:
                    source['raw_snapshot'] = sink.finish(stream_complete=complete)
                    if not source['raw_snapshot']['complete']:
                        complete = False
                        self.collector.missing.add('raw_service_evidence_incomplete')
                for item in segments:
                    if item['fd'] != fd: os.close(item['fd'])
                os.close(fd)
                self.collector.finish_source(source_id, complete)
                if not complete: self.collector.missing.add('service_log_gap_or_limit')
        self.files.clear()


def safe_output(output):
    """Persist selector verdicts, not suite reports, prompts or log bodies."""
    lines = []
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            record = None
        if isinstance(record, dict) and _identifier(record.get('case')) and type(record.get('passed')) is bool:
            lines.append(json.dumps({'case': record['case'], 'passed': record['passed']}))
        elif re.fullmatch(r'[A-Za-z0-9_.]+ \([A-Za-z0-9_.]+\) \.\.\. (ok|FAIL|ERROR|skipped .*)', line.strip()):
            # A skip reason is arbitrary test text, so omit it from persistence.
            lines.append(line.split('skipped ', 1)[0] + 'skipped "reason omitted"' if 'skipped ' in line else line)
        elif re.match(r'^(FAIL|ERROR): [A-Za-z0-9_.]+ \([A-Za-z0-9_.]+\)', line):
            lines.append(line.split(')', 1)[0] + ')')
    return '\n'.join(lines)


def export_lifecycle(observations, jobs):
    # Only original service records can corroborate client-side SQL and ZIP checks.
    if (not isinstance(jobs, list) or not 1 <= len(jobs) <= 2
            or any(not isinstance(key, str) or not re.fullmatch('[a-f0-9]{32}', key) for key in jobs)
            or len(set(jobs)) != len(jobs)):
        return []
    rows = [row for row in observations if row['event'] == 'material.export.stage'
            and row['identities'].get('job_id') in jobs]
    if len(rows) != 6 * len(jobs):
        return []
    refs, attempts = [], set()
    for job in jobs:
        for phase in ('pack', 'transfer', 'cleanup'):
            pair = [row for row in rows if row['identities']['job_id'] == job and row.get('phase') == phase]
            if [row.get('outcome') for row in pair] != ['started', 'committed']:
                return []
            attempt = pair[0]['identities'].get('call_id')
            if (not attempt or not re.fullmatch('[a-f0-9]{32}', attempt) or attempt in attempts
                    or pair[0]['source_id'] != pair[1]['source_id']
                    or any(row['signals'] or not row.get('export_worker')
                           or not row['source_id'].startswith('service_log_')
                           or row['identities'].get('call_id') != attempt for row in pair)):
                return []
            refs.extend(row['sha256'] for row in pair)
            attempts.add(attempt)
    return refs


def export_revocation(item, owned):
    if (item.get('export_revoked_session') and item['source_id'].startswith('service_log_')
            and all(re.fullmatch('[a-f0-9]{32}', owned.get(key, ''))
                    and item['identities'].get(key) == owned[key] for key in ('request_id','trace_id'))):
        return {**item, 'error_code':'session_not_found', 'reason':'revoked_original_export_session',
                'injection_point':'revoked_export_session'}
    return None


def evaluate_collected(case, evidence, collection, *, single_selector=False, foreign_ownership=None):
    """Require claims to bind to actual captured sources and observations."""
    result = evaluate(case, evidence)
    policy = case.get('acceptance_policy')
    policy = policy if isinstance(policy, dict) else {}
    missing = list(collection.get('missing', []))
    issues = []
    if collection.get('process_timed_out'): missing.append('suite_process_deadline_exceeded')
    sources = {source['source_id']: source for source in collection['sources']}
    owned = _identities(evidence.get('identities', {})) if isinstance(evidence, dict) else {}
    verified_foreign = None
    if foreign_ownership is not None:
        # Only the separate read-only replay verifier can produce this token.
        # A case claim, label or caller-supplied SHA list grants no exemption.
        from scripts.review_recorded_ownership import _VerifiedOwnership
        if (type(foreign_ownership) is _VerifiedOwnership and
                foreign_ownership.bound_to(collection, evidence)):
            verified_foreign = foreign_ownership
        else:
            missing.append('foreign_ownership_not_verified')
    observations = []
    unscoped_errors = False
    live_export = (case.get('suite_command') == 'tests/run_real_material_exports.py'
                   and case.get('selector') in ('live_material_export_selected', 'live_material_export_all'))
    if live_export:
        proof = evidence if isinstance(evidence, dict) else {}
        jobs = proof.get('export_jobs')
        worker_refs = export_lifecycle(collection['observations'], jobs)
        if (not worker_refs or len(jobs) != (2 if case['selector'].endswith('_selected') else 1)
                or worker_refs != proof.get('export_stage_refs') or proof.get('collection_scope') != 'distributed'):
            missing.append('missing_original_export_stages')
        else:
            for key, point in zip(jobs, ('original_host_copy_removed', 'browser_host_copy_removed')):
                probes = [row for row in collection['observations'] if row.get('injection_point') == point
                          and row['event'] == 'object.access_failed' and row['source_id'] == 'process_output'
                          and row['identities'].get('job_id') == key
                          and row['identities'].get('execution_id') == owned.get('execution_id')
                          and row.get('reason') == 'verified_transfer_host_copy_removed'
                          and row.get('error_code') == 'stored_file_missing'
                          and row['data'].get('http_status') == 404]
                if len(probes) != 1:
                    missing.append('missing_original_host_cleanup_probe')
    rejections = {}
    if case.get('suite_command')=='tests/run_real_v4_workflows.py' and isinstance(evidence,dict):
        rejections = v4_live_denials.bind(case.get('selector'),owned.get('conversation_id'),
                                          evidence.get('denied_requests'),collection['observations'])
    if (case.get('suite_command') == 'tests/run_real_user_chaos_matrix.py'
            and case.get('selector') in message_rejections.CASES):
        rejections = message_rejections.bind(case['selector'], owned.get('conversation_id'), collection['observations'])
    if (case.get('suite_command') == 'tests/run_real_user_chaos_matrix.py'
            and case.get('selector') == corrupt_video_evidence.SELECTOR):
        rejections = corrupt_video_evidence.match(collection['observations'], owned.get('conversation_id'))
    for item in collection['observations']:
        if rejections:
            item = rejections.get(item['sha256'], item)
        if live_export:
            item = export_revocation(item, owned) or item
        belongs = (item.get('case') == case['selector'] or
                   any(item['identities'].get(key) == value for key, value in owned.items()) or
                   single_selector and item['source_id'] == 'process_output')
        if owned and any(key in item['identities'] and item['identities'][key] != value for key, value in owned.items()):
            belongs = False
        if belongs:
            observations.append(item)
        elif item['signals']:
            # A shared suite may contain another registered case's exact fault.
            # Only runner-provided scopes plus matching original identities can
            # attribute it elsewhere; an arbitrary case label cannot hide it.
            other = collection.get('case_scopes', {}).get(item.get('case'), {})
            attributed_elsewhere = (item.get('case') != case['selector'] and bool(other) and
                all(item['identities'].get(key) == value for key,value in other.items()))
            if not attributed_elsewhere and not (verified_foreign and verified_foreign.contains(item)):
                unscoped_errors = True
    if unscoped_errors: missing.append('unattributed_process_errors')
    # A review receipt cannot excuse process crashes or confer a pass. Require
    # the runner's own observation of the unbound error and the same selector.
    exit_code = collection.get('process_exit_code')
    declared_review = isinstance(evidence, dict) and evidence.get('process_verdict') == 'needs_review'
    if declared_review:
        missing.append('suite_requested_review')
    if exit_code not in (None, 0):
        review_exit = (
            exit_code == REVIEW_REQUIRED_EXIT and declared_review and single_selector
            and (case.get('suite_command') == 'tests/run_real_v6_workflows.py'
                 or (case.get('suite_command') == 'tests/run_real_upload_edit.py'
                     and evidence.get('cleanup_complete') is True
                     and case.get('selector') in {
                         'real_upload_edit_delivery', 'real_upload_edit_delivery_claude',
                         'real_upload_edit_delivery_codex', 'real_video_edit_deepseek',
                         'real_video_edit_claude', 'real_video_edit_codex'}))
            and evidence.get('business_passed') is True and unscoped_errors
            and re.fullmatch(r'[0-9a-f]{32}', owned.get('conversation_id', ''))
            and collection.get('case_scopes') == {case['selector']: owned}
            and collection.get('process_timed_out') is False and not collection.get('missing')
            and 'process_output' in sources and all(s['complete'] for s in sources.values())
        )
        if not review_exit:
            issues.append('suite_process_exited_nonzero')
    if any(not source['complete'] for source in sources.values()): missing.append('captured_source_incomplete')
    claimed = copy.deepcopy(evidence) if isinstance(evidence, dict) else None
    if claimed:
        for part_name in ('process_logs', 'tool_routing'):
            part = claimed.get(part_name)
            if not isinstance(part, dict): continue
            refs = part.get('sources', [])
            if not isinstance(refs, list): refs = []
            actual = []
            for ref in refs:
                source = sources.get(ref['source_id']) if isinstance(ref, dict) and isinstance(ref.get('source_id'), str) else None
                if source is None:
                    missing.append('source_not_collected')
                else: actual.append(source)
            part['sources'] = actual
        result = evaluate(case, claimed)
    errors = [item for item in observations if item['signals']]
    logs = claimed.get('process_logs', {}) if claimed else {}
    logs = logs if isinstance(logs, dict) else {}
    declared = logs.get('errors', [])
    declared = declared if isinstance(declared, list) else []
    for item in errors:
        matches = [row for row in declared if isinstance(row, dict) and isinstance(row.get('observation_refs'), list) and item['sha256'] in row['observation_refs']
                   and row.get('code') == item.get('error_code') and row.get('phase') == item.get('error_phase', item.get('phase'))]
        if not matches:
            issues.append('unexplained_collected_error')
        elif not any(row.get('data') == item['data'] and row.get('reason') == item.get('reason') for row in matches):
            missing.append('fault_data_not_bound_to_observation')
        if matches:
            rules = policy.get('expected_errors', [])
            rules = rules if isinstance(rules, list) else []
            rule = next((rule for rule in rules if isinstance(rule, dict) and rule.get('code') == item.get('error_code')
                         and rule.get('phase') == item.get('error_phase', item.get('phase'))
                         and (not rule.get('injection_point') or rule['injection_point']==item.get('injection_point'))), {})
            event_data = rule.get('expected_data_by_event')
            expected_data = event_data.get(item.get('event')) if isinstance(event_data, dict) else rule.get('expected_data')
            if (not rule.get('injection_point') or rule['injection_point'] != item.get('injection_point') or
                    not isinstance(expected_data, dict) or not expected_data or
                    any(item['data'].get(key) != value for key, value in expected_data.items())):
                missing.append('fault_injection_not_predeclared_or_asserted')
    rules = policy.get('expected_errors', [])
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict): continue
        matching = [item for item in errors if item.get('error_code') == rule.get('code')
                    and item.get('error_phase', item.get('phase')) == rule.get('phase')
                    and (not rule.get('injection_point') or rule['injection_point'] == item.get('injection_point'))]
        count = len(matching)
        required = rule.get('required_sample_by_event', {})
        if not isinstance(required, dict):
            missing.append('invalid_required_sample')
        else:
            for event, fields in required.items():
                if not isinstance(fields, dict) or not fields or not any(
                        item['event'] == event and all(item['data'].get(k) == v for k, v in fields.items())
                        for item in matching):
                    missing.append('required_fault_sample_not_observed')
        if type(rule.get('max_count')) is int and count > rule['max_count']:
            issues.append('expected_error_count_exceeded')
        minimum = rule.get('min_count', 1)
        if rule.get('injection_point') and (type(minimum) is not int or minimum < 1 or count < minimum):
            missing.append('expected_injected_fault_not_observed')
    refs = {item['sha256']: item for item in observations}
    phases = policy.get('log_phases', [])
    phase_refs = logs.get('phase_refs', {})
    for phase in phases if isinstance(phases, list) else []:
        bound = phase_refs.get(phase, []) if isinstance(phase_refs, dict) and isinstance(phase, str) else []
        if not isinstance(bound, list) or not bound or any(not isinstance(ref, str) or ref not in refs or
                refs[ref].get('phase') != phase for ref in bound):
            missing.append('phase_not_bound_to_observation')
    for row in declared:
        if not isinstance(row, dict): continue
        bound = row.get('observation_refs', [])
        if not isinstance(bound, list) or not bound or any(not isinstance(ref, str) or ref not in refs or not refs[ref]['signals'] for ref in bound):
            missing.append('error_claim_without_observation')
        elif row.get('count') != len(set(bound)):
            missing.append('error_count_not_bound_to_observations')
        recovery = row.get('recovery_refs', [])
        if not isinstance(recovery, list) or not recovery or any(not isinstance(ref, str) or ref not in refs or refs[ref]['signals'] for ref in recovery):
            missing.append('fault_recovery_without_observation')
    routing = claimed.get('tool_routing', {}) if claimed else {}
    routing = routing if isinstance(routing, dict) else {}
    tool_events = [item for item in observations if item['event'].startswith(('mcp.', 'tool.'))]
    if routing.get('mode') == 'not_applicable' and tool_events:
        issues.append('agent_calls_contradict_not_applicable')
    if routing.get('mode') in ('agent', 'direct_tools'):
        declared_calls = routing.get('calls', [])
        declared_calls = declared_calls if isinstance(declared_calls, list) else []
        terminal_refs = {call.get('observation_ref') for call in declared_calls if isinstance(call, dict) and isinstance(call.get('observation_ref'), str)}
        reviewed_refs = terminal_refs | {ref for call in declared_calls if isinstance(call,dict)
            for ref in call.get('observation_refs',[]) if isinstance(ref,str)}
        terminal_ids = {call.get('id') for call in declared_calls if isinstance(call, dict) and isinstance(call.get('id'), str)}
        for item in tool_events:
            if item['event'].endswith('.start'):
                if item['identities'].get('call_id') not in terminal_ids:
                    missing.append('tool_start_without_terminal_identity')
            elif item['sha256'] not in reviewed_refs:
                missing.append('unreviewed_tool_event')
        for call in routing.get('calls', []) if isinstance(routing.get('calls'), list) else []:
            if not isinstance(call, dict): continue
            for intermediate in call.get('observation_refs',[]):
                observed=refs.get(intermediate) if isinstance(intermediate,str) else None
                if (not observed or observed['identities'].get('call_id')!=call.get('id') or
                        observed.get('operation')!=call.get('name')):
                    missing.append('tool_intermediate_event_identity_not_collected')
            ref = call.get('observation_ref')
            item = refs.get(ref) if isinstance(ref, str) else None
            if routing.get('mode') == 'direct_tools' and (not item or not item.get('result_category') or not item['data']):
                missing.append('direct_tool_result_category_not_collected')
            if (not item or item.get('operation') != call.get('name') or not item['identities']
                    or item.get('outcome', item.get('status')) != call.get('outcome')
                    or item['identities'].get('call_id') != call.get('id')
                    or not _identities(call) or any(item['identities'].get(key) != value for key, value in _identities(call).items())):
                missing.append('tool_result_or_original_identity_not_collected')
        checks = routing.get('checks', {})
        if isinstance(checks, dict):
            for name in REQUIRED_CHECKS:
                check = checks.get(name)
                bound = check.get('observation_refs', []) if isinstance(check, dict) else []
                if (not isinstance(bound, list) or not bound or any(not isinstance(ref, str) or ref not in refs for ref in bound)
                        or not any(refs[ref]['event'] == 'case.assertion' and refs[ref].get('operation') == name
                                   and refs[ref].get('outcome') == 'passed' and refs[ref]['data'] and refs[ref]['identities']
                                   for ref in bound if isinstance(ref, str) and ref in refs)):
                    missing.append('tool_assertion_without_observation')
    # A process log alone cannot prove distributed service coverage or absence of
    # remote Agent calls. Suites must declare their actual instrumentation scope.
    scope = claimed.get('collection_scope') if claimed else None
    if scope not in ('isolated_process', 'distributed'):
        missing.append('missing_collection_scope')
    if scope == 'distributed' and (not owned or not any(source['kind'] != 'process_output' for source in sources.values())):
        missing.append('missing_distributed_identity_or_service_logs')
    if scope == 'isolated_process' and not single_selector and not observations:
        missing.append('missing_case_scoped_observations')
    reasons = sorted(set(result['reasons'] + issues + missing))
    return {'status': 'failed' if issues or result['status'] == 'failed' else
            'needs_review' if reasons else 'passed', 'reasons': reasons,
            'observed_errors': len(errors), 'observed_tool_events': len(tool_events),
            'source_ids': sorted(sources)}
