"""Test-only evidence checks; no submission, credentials or model requests."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess

SELECTORS = {'continuation': 'v6_real_video_continuation', 'duration45': 'v6_real_video_45_seconds'}
POLICY = {'schema_version': 1, 'log_phases': ['execution', 'verification'],
          'expected_errors': [], 'agent_required': False}
MAX_MEDIA_BYTES = 512 * 1024**2


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def media_file(path, expected_seconds):
    """Decode the entire original artifact, including every audio stream."""
    path = Path(path)
    require(path.is_file() and 0 < path.stat().st_size <= MAX_MEDIA_BYTES, 'Original media size exceeds bound')
    from shared.process import run
    probe = run(['ffprobe', '-v', 'error', '-count_packets', '-show_streams', '-show_format',
                 '-of', 'json', str(path)], timeout=90, on_stderr=lambda _: None, output_limit=262144)
    require(probe.returncode == 0, 'Original media probe failed')
    info = json.loads(probe.stdout)
    seconds = float(info['format']['duration'])
    require(math.isfinite(seconds) and abs(seconds - expected_seconds) < 1.0, 'Actual original duration differs from request')
    video = [row for row in info['streams'] if row['codec_type'] == 'video']
    require(len(video) == 1 and int(video[0].get('nb_read_packets', 0)) > 0, 'Missing or ambiguous video stream')
    result = run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-threads', '1',
                  '-i', str(path), '-map', '0:v', '-map', '0:a?', '-f', 'null', '-'],
                 timeout=180, on_stderr=lambda _: None, output_limit=262144)
    require(result.returncode == 0 and not result.stderr, 'Full original media decode failed')
    return {'sha256': digest(path), 'bytes': path.stat().st_size, 'duration_seconds': seconds,
            'width': video[0]['width'], 'height': video[0]['height'], 'full_decode': True,
            'audio_streams': sum(row['codec_type'] == 'audio' for row in info['streams']),
            'content_quality': 'needs_review'}


def original_receipt(rows, *, job_id, cid, shot_id, request_key, take):
    require(len(rows) == 1, 'Exactly one original supplier request is required; no fallback or concatenation')
    row = rows[0]
    require(all(row.get(key) == value for key, value in {
        'job_id': job_id, 'conversation_id': cid, 'media_kind': 'video', 'item_id': shot_id,
        'request_key': request_key, 'state': 'completed'}.items()), 'Original provider scope or state mismatch')
    require(bool(row.get('task_id')) and row['task_id'] == take.get('task_id')
            and take.get('media_job_id') == job_id, 'Take does not belong to original provider request')
    return row


def continuation_binding(binding, receipt, parent_take, source_path, tail_path):
    keys = ('take_id', 'version', 'task_id', 'media_job_id')
    require(binding.get('source_shot_id') == receipt.get('source_shot_id'), 'Parent shot identity differs')
    require(all(binding.get('source_take', {}).get(key) == parent_take.get(key)
                == receipt.get('source_take', {}).get(key) for key in keys), 'Original parent Take identity differs')
    require(binding.get('source_sha256') == receipt.get('source_sha256') == digest(source_path), 'Original parent bytes differ')
    require(binding.get('tail_sha256') == receipt.get('tail_sha256') == digest(tail_path), 'Original tail bytes differ')
    require(binding.get('tail_offset_sec') == receipt.get('tail_offset_sec') == .08, 'Unexpected tail extraction offset')
    return {'source_sha256': binding['source_sha256'], 'tail_sha256': binding['tail_sha256'],
            'take_id': parent_take['take_id'], 'task_id': parent_take['task_id']}


def frozen_parameters(snapshot, take, route, sent, *, expected_quote_digest, job_id, shot_id,
                      expected_seconds, reference=None):
    """Compare a captured direct POST with the independently approved plan, offline only."""
    from shared import direct_execution, direct_snapshot
    from shared.direct_media import DirectMediaAdapter
    from shared.direct_media_http import Request
    from shared.media_errors import Scope

    plan = direct_snapshot.decode_one(snapshot, expected_quote_digest=expected_quote_digest,
                                     target=shot_id, reference=reference)
    key = direct_execution.request_key(job_id, shot_id)
    require(route == plan.route and plan.route.adapter.role == 'video'
            and type(expected_seconds) is int and plan.intent.duration_sec == expected_seconds,
            'Original video route or requested duration differs')
    fields = dict(media_job_id=job_id, task_id=key, model=plan.route.model, route_used=plan.route.ref.route_id,
                  prompt=plan.intent.prompt, input_history_status='recorded')
    require(isinstance(take, dict) and all(take.get(k) == v for k, v in fields.items()),
            'Original video Take differs from the approved plan')
    scope = Scope(plan.owner_id, job_id, shot_id, str(plan.revision), 'verification', key, plan.route.ref.version)
    clips = tuple(clip.data for clip in plan.reference or ())
    expected = DirectMediaAdapter(plan.route, scope).prepare(plan.intent, clips=clips)
    require(type(sent) is Request and type(sent.body) is bytes and sent == expected,
            'Original video request differs from the approved bytes')
    return {'params_sha256': hashlib.sha256(sent.body).hexdigest(), 'params_bytes': len(sent.body)}


def direct_wire_evidence(records, expected):
    """Compare one real direct POST and subsequent polling with the approved SQL snapshot."""
    rows = [row for row in records if (row.get('job_id') == expected['job_id']
            or row.get('conversation_id') == expected['conversation_id'])
            and row.get('event') in ('media.direct.observed', 'media.direct.finishing')]
    if len(rows) < 3:
        return dict(complete=False, requests=[], missing=['missing_direct_submission_query_or_delivery'])
    require(all(all(row.get(k) == expected[k] for k in ('conversation_id', 'turn_id', 'job_id'))
                for row in rows), 'Unexpected job for the owned direct fixture')
    submit, *queries, finished = rows
    require(finished.get('event') == 'media.direct.finishing' and finished.get('status') == 'completed'
            and finished.get('committed') is True and finished.get('asset_count') == 1,
            'Original direct delivery was not committed exactly once')
    for i, row in enumerate(rows[:-1]):
        require(row['event'] == 'media.direct.observed'
                and all(row.get(k) == expected[k] for k in ('request_key', 'attempt', 'route'))
                and row.get('operation') == ('submit' if i == 0 else 'query')
                and row.get('state') == ('completed' if i == len(queries) else 'accepted'),
                'Unexpected direct submission, retry, route or query')
    hashes = ('body_sha256', 'body_bytes', 'upstream_id_sha256')
    if (any(not submit.get(k) for k in hashes) or any(not row.get('upstream_id_sha256') for row in queries)
            or any(not row.get('_line_sha256') for row in rows)):
        return dict(complete=False, requests=[], missing=['incomplete_direct_wire_evidence'])
    require(all(submit[k] == expected[k] for k in hashes)
            and all(row['upstream_id_sha256'] == expected['upstream_id_sha256']
                    for row in queries), 'Direct POST or accepted provider task differs from the original')
    proof = dict(job_id=expected['job_id'], request_key=expected['request_key'], duration=expected['duration'],
                 query_count=len(queries), line_sha256=[row['_line_sha256'] for row in rows],
                 **{k:submit[k] for k in hashes})
    return dict(complete=True, requests=[proof], missing=[])


def continuation_wire(records, expected):
    modes = [row.get('mode') for row in expected]
    require(modes in (['text_to_video', 'continuation_to_video'], ['continuation_to_video'])
            and all(item['route'] == 'ark-video' and item['duration'] == 5 for item in expected)
            and all(len({item[key] for item in expected}) == len(expected)
                    for key in ('job_id', 'request_key', 'attempt', 'body_sha256', 'upstream_id_sha256')),
            'Expected distinct original Ark jobs and task identities in order')
    jobs = {item['job_id'] for item in expected}
    cid = expected[0]['conversation_id']
    rows = [row for row in records if row.get('event') in ('media.direct.observed', 'media.direct.finishing')
            and (row.get('conversation_id') == cid or row.get('job_id') in jobs)]
    require(all(row.get('job_id') in jobs for row in rows), 'Extra direct job for the continuation fixture')
    proofs = [direct_wire_evidence([row for row in rows if row.get('job_id') == item['job_id']], item)
              for item in expected]
    missing = [reason for proof in proofs for reason in proof['missing']]
    if len(expected) != 2:
        missing.append('original_parent_process_evidence_outside_capture')
    return dict(complete=not missing, missing=missing, requests=[r for proof in proofs for r in proof['requests']])


def wire_evidence(records, expected):
    """Match historical INFO invocation hashes, immutable parameters and original acceptance.

    A parameter file alone, an old DEBUG capture, or a timed-out invocation does
    not certify a submitted request. The original persisted receipt is checked
    separately by original_receipt; this only checks independent log evidence.
    """
    missing, proofs = [], []
    for item in expected:
        rows = [row for row in records if row.get('job_id') == item['job_id']
                and row.get('request_key') == item['request_key']]
        commands, accepted = [], []
        refs = item.get('ref_images', [])
        expected_refs = [hashlib.sha256(ref.encode()).hexdigest() for ref in refs]
        expected_order = hashlib.sha256(json.dumps(refs, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        if not item.get('params_sha256') or not item.get('params_bytes'):
            missing.append('missing_original_immutable_parameter_digest')
        for row in rows:
            if row.get('event') == 'updream.generate.invoked':
                commands.append(row)
                if row.get('invocation_state') != 'returned':
                    missing.append('original_cli_invocation_not_returned')
                require(row.get('duration') == item['duration'], 'Actual supplier request duration differs')
                require(row.get('generate_type') == item['generate_type'], 'Actual supplier generation mode differs')
                require(row.get('ref_images_sha256') == expected_refs
                        and row.get('ref_images_order_sha256') == expected_order
                        and type(row.get('ref_images_count')) is int and row['ref_images_count'] == len(refs),
                        'Actual supplier image references differ')
                if item.get('params_sha256') and item.get('params_bytes'):
                    require(row.get('params_sha256') == item['params_sha256']
                            and row.get('params_bytes') == item['params_bytes'],
                            'Actual supplier parameter bytes differ')
                if not row.get('_line_sha256'):
                    missing.append('missing_original_invocation_line_digest')
            if row.get('event') == 'provider.submit.end' and row.get('status') == 'accepted':
                require(row.get('provider_job_id') == item['task_id'], 'Accepted supplier task differs')
                accepted.append(row)
                if not row.get('_line_sha256'):
                    missing.append('missing_original_acceptance_line_digest')
        require(len(commands) <= 1 and len(accepted) <= 1, 'Duplicate original supplier submission observed')
        if not (len(commands) == len(accepted) == 1):
            missing.append('missing_actual_supplier_invocation_or_acceptance')
        else:
            proofs.append({'job_id': item['job_id'], 'request_key': item['request_key'],
                           'duration': item['duration'], 'params_sha256': item.get('params_sha256'),
                           'line_sha256': [row.get('_line_sha256') for row in [*commands, *accepted]]})
    return {'complete': bool(expected) and not missing, 'missing': sorted(set(missing)), 'requests': proofs}


class MediaPoolProof:
    """Bounded local shared-role inventory; no remote topology is inferred."""
    def __init__(self, data, logs, count, *, worker_script=None):
        self.data = Path(data).resolve()
        self.count = count
        require(1 <= count <= 64, 'Expected local media worker count must be one to 64')
        self.worker_script = Path(worker_script or Path(__file__).resolve().parents[1] / 'edit-worker/main.py')
        self.runner = Path(__file__).resolve().parents[1] / 'scripts/service_runner.py'
        self.log = self.data / 'logs/media-worker.log'
        require(self.log.resolve() in {Path(path).resolve() for path in logs},
                'Capture the actual shared media-worker role log before admission')
        self.before = self.snapshot()

    @staticmethod
    def bounded(path, maximum):
        with Path(path).open('rb') as stream:
            value = stream.read(maximum + 1)
        require(len(value) <= maximum, 'Process inventory exceeded its byte bound')
        return value

    def snapshot(self):
        records = []
        with os.scandir(self.data / 'runtime') as entries:
            for total, entry in enumerate(entries, 1):
                require(total <= 512, 'Runtime inventory exceeded its entry bound')
                if not (entry.name.startswith('media-worker-') and entry.name.endswith('.json')):
                    continue
                require(len(records) < self.count and not entry.is_symlink(), 'Unexpected media supervisor inventory')
                row = json.loads(self.bounded(entry.path, 4096))
                pid, child = row['supervisor_pid'], row['pid']
                require(type(pid) is int and type(child) is int and pid > 0 and child > 0
                        and entry.name == f'media-worker-{pid}.json' and row.get('unit') == 'media-worker',
                        'Original media process identity is invalid')
                proc = Path('/proc') / str(pid)
                env = dict(item.split(b'=', 1) for item in self.bounded(proc / 'environ', 131072).split(b'\0') if b'=' in item)
                require(env.get(b'XIAOBAI_SERVICE') == b'media-worker'
                        and Path(os.fsdecode(env.get(b'XIAOBAI_DATA', b''))).resolve() == self.data
                        and int(env.get(b'XIAOBAI_MEDIA_WORKER_COUNT', b'2')) == self.count,
                        'Media pool configuration differs from the captured shared sink')
                argv = [os.fsdecode(item) for item in self.bounded(proc / 'cmdline', 16384).split(b'\0') if item]
                require(len(argv) >= 4 and Path(argv[1]).name == 'service_runner.py'
                        and digest(Path(argv[1])) == digest(self.runner)
                        and digest(Path(argv[3])) == digest(self.worker_script), 'Media supervisor command differs')
                # Linux stat fields after comm: state, ppid, ... starttime(index19).
                stat = self.bounded(proc / 'stat', 4096).rsplit(b')', 1)[1].split()
                cstat = self.bounded(Path('/proc') / str(child) / 'stat', 4096).rsplit(b')', 1)[1].split()
                require(int(cstat[1]) == pid and stat[0] != b'Z' and cstat[0] != b'Z', 'Original media process has exited or changed parent')
                records.append({'supervisor_pid': pid, 'pid': child, 'supervisor_start': int(stat[19]),
                                'child_start': int(cstat[19]), 'command_sha256': hashlib.sha256('\0'.join(argv).encode()).hexdigest()})
        require(len(records) == self.count, 'Actual local media pool does not match configured count')
        return {'scope': 'local_shared_role_log', 'expected_count': self.count,
                'log_path': str(self.log), 'supervisors': sorted(records, key=lambda item: item['supervisor_pid'])}

    def finish(self):
        after = self.snapshot()
        require(after == self.before, 'Media pool changed during collection; original coverage needs review')
        return {'before': self.before, 'after': after, 'complete': True}


class VideoAudit:
    """Independent bounded service collection plus actual local function boundaries."""
    def __init__(self, logs, directory, selector, *, pool=None):
        from scripts.real_machine_acceptance import FileLogCapture, ProcessCollector
        require(0 < len(logs) <= 8 and len(set(logs)) == len(logs), 'Provide one to eight distinct original service logs')
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.selector, self.calls = selector, []
        self.pool = pool
        if pool is not None:
            (self.directory / 'media-pool-before.json').write_text(json.dumps(pool.before, indent=2) + '\n')
        self.collector = ProcessCollector(observation_limit=16384)
        self.collector.add_source('audit_assertions', 'sql_receipts')
        self.capture = FileLogCapture(logs, self.collector)
        if self.collector.missing:
            self.capture.finish()
            raise ValueError('Service log capture unavailable before paid admission')
        self.finished = False

    def emit(self, event, identities, **fields):
        row = {'event': event, 'case': self.selector, **identities, **fields}
        raw = (json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n').encode()
        with (self.directory / 'assertions.ndjson').open('ab') as stream:
            stream.write(raw)
        self.collector.feed('audit_assertions', raw)
        print(raw.decode(), end='', flush=True)
        return hashlib.sha256(raw).hexdigest()

    def call(self, identities, operation, action, summarize):
        import uuid
        cid = uuid.uuid4().hex
        ids = {**identities, 'call_id': cid}
        start = self.emit('tool.start', ids, operation=operation, phase='execution', outcome='started')
        try:
            result = action()
            summary = summarize(result)
        except BaseException:
            self.emit('tool.end', ids, operation=operation, phase='execution', outcome='failed',
                      result_category='actual_call_failed', error_code='owned_video_case_failed',
                      error_phase='execution', side_effect_state='unknown')
            raise
        end = self.emit('tool.end', ids, operation=operation, phase='execution', outcome='completed', **summary)
        self.calls.append({'id': cid, 'call_id': cid, 'name': operation, 'outcome': 'completed',
                           'observation_ref': end, 'observation_refs': [start, end], **identities})
        return result

    def journal_records(self):
        raw_records = []
        budget = 4 * 1024**2
        for source_id, source in self.collector.sources.items():
            if source['kind'] != 'journal':
                continue
            path = self.directory / (source_id + '.raw.log')
            if not path.exists():
                self.collector.missing.add('raw_service_evidence_missing')
                continue
            if path.stat().st_size > budget:
                self.collector.missing.add('raw_service_budget_exceeded')
                continue
            with path.open('rb') as stream:
                raw = stream.read(budget)
            budget -= len(raw)
            for line in raw.splitlines(keepends=True):
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(row, dict):
                    raw_records.append({**row, '_line_sha256': hashlib.sha256(line).hexdigest()})
        return raw_records

    def finish(self, identities, expected, *, business, retained=True):
        from scripts.real_machine_acceptance import evaluate_collected
        require(not self.finished, 'Process audit may be finalized once')
        self.finished = True
        self.capture.finish(directory=self.directory)
        raw_records = self.journal_records()
        direct = bool(expected) and any(item.get('direct') for item in expected)
        violations = []
        try:
            if direct:
                require(all(item.get('direct') and all(item.get(k) == identities[k]
                        for k in ('conversation_id', 'turn_id')) for item in expected), 'Unexpected direct identity')
                if self.selector == SELECTORS['continuation']:
                    wire = continuation_wire(raw_records, expected)
                else:
                    require(len(expected) == 1, 'Unexpected direct request count')
                    wire = direct_wire_evidence(raw_records, expected[0])
            else:
                wire = wire_evidence(raw_records, expected)
        except ValueError as error:
            violations.append(str(error))
            wire = {'complete': False, 'missing': ['supplier_wire_contract_failed'], 'requests': []}
        missing = set(wire['missing'])
        pool = {'complete': False}
        try:
            if self.pool is not None:
                pool = self.pool.finish()
        except (OSError, ValueError, KeyError, IndexError) as error:
            pool['reason'] = str(error)[:240]
        if self.selector == SELECTORS['continuation'] and not expected:
            missing.add('missing_original_continuation_pair')
        if self.selector == SELECTORS['duration45'] and not expected:
            missing.add('missing_original_45_second_submission')
        if not pool['complete']:
            missing.add('worker_pool_coverage_not_certified')
        (self.directory / 'media-pool.json').write_text(json.dumps(pool, indent=2) + '\n')
        observations = self.collector.observations
        owned_jobs = {item['job_id'] for item in expected}
        owned_errors = [row for row in observations if row['signals'] and
                        (row['identities'].get('job_id') in owned_jobs or
                         row['identities'].get('conversation_id') == identities.get('conversation_id'))]
        if owned_errors:
            violations.append('actual_owned_process_error_observed')
        for item in expected:
            # Direct jobs resume in the async loop, outside the generic job.start/end pool.
            if item.get('direct'):
                continue
            for event in ('job.start', 'job.end'):
                if not any(row['event'] == event and row['identities'].get('job_id') == item['job_id'] for row in observations):
                    missing.add('missing_original_media_job_lifecycle')
        if direct and not retained and [call['name'] for call in self.calls] != (
                ['Canary.generate'] * len(expected) + ['close_owned_video_fixture']):
            missing.add('direct_generation_or_cleanup_call_missing')
        if retained:
            missing.add('owned_fixture_retained_cleanup_not_certified')
        if not business:
            missing.add('business_not_completed_original_tasks_retained')
        checks = {}
        for name in ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved'):
            # Only completed exact receipt/file validation plus actual collected
            # command identities support these assertions. No final-prose inference.
            verified = business and wire['complete'] and pool['complete'] and bool(self.calls) and not missing and not violations
            ref = self.emit('case.assertion', identities, operation=name, phase='verification',
                            outcome='passed' if verified else 'not_checked',
                            matched_count=len(wire['requests']), expected_count=len(expected))
            checks[name] = {'passed': True if verified else None,
                            'evidence': ('original_direct_sql_body_task_and_delivery' if direct else
                                         'actual_original_receipts_files_and_cli_capture'),
                            'observation_refs': [ref]}
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        sources = [{'source_id': row['source_id']} for row in collection['sources']]
        claim = {'schema_version': 1, 'collection_scope': 'distributed', 'identities': identities,
                 'process_logs': {'complete': not missing, 'sources': sources, 'phases': POLICY['log_phases'],
                    'phase_refs': {phase: [row['sha256'] for row in collection['observations']
                        if row.get('phase') == phase and row['identities'].get('conversation_id') == identities.get('conversation_id')]
                        for phase in POLICY['log_phases']}, 'errors': []},
                 'tool_routing': {'complete': not missing, 'sources': sources, 'mode': 'direct_tools',
                                  'calls': self.calls, 'checks': checks}}
        gate = evaluate_collected({'selector': self.selector, 'acceptance_policy': POLICY}, claim, collection)
        gate['reasons'] = sorted(set(gate['reasons']) | missing | set(violations))
        if violations:
            gate['status'] = 'failed'
        if missing and gate['status'] != 'failed':
            gate['status'] = 'needs_review'
        for name, value in [('collection', collection), ('claim', claim), ('wire', wire), ('review', gate)]:
            (self.directory / (name + '.json')).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
        from real_edit_acceptance import runner_claim
        print(json.dumps({'case': self.selector, 'passed': business, 'acceptance': runner_claim(claim)}), flush=True)
        return gate
