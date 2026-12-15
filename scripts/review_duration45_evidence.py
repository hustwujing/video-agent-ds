"""Offline, bounded re-review of preserved duration45 bytes; never runs a task.

Old claims remain immutable. This report proves only the assertions actually
executed below. Missing stdout or rotation provenance prevents a full pass.
"""
import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from scripts.real_machine_acceptance import ProcessCollector
from v6_video_acceptance import wire_evidence

MAX_TOTAL = 64 * 1024**2
MAX_FILE = 8 * 1024**2
MAX_JSON = 4 * 1024**2
MAX_FILES = 32
MAX_LINES = 65536
PAGE_LINES = 512
PAGE_BYTES = 512 * 1024
LINE_BYTES = 16384
MAX_DETAILS = 256
SELECTOR = 'v6_real_video_45_seconds'


def require(value, code):
    if not value:
        raise ValueError(code)


def secure_path(root, relative):
    path = root / relative
    require(not Path(relative).is_absolute() and path.resolve() == path
            and path.is_relative_to(root), 'unsafe_evidence_path')
    return path


def checked_bytes(path, maximum):
    """Local regular files only; reject symlinks, growth and replacement."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_size <= maximum, 'file_type_or_size_limit')
        data = bytearray()
        while chunk := os.read(fd, min(65536, maximum + 1 - len(data))):
            data.extend(chunk)
            require(len(data) <= maximum, 'file_grew_over_limit')
        fields = lambda row: (row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns, row.st_ctime_ns)
        require(fields(before) == fields(os.fstat(fd)) == fields(path.lstat()), 'evidence_changed')
        return bytes(data)
    finally:
        os.close(fd)


class Archive:
    def __init__(self, root):
        self.root = Path(root).absolute()
        require(self.root.resolve() == self.root and self.root.is_dir(), 'unsafe_archive_root')
        raw = checked_bytes(secure_path(self.root, 'preservation.json'), MAX_JSON)
        self.registry_hash = hashlib.sha256(raw).hexdigest()
        registry = json.loads(raw)
        require(registry.get('failures') == [], 'preservation_failures')
        records = registry['records']
        require(isinstance(records, list) and 1 <= len(records) <= MAX_FILES, 'file_count_limit')
        self.records = {}
        total = 0
        for row in records:
            name = row['copy']
            require(name not in self.records, 'duplicate_evidence_file')
            require(type(row['bytes']) is int and 0 <= row['bytes'] <= MAX_FILE, 'file_size_limit')
            total += row['bytes']
            require(total <= MAX_TOTAL, 'archive_byte_limit')
            require(row['end_offset'] - row['start_offset'] == row['bytes']
                    and row['start_offset'] >= 0 and row['source_inode_unchanged'] is True,
                    'invalid_preserved_range')
            raw = checked_bytes(secure_path(self.root, name), MAX_FILE)
            require(len(raw) == row['bytes'] and hashlib.sha256(raw).hexdigest() == row['sha256'],
                    'preserved_digest_mismatch')
            self.records[name] = row
        self.verified_bytes = total

    def raw(self, name, maximum=MAX_JSON):
        row = self.records[name]
        raw = checked_bytes(secure_path(self.root, name), maximum)
        require(hashlib.sha256(raw).hexdigest() == row['sha256'], 'evidence_changed_after_verification')
        return raw

    def json(self, name):
        return json.loads(self.raw('original-artifacts/' + name))


def scan_pages(raw, source, *, start_offset=0, cutoff=None, callback=None):
    """Every original line is hashed; post-suite lines are separately excluded.

    Each independent collector sees at most 512 lines / 512 KiB. No observations
    are recombined into an oversized public collection or relabelled complete.
    """
    require(len(raw) <= MAX_FILE, 'scan_file_limit')
    pages, errors, excluded = [], [], []
    missing = set()
    offset = start_offset
    page = []
    page_size = 0
    line_count = 0
    error_count = 0
    excluded_count = 0
    observations = 0

    def flush():
        nonlocal page, page_size, error_count, observations
        if not page:
            return
        collector = ProcessCollector()
        collector.add_source(source, 'journal')
        block = b''.join(item[1] for item in page)
        collector.feed(source, block)
        collector.finish_source(source)
        report = collector.report()
        missing.update(report['missing'])
        observations += len(report['observations'])
        for observed in report['observations']:
            original = page[observed['line'] - 1]
            if observed['signals']:
                error_count += 1
                if len(errors) < MAX_DETAILS:
                    errors.append({**observed, 'absolute_offset': original[0]})
                else:
                    missing.add('error_detail_limit')
        pages.append({'source': source, 'start_offset': page[0][0],
                      'end_offset': page[-1][0] + len(page[-1][1]),
                      'records': len(page), 'bytes': len(block),
                      'sha256': hashlib.sha256(block).hexdigest(),
                      'observations': len(report['observations']),
                      'complete': not report['missing'] and report['sources'][0]['complete']})
        page, page_size = [], 0

    # splitlines is bounded by the per-file byte cap, not an unbounded file read.
    for line in raw.splitlines(keepends=True):
        line_count += 1
        require(line_count <= MAX_LINES and len(line) <= LINE_BYTES, 'line_count_or_size_limit')
        if not line.endswith(b'\n'):
            missing.add('partial_original_line')
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            row = None
        if cutoff is not None:
            ts = row.get('ts') if isinstance(row, dict) else None
            if type(ts) not in (float, int) or not math.isfinite(ts):
                missing.add('supplemental_timestamp_unbound')
            elif ts > cutoff:
                flush()
                excluded_count += 1
                require(excluded_count <= MAX_DETAILS, 'excluded_detail_limit')
                excluded.append({'absolute_offset': offset, 'bytes': len(line),
                                 'sha256': hashlib.sha256(line).hexdigest(), 'ts': ts})
                offset += len(line)
                continue
        if page and (len(page) >= PAGE_LINES or page_size + len(line) > PAGE_BYTES):
            flush()
        page.append((offset, line))
        page_size += len(line)
        if callback is not None and isinstance(row, dict):
            callback(row, {'source': source, 'absolute_offset': offset,
                           'sha256': hashlib.sha256(line).hexdigest()})
        offset += len(line)
    flush()
    return {'pages': pages, 'records': line_count, 'observations': observations,
            'errors': errors, 'error_count': error_count, 'excluded': excluded,
            'excluded_count': excluded_count, 'missing': sorted(missing)}


def review(root):
    archive = Archive(root)
    business = archive.json('duration45.json')
    runner = archive.json('runner.json')
    collection = archive.json('duration45.evidence/collection.json')
    claim = archive.json('duration45.evidence/claim.json')
    original_review = archive.json('duration45.evidence/review.json')
    pool = archive.json('duration45.evidence/media-pool.json')
    require(business['case'] == SELECTOR and len(business['jobs']) == 1
            and len(runner['suites']) == 1, 'wrong_case_scope')
    suite = next(iter(runner['suites'].values()))
    cutoff = suite['finished_epoch']
    require(type(cutoff) in (int, float) and math.isfinite(cutoff), 'invalid_suite_end')
    job = business['jobs'][0]
    expected = job['wire_expected']
    identities = {'conversation_id': business['conversation_id'], 'turn_id': business['fixture']['tid'],
                  'job_id': job['job_id'], 'request_key': expected['request_key'],
                  'provider_job_id': expected['task_id']}
    pages, errors, excluded, checks = [], [], [], []
    missing, violations = set(), set()
    lifecycle = Counter()
    wire_rows, lifecycle_refs = [], []

    def assertion(name, action):
        try:
            data = action()
        except (AssertionError, ValueError, KeyError, TypeError, IndexError):
            violations.add(name)
            checks.append({'name': name, 'passed': False})
        else:
            checks.append({'name': name, 'passed': True, 'data': data})

    def observe(row, reference):
        if row.get('job_id') != identities['job_id']:
            # Foreign errors are still collected below; no identity-based waiver.
            return
        for field in ('conversation_id', 'request_key', 'provider_job_id'):
            if row.get(field) is not None and row[field] != identities[field]:
                violations.add('original_job_identity_changed')
        event = row.get('event', '')
        if event in ('job.start', 'job.end', 'provider.submit.start', 'provider.submit.end',
                     'provider.wait.start', 'provider.wait.end', 'updream.generate.invoked'):
            lifecycle[event] += 1
            if event not in ('job.start', 'provider.wait.start', 'provider.wait.end'):
                require(len(lifecycle_refs) < MAX_DETAILS, 'lifecycle_detail_limit')
                lifecycle_refs.append({**reference, 'event': event, 'status': row.get('status')})
        if event == 'job.end' and row.get('status') != 'completed':
            violations.add('original_job_not_completed')
        if event in ('updream.generate.invoked', 'provider.submit.end'):
            require(len(wire_rows) < 16, 'wire_record_limit')
            wire_rows.append({**row, '_line_sha256': reference['sha256']})

    scanned_bytes = 0
    observed_error_count = 0
    for index in range(5):
        sid = 'service_log_' + str(index if index < 4 else 2)
        name = ('original-ranges/' if index < 4 else 'current-file-snapshots/') + sid + '.raw.log'
        record = archive.records[name]
        if index < 4:
            original = next(row for row in collection['sources'] if row['source_id'] == sid)
            require(all(record[key] == original[key] for key in
                        ('inode', 'device', 'start_offset', 'end_offset', 'bytes', 'sha256')),
                    'original_collection_range_mismatch')
        raw = archive.raw(name, MAX_FILE)
        scanned_bytes += len(raw)
        result = scan_pages(raw, sid if index < 4 else 'media_successor',
                            start_offset=record['start_offset'], cutoff=cutoff if index == 4 else None,
                            callback=observe)
        pages.extend(result['pages'])
        errors.extend(result['errors'])
        observed_error_count += result['error_count']
        excluded.extend(result['excluded'])
        missing.update(result['missing'])
    require(len(errors) <= MAX_DETAILS, 'global_error_detail_limit')
    old = archive.records['original-ranges/service_log_2.raw.log']
    new = archive.records['current-file-snapshots/service_log_2.raw.log']

    def rotation():
        require(old['device'] == new['device'] and old['inode'] != new['inode']
                and old['source'] == new['source'] + '.1' and new['start_offset'] == 0
                and old['end_offset'] == old['source_size_before'] == old['source_size_after'],
                'rotation_boundary_mismatch')
        return {'old_inode': old['inode'], 'successor_inode': new['inode'],
                'old_end_offset': old['end_offset'], 'successor_start_offset': 0}
    assertion('preserved_rotation_boundary_consistent', rotation)
    # Non-atomic preservation lacks a rotation manifest. A plausible adjacency
    # is useful evidence, but not a proof that no generation was overwritten.
    missing.add('rotation_chain_not_independently_attested')

    def lifecycle_check():
        require(lifecycle['job.start'] > 0 and lifecycle['job.end'] == 1
                and lifecycle['provider.submit.start'] == lifecycle['provider.submit.end'] == 1
                and lifecycle['provider.wait.start'] == lifecycle['provider.wait.end'] > 0,
                'original_lifecycle_counts_mismatch')
        return dict(lifecycle)
    assertion('original_lifecycle_in_retained_bytes', lifecycle_check)

    def wire_check():
        proof = wire_evidence(wire_rows, [expected])
        require(proof['complete'], 'original_wire_incomplete')
        require(expected['duration'] == 45 and expected['ref_images'] == [], 'wrong_duration45_request')
        return proof
    assertion('single_original_45_second_wire_in_retained_bytes', wire_check)

    assertion_raw = archive.raw('original-artifacts/duration45.evidence/assertions.ndjson')
    assertion_scan = scan_pages(assertion_raw, 'original_assertions')
    pages.extend(assertion_scan['pages'])
    errors.extend(assertion_scan['errors'])
    observed_error_count += assertion_scan['error_count']
    missing.update(assertion_scan['missing'])
    original_assertions = [json.loads(line) for line in assertion_raw.splitlines()]

    def tools_check():
        calls = {}
        for row in original_assertions:
            require(row.get('case') == SELECTOR and all(row.get(key) == identities[key]
                    for key in ('conversation_id', 'turn_id')), 'assertion_identity_mismatch')
            if row.get('event') in ('tool.start', 'tool.end'):
                calls.setdefault(row['call_id'], []).append(row)
        require(len(calls) == 2 and len(claim['tool_routing']['calls']) == 2, 'tool_count_mismatch')
        operations = set()
        for call_id, rows in calls.items():
            require(len(rows) == 2 and [row['event'] for row in rows] == ['tool.start', 'tool.end']
                    and rows[0]['operation'] == rows[1]['operation']
                    and rows[0]['outcome'] == 'started' and rows[1]['outcome'] == 'completed'
                    and rows[1]['result_count'] == 1, 'tool_pair_mismatch')
            expected_category = {'Canary.generate': 'original_video_verified',
                                 'close_owned_video_fixture': 'owned_cleanup_completed'}[rows[0]['operation']]
            require(rows[1]['result_category'] == expected_category, 'tool_result_category_mismatch')
            claimed = [row for row in claim['tool_routing']['calls'] if row['id'] == call_id]
            refs = [hashlib.sha256(line).hexdigest() for line in assertion_raw.splitlines(keepends=True)
                    if json.loads(line).get('call_id') == call_id]
            require(len(claimed) == 1 and claimed[0]['observation_refs'] == refs, 'original_claim_tool_refs_mismatch')
            operations.add(rows[0]['operation'])
        require(operations == {'Canary.generate', 'close_owned_video_fixture'}, 'unexpected_tool_path')
        return {'calls': 2, 'completed': 2}
    assertion('original_tool_calls_and_claim_references', tools_check)

    def claims_check():
        assertion_rows = [row for row in original_assertions if row.get('event') == 'case.assertion']
        require(len(assertion_rows) == 3, 'original_assertion_count_mismatch')
        for row in assertion_rows:
            original_line = [line for line in assertion_raw.splitlines(keepends=True)
                             if json.loads(line) == row]
            declared = claim['tool_routing']['checks'][row['operation']]
            require(len(original_line) == 1 and declared['observation_refs'] ==
                    [hashlib.sha256(original_line[0]).hexdigest()], 'original_assertion_ref_mismatch')
            require(declared['passed'] is (True if row['outcome'] == 'passed' else None),
                    'original_assertion_result_mismatch')
        outer_sources = {row['source_id']: row for row in suite['collection']['sources']}
        for source in collection['sources']:
            if source['source_id'].startswith('service_log_'):
                require(outer_sources[source['source_id']] == source, 'inner_outer_capture_mismatch')
        require(suite['returncode'] == 0 and suite['timed_out'] is False
                and suite['selector_outcomes'].get(SELECTOR) is True,
                'outer_business_execution_mismatch')
        require(len(suite['acceptance']) == 1 and
                next(iter(suite['acceptance'].values()))['status'] == original_review['status'],
                'inner_outer_status_mismatch')
        return {'original_assertions': 3, 'matching_service_sources': 4}
    assertion('inner_outer_original_evidence_consistent', claims_check)

    def business_check():
        receipt_name = 'original-artifacts/duration45.provider-receipts/' + Path(job['lookup_receipt']['path']).name
        receipt = archive.records[receipt_name]
        require(receipt['sha256'] == job['lookup_receipt']['sha256']
                and receipt['bytes'] == job['lookup_receipt']['bytes'], 'lookup_receipt_digest_mismatch')
        require(job['verified'] is True and job['state'] == 'completed'
                and business['business_passed'] is True and business['cleanup_complete'] is True
                and job['artifact']['full_decode'] is True
                and abs(job['artifact']['duration_seconds'] - 45) < 1
                and job['provider_request_key'] == expected['request_key']
                and job['provider_task_id'] == expected['task_id'], 'original_business_proof_mismatch')
        return {'prior_full_decode': True, 'prior_cleanup_complete': True,
                'artifact_sha256': job['artifact']['sha256'], 'lookup_sha256': receipt['sha256']}
    assertion('original_business_record_crosschecked_not_reexecuted', business_check)

    def pool_check():
        require(pool['complete'] is True and pool['before'] == pool['after']
                and pool['before']['expected_count'] == len(pool['before']['supervisors']) == 2,
                'original_media_pool_changed')
        return {'workers': 2}
    assertion('original_media_pool_snapshot_consistent', pool_check)
    stdout = next(row for row in suite['collection']['sources'] if row['source_id'] == 'process_output')
    # Raw stdout was not retained in this preservation protocol. The outer
    # collection's digest and complete flag cannot recreate or independently scan it.
    missing.add('original_stdout_bytes_unavailable')
    original_outcomes = {row['operation']: row.get('outcome') for row in original_assertions
                         if row.get('event') == 'case.assertion'}
    if any(value != 'passed' for value in original_outcomes.values()) or len(original_outcomes) != 3:
        missing.add('original_runtime_assertions_not_passed')
    if observed_error_count:
        # There is no expected error policy or trusted foreign-ownership registry.
        # Any actual signal remains a failure; no errors are filtered by cid.
        violations.add('actual_process_error_in_retained_bytes')
    return {'schema_version': 1, 'scope': 'offline_original_duration45_paged_review',
            'status': 'failed' if violations else 'needs_review' if missing else 'passed',
            'business_reexecuted': False, 'online_sql_calls': 0, 'remote_calls': 0,
            'preservation_sha256': archive.registry_hash, 'verified_archive_bytes': archive.verified_bytes,
            'implementation_sha256': {name: hashlib.sha256(checked_bytes(ROOT / name, MAX_JSON)).hexdigest()
                for name in ('scripts/review_duration45_evidence.py', 'scripts/real_machine_acceptance.py',
                             'tests/v6_video_acceptance.py')},
            'artifact_refs': {name: row['sha256'] for name, row in archive.records.items()},
            'identities': identities, 'suite_cutoff_epoch': cutoff, 'scanned_service_bytes': scanned_bytes,
            'pages': pages, 'excluded_after_suite': excluded, 'errors': errors,
            'observed_error_count': observed_error_count,
            'assertions': checks, 'lifecycle_refs': lifecycle_refs,
            'original_review': original_review, 'original_assertion_outcomes': original_outcomes,
            'original_stdout_metadata_only': stdout, 'missing': sorted(missing),
            'violations': sorted(violations),
            'limits': {'total_archive_bytes': MAX_TOTAL, 'file_bytes': MAX_FILE,
                       'page_records': PAGE_LINES, 'page_bytes': PAGE_BYTES,
                       'line_bytes': LINE_BYTES, 'files': MAX_FILES}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preserved', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='New private report; must not exist')
    args = parser.parse_args()
    os.umask(0o077)
    require(not args.output.absolute().is_relative_to(args.preserved.absolute()), 'output_must_not_modify_archive')
    result = review(args.preserved)
    encoded = (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode()
    require(len(encoded) <= MAX_JSON, 'report_size_limit')
    with args.output.open('xb') as stream:
        stream.write(encoded)
    print(json.dumps({'status': result['status'], 'pages': len(result['pages']),
                      'observed_errors': result['observed_error_count'], 'missing': result['missing'],
                      'report_sha256': hashlib.sha256(encoded).hexdigest()}))
    return {'passed': 0, 'failed': 1, 'needs_review': 2}[result['status']]


if __name__ == '__main__':
    sys.exit(main())
