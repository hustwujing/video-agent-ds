"""Independently replay existing shared logs; no SQL, services or cloud execution.

Original snapshots remain immutable. Only exact cross-snapshot log bytes and
saved SQL job ownership can attribute another case's errors elsewhere.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat

MAX_FILE = 4 * 1024**2
MAX_TOTAL = 32 * 1024**2
MAX_OBSERVATIONS = 8192
IDENTITIES = ('conversation_id', 'job_id', 'turn_id', 'trace_id')
ID = re.compile(r'[0-9a-f]{32}')
_SEAL = object()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode())


class _VerifiedOwnership:
    """In-memory host result, never deserialized from a test claim or JSON file."""
    def __init__(self, seal, collection, claim, observations):
        require(seal is _SEAL, 'Ownership requires independently verified snapshots')
        self._collection = canonical(collection)
        self._claim = canonical(claim)
        self._observations = frozenset(canonical(row) for row in observations)

    def bound_to(self, collection, claim):
        return self._collection == canonical(collection) and self._claim == canonical(claim)

    def contains(self, observation):
        return canonical(observation) in self._observations


class Reader:
    def __init__(self):
        self.bytes = 0

    def read(self, path, *, source=None):
        path = Path(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(fd)
            require(stat.S_ISREG(before.st_mode), 'Evidence source is not a regular file')
            if source is None:
                offset, size = 0, before.st_size
            else:
                require(source.get('complete') is True, 'Original source has a gap')
                offset, end, size = source.get('start_offset'), source.get('end_offset'), source.get('bytes')
                require(all(type(v) is int and v >= 0 for v in (offset, end, size)), 'Invalid original source range')
                require(end - offset == size and source.get('captured_end_offset') == end and
                        source.get('available_bytes') == size and before.st_size >= end, 'Original source range differs')
                require((before.st_dev, before.st_ino) == (source.get('device'), source.get('inode')),
                        'Original source inode differs')
                require(digest(os.fsencode(str(path.absolute()))) == source.get('path_sha256'),
                        'Original source path differs')
            require(size <= MAX_FILE and self.bytes + size <= MAX_TOTAL, 'Evidence byte budget exceeded')
            raw = os.pread(fd, size, offset)
            after = os.fstat(fd)
            require(len(raw) == size and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino),
                    'Evidence read changed')
            if source is None:
                require((before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                        (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'Snapshot changed during read')
            else:
                require(digest(raw) == source.get('sha256'), 'Original source SHA differs')
            self.bytes += size
            return raw
        finally:
            os.close(fd)


def snapshot(root, logs, reader):
    from scripts.real_machine_acceptance import ProcessCollector
    root = Path(root)
    documents, files = {}, {}
    for name in ('collection', 'claim', 'review', 'sql-receipts'):
        path = root / (name + '.json')
        raw = reader.read(path)
        documents[name] = json.loads(raw)
        require(isinstance(documents[name], dict), 'Invalid original snapshot object')
        files[name] = {'path': str(path.absolute()), 'sha256': digest(raw), 'bytes': len(raw)}
    collection, claim, review, receipts = (documents[name] for name in ('collection', 'claim', 'review', 'sql-receipts'))
    for name in ('collection', 'claim'):
        require(review.get(name + '_sha256') == files[name]['sha256'], 'Original review binding differs')
    cid = claim.get('identities', {}).get('conversation_id')
    require(isinstance(cid, str) and ID.fullmatch(cid) and receipts.get('conversation_id') == cid,
            'Original SQL/claim conversation differs')
    require(isinstance(receipts.get('jobs'), list) and len(receipts['jobs']) <= 64,
            'Original SQL jobs missing or over bound')
    require(isinstance(collection.get('observations'), list) and len(collection['observations']) <= MAX_OBSERVATIONS,
            'Original observations exceed bound')
    sources = collection.get('sources')
    require(isinstance(sources, list) and 1 <= len(sources) <= 32 and
            len({row['source_id'] for row in sources}) == len(sources), 'Original sources missing or duplicated')
    collector, lines = ProcessCollector(), {}
    for source in sources:
        sid = source['source_id']
        if source.get('kind') == 'journal':
            require(sid in logs, 'Original service source path missing')
            raw = reader.read(logs[sid], source=source)
            offset = source['start_offset']
        else:
            require(sid == 'audit_assertions' and source.get('kind') == 'sql_receipts',
                    'Unsupported original source kind')
            raw = reader.read(root / 'assertions.ndjson')
            require(source.get('complete') is True and source.get('bytes') == len(raw) and
                    source.get('sha256') == digest(raw), 'Original assertions binding differs')
            offset = 0
        cursor = {key: value for key, value in source.items()
                  if key not in {'kind', 'source_id', 'scope', 'records', 'bytes', 'complete', 'sha256'}}
        collector.add_source(sid, source['kind'], **cursor)
        collector.feed(sid, raw)
        collector.finish_source(sid)
        for number, line in enumerate(raw.splitlines(keepends=True), 1):
            lines[(sid, number)] = {'offset': offset, 'bytes': len(line), 'sha256': digest(line), 'raw': line}
            offset += len(line)
    replay = collector.report()
    require(replay['sources'] == sources, 'Replayed source metadata differs')
    require(replay['observations'] == collection['observations'], 'Replayed observation projection differs')
    require(replay['missing'] == collection.get('missing', []), 'Replayed source completeness differs')
    return {'documents': documents, 'files': files, 'lines': lines, 'cid': cid,
            'sources': {row['source_id']: row for row in sources}}


def verify(target_root, foreign_roots, logs):
    """Build a host-only token after complete original-source replay and ownership checks."""
    require(1 <= len(foreign_roots) <= 4 and len({str(Path(p).resolve()) for p in foreign_roots}) == len(foreign_roots),
            'Expected one to four distinct foreign snapshots')
    require(1 <= len(logs) <= 31, 'Expected bounded original log mapping')
    reader = Reader()
    target = snapshot(target_root, logs, reader)
    foreign = [snapshot(path, logs, reader) for path in foreign_roots]
    require(len({row['cid'] for row in foreign}) == len(foreign) and
            all(row['cid'] != target['cid'] for row in foreign), 'Ambiguous or own-case foreign snapshot')
    target_receipts = target['documents']['sql-receipts']
    own_jobs = {row.get('id') for row in target_receipts['jobs']}
    own_turns = {row.get('turn_id') for row in target_receipts['jobs']}
    own_turns.update(row.get('id') for row in target_receipts.get('turns', []))
    own_traces = {row.get('trace_id') for row in target_receipts.get('turns', [])}
    verified, proofs = [], []
    for observation in target['documents']['collection']['observations']:
        if not observation.get('signals'):
            continue
        ids = observation.get('identities', {})
        if not all(isinstance(ids.get(key), str) and ID.fullmatch(ids[key]) for key in IDENTITIES):
            continue
        if ids['conversation_id'] == target['cid'] or ids['job_id'] in own_jobs or ids['turn_id'] in own_turns or ids['trace_id'] in own_traces:
            continue
        candidates = []
        for other in foreign:
            if other['cid'] != ids['conversation_id']:
                continue
            matches = [row for row in other['documents']['collection']['observations'] if row['sha256'] == observation['sha256']]
            if not matches:
                continue
            require(len(matches) == 1, 'Ambiguous foreign original line')
            row = matches[0]
            require({key: val for key, val in row.items() if key != 'line'} ==
                    {key: val for key, val in observation.items() if key != 'line'}, 'Foreign observation identity or data differs')
            jobs = [job for job in other['documents']['sql-receipts']['jobs'] if job.get('id') == ids['job_id']]
            require(len(jobs) == 1 and jobs[0].get('conversation_id') == ids['conversation_id'] and
                    jobs[0].get('turn_id') == ids['turn_id'] and jobs[0].get('status') in {'failed', 'completed', 'cancelled'},
                    'Foreign exact original SQL job ownership missing')
            left_source = target['sources'][observation['source_id']]
            right_source = other['sources'][row['source_id']]
            require(left_source['kind'] == right_source['kind'] == 'journal' and
                    all(left_source.get(key) == right_source.get(key) for key in ('device', 'inode', 'path_sha256')),
                    'Foreign original source identity differs')
            left = target['lines'][(observation['source_id'], observation['line'])]
            right = other['lines'][(row['source_id'], row['line'])]
            require(left == right and left['sha256'] == observation['sha256'], 'Foreign original line offset or bytes differ')
            raw = json.loads(left['raw'])
            require(all(raw.get(key) == ids[key] for key in IDENTITIES), 'Foreign raw identities differ')
            candidates.append({'observation_sha256': observation['sha256'], 'event': observation['event'],
                               'identities': {key: ids[key] for key in IDENTITIES},
                               'source_id': observation['source_id'], 'absolute_offset': left['offset'],
                               'line_bytes': left['bytes'], 'target_line': observation['line'], 'foreign_line': row['line'],
                               'foreign_files': other['files'], 'foreign_status': other['documents']['review'].get('status'),
                               'foreign_job_status': jobs[0]['status']})
        require(len(candidates) <= 1, 'Ambiguous foreign ownership')
        if candidates:
            verified.append(observation)
            proofs.append(candidates[0])
    token = _VerifiedOwnership(_SEAL, target['documents']['collection'], target['documents']['claim'], verified)
    evidence = {'target_files': target['files'], 'foreign_snapshots': [row['files'] for row in foreign],
                'verified_observations': proofs, 'read_bytes': reader.bytes,
                'all_original_sources_replayed': True, 'original_observations_preserved': True}
    return token, target['documents'], evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--foreign', type=Path, action='append', required=True)
    parser.add_argument('--log', action='append', required=True, help='Original source_id=/absolute/path; same mapping for both snapshots')
    parser.add_argument('--case', type=Path, required=True, help='Original manifest case JSON or manifest containing exactly one matching selector')
    parser.add_argument('--selector', required=True)
    parser.add_argument('--output', type=Path, required=True, help='New private report; existing files are never overwritten')
    args = parser.parse_args()
    logs = {}
    for value in args.log:
        sid, separator, path = value.partition('=')
        require(separator and sid not in logs and Path(path).is_absolute(), 'Invalid original log mapping')
        logs[sid] = Path(path)
    case_raw = Reader().read(args.case)
    manifest = json.loads(case_raw)
    cases = manifest.get('cases', [manifest]) if isinstance(manifest, dict) else manifest
    matches = [case for case in cases if case.get('selector') == args.selector]
    require(len(matches) == 1, 'Original manifest selector missing or ambiguous')
    case = matches[0]
    token, original, proof = verify(args.target, args.foreign, logs)
    require(isinstance(original['review'].get('policy'), dict) and
            canonical(original['review']['policy']) == canonical(case.get('acceptance_policy')),
            'Original target policy is missing or differs')
    require(any(row.get('case') == args.selector and
                row.get('identities', {}).get('conversation_id') == original['claim']['identities']['conversation_id']
                for row in original['collection']['observations']), 'Original target selector is not bound to raw evidence')
    from scripts.real_machine_acceptance import evaluate_collected
    base = evaluate_collected(case, original['claim'], original['collection'])
    reviewed = evaluate_collected(case, original['claim'], original['collection'], foreign_ownership=token)
    # Never let attribution clear any earlier business/specialized audit finding.
    preserved = set(original['review'].get('reasons', [])) - {'unattributed_process_errors'}
    reviewed['reasons'] = sorted(set(reviewed['reasons']) | preserved)
    if original['review'].get('status') == 'failed':
        reviewed['status'] = 'failed'
    elif reviewed['reasons'] and reviewed['status'] != 'failed':
        reviewed['status'] = 'needs_review'
    report = {'mode': 'independent_existing_execution_ownership_review', 'business_execution_verified': False,
              'selector': args.selector, 'original_status': original['review'].get('status'),
              'original_policy_sha256': canonical(case.get('acceptance_policy')), 'manifest_sha256': digest(case_raw),
              'unmodified_replay': base, 'acceptance': reviewed, 'ownership': proof,
              'reviewer_source_sha256': digest(Path(__file__).read_bytes()),
              'evaluator_source_sha256': digest(Path(__file__).with_name('real_machine_acceptance.py').read_bytes())}
    require(args.output.parent.is_dir(), 'Private output directory must already exist')
    raw = (json.dumps(report, ensure_ascii=False, indent=2) + '\n').encode()
    require(len(raw) <= MAX_FILE, 'Review output exceeds bound')
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({'selector': args.selector, 'acceptance': reviewed, 'report_sha256': digest(raw),
                      'foreign_observations': len(proof['verified_observations']), 'business_execution_verified': False}))


if __name__ == '__main__':
    # Keep the host token's class identity canonical under ``python -m``.
    from scripts.review_recorded_ownership import main
    main()
