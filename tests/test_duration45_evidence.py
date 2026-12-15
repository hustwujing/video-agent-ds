"""Offline component fixtures, not new paid/real-machine Case identities."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.review_duration45_evidence import Archive, LINE_BYTES, review, scan_pages, secure_path


def encode(row):
    return (json.dumps(row, sort_keys=True) + '\n').encode()


class Duration45Evidence(unittest.TestCase):
    def test_errors_after_4096_are_observed_without_changing_collector_limit(self):
        raw = encode({'event': 'job.start'}) * 4200
        raw += encode({'event': 'job.end', 'status': 'failed', 'job_id': 'original'})
        result = scan_pages(raw, 'owned')
        self.assertEqual(result['observations'], 4201)
        self.assertEqual(result['error_count'], 1)
        self.assertEqual(result['errors'][0]['identities']['job_id'], 'original')
        self.assertEqual(result['missing'], [])
        self.assertTrue(all(page['records'] <= 512 and page['bytes'] <= 512 * 1024
                            and page['complete'] for page in result['pages']))

    def test_foreign_errors_are_not_waived_and_cutoff_is_exact(self):
        rows = [{'event': 'work.failed', 'conversation_id': 'foreign', 'ts': 2},
                {'event': 'work.failed', 'conversation_id': 'original', 'ts': 3},
                {'event': 'work.failed', 'ts': 3.001}]
        raw = b''.join(encode(row) for row in rows)
        result = scan_pages(raw, 'role', start_offset=100, cutoff=3)
        self.assertEqual(result['error_count'], 2)
        self.assertEqual(result['excluded_count'], 1)
        self.assertEqual(result['excluded'][0]['sha256'], hashlib.sha256(encode(rows[-1])).hexdigest())
        self.assertEqual(result['excluded'][0]['absolute_offset'], 100 + sum(map(lambda x: len(encode(x)), rows[:2])))
        self.assertEqual(result['errors'][0]['identities']['conversation_id'], 'foreign')

    def test_missing_timestamp_and_partial_line_remain_gaps(self):
        result = scan_pages(b'{"event":"work.failed"}', 'supplement', cutoff=1)
        self.assertEqual(result['excluded_count'], 0)
        self.assertIn('supplemental_timestamp_unbound', result['missing'])
        self.assertIn('partial_original_line', result['missing'])
        self.assertEqual(result['error_count'], 1)
        with self.assertRaisesRegex(ValueError, 'line_count_or_size_limit'):
            scan_pages(b'x' * (LINE_BYTES + 1), 'oversized')

    def test_malformed_json_is_not_zero_error_certification(self):
        result = scan_pages(b'{bad json}\n', 'source')
        self.assertIn('malformed_structured_log', result['missing'])
        self.assertFalse(result['pages'][0]['complete'])

    def test_error_detail_budget_keeps_actual_count_and_gap(self):
        result = scan_pages(encode({'event': 'work.failed'}) * 300, 'source')
        self.assertEqual(result['error_count'], 300)
        self.assertEqual(len(result['errors']), 256)
        self.assertIn('error_detail_limit', result['missing'])

    def fixture(self, root):
        cid, tid, jid, key, task = 'conversation', 'turn', 'job', 'request', 'provider'
        ids = {'conversation_id': cid, 'turn_id': tid}
        expected = {'job_id': jid, 'request_key': key, 'task_id': task, 'duration': 45,
                    'generate_type': 't2v', 'ref_images': [], 'params_bytes': 162, 'params_sha256': 'a' * 64}
        scope = {**ids, 'job_id': jid, 'request_key': key, 'provider_job_id': task, 'ts': 1}
        rows = [{**scope, 'event': event} for event in ('job.start', 'provider.submit.start')]
        rows += [{**scope, 'event': 'updream.generate.invoked', 'duration': 45, 'generate_type': 't2v',
                  'ref_images_sha256': [], 'ref_images_order_sha256': hashlib.sha256(b'[]').hexdigest(),
                  'ref_images_count': 0, 'params_bytes': 162, 'params_sha256': 'a' * 64,
                  'invocation_state': 'returned'},
                 {**scope, 'event': 'provider.submit.end', 'status': 'accepted'},
                 {**scope, 'event': 'provider.wait.start'}]
        successor = [{**scope, 'ts': 2, 'event': 'provider.wait.end', 'status': 'completed'},
                     {**scope, 'ts': 2, 'event': 'job.end', 'status': 'completed'},
                     {'ts': 4, 'event': 'outside.failed'}]
        calls, assertion_rows, claim_checks = [], [], {}
        for number, (operation, category) in enumerate((('Canary.generate', 'original_video_verified'),
                                                       ('close_owned_video_fixture', 'owned_cleanup_completed'))):
            pair = [{'case': 'v6_real_video_45_seconds', **ids, 'call_id': str(number),
                     'operation': operation, 'event': 'tool.start', 'outcome': 'started'},
                    {'case': 'v6_real_video_45_seconds', **ids, 'call_id': str(number),
                     'operation': operation, 'event': 'tool.end', 'outcome': 'completed',
                     'result_category': category, 'result_count': 1}]
            calls.append({'id': str(number), 'observation_refs': [hashlib.sha256(encode(row)).hexdigest() for row in pair]})
            assertion_rows.extend(pair)
        for name in ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved'):
            row = {'case': 'v6_real_video_45_seconds', **ids, 'operation': name,
                   'event': 'case.assertion', 'outcome': 'not_checked'}
            assertion_rows.append(row)
            claim_checks[name] = {'passed': None, 'observation_refs': [hashlib.sha256(encode(row)).hexdigest()]}
        contents = {}
        def put(name, raw, **overrides):
            contents[name] = (raw, overrides)
        sources = []
        for index in range(4):
            raw = b''.join(encode(row) for row in rows) if index == 2 else b''
            source = {'source_id': f'service_log_{index}', 'inode': 10 + index, 'device': 1,
                      'start_offset': 100, 'end_offset': 100 + len(raw), 'bytes': len(raw),
                      'sha256': hashlib.sha256(raw).hexdigest()}
            sources.append(source)
            put(f'original-ranges/service_log_{index}.raw.log', raw,
                **{key: value for key, value in source.items() if key != 'source_id'},
                source='/owned/media.log.1' if index == 2 else '/owned/role.log')
        put('current-file-snapshots/service_log_2.raw.log', b''.join(encode(row) for row in successor),
            source='/owned/media.log', inode=99, device=1)
        receipt = b'{"status":"completed"}\n'
        put('original-artifacts/duration45.provider-receipts/receipt.json', receipt)
        job = {'job_id': jid, 'wire_expected': expected, 'verified': True, 'state': 'completed',
               'provider_request_key': key, 'provider_task_id': task,
               'lookup_receipt': {'path': '/prior/receipt.json', 'bytes': len(receipt),
                                  'sha256': hashlib.sha256(receipt).hexdigest()},
               'artifact': {'sha256': 'b' * 64, 'full_decode': True, 'duration_seconds': 45}}
        business = {'case': 'v6_real_video_45_seconds', 'conversation_id': cid, 'fixture': {'tid': tid},
                    'jobs': [job], 'business_passed': True, 'cleanup_complete': True}
        original_review = {'status': 'needs_review'}
        suite = {'finished_epoch': 3, 'returncode': 0, 'timed_out': False,
                 'selector_outcomes': {'v6_real_video_45_seconds': True},
                 'acceptance': {'case': original_review},
                 'collection': {'sources': sources + [{'source_id': 'process_output', 'sha256': 'c' * 64}]}}
        data = {'duration45.json': business, 'runner.json': {'suites': {'run': suite}},
                'duration45.evidence/collection.json': {'sources': sources},
                'duration45.evidence/claim.json': {'tool_routing': {'calls': calls, 'checks': claim_checks}},
                'duration45.evidence/review.json': original_review,
                'duration45.evidence/media-pool.json': {'complete': True,
                    **{key: {'expected_count': 2, 'supervisors': [{'pid': 1}, {'pid': 2}]} for key in ('before', 'after')}}}
        for name, value in data.items():
            put('original-artifacts/' + name, encode(value))
        put('original-artifacts/duration45.evidence/assertions.ndjson', b''.join(map(encode, assertion_rows)))
        records = []
        for name, (raw, overrides) in contents.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            row = {'copy': name, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                   'start_offset': 0, 'end_offset': len(raw), 'source_inode_unchanged': True,
                   'source_size_before': len(raw), 'source_size_after': len(raw), **overrides}
            row['source_size_before'] = row['source_size_after'] = row['end_offset']
            records.append(row)
        (root / 'preservation.json').write_bytes(encode({'records': records, 'failures': []}))
        return rows

    def test_full_offline_review_keeps_runtime_and_stdout_gaps(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
            result = review(root)
            self.assertEqual(result['status'], 'needs_review')
            self.assertTrue(all(row['passed'] for row in result['assertions']), result['assertions'])
            self.assertEqual(len(result['excluded_after_suite']), 1)
            self.assertEqual(result['errors'], [])
            self.assertIn('original_stdout_bytes_unavailable', result['missing'])
            self.assertEqual(before, {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()})

    def mutate_source(self, root, extra):
        name = 'current-file-snapshots/service_log_2.raw.log'
        raw = (root / name).read_bytes() + encode(extra)
        (root / name).write_bytes(raw)
        registry = json.loads((root / 'preservation.json').read_bytes())
        row = next(row for row in registry['records'] if row['copy'] == name)
        row.update(bytes=len(raw), end_offset=len(raw), source_size_before=len(raw), source_size_after=len(raw),
                   sha256=hashlib.sha256(raw).hexdigest())
        (root / 'preservation.json').write_bytes(encode(registry))

    def test_duplicate_submit_and_identity_change_fail(self):
        for kind in ('duplicate', 'identity'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                rows = self.fixture(root)
                extra = next(row for row in rows if row['event'] == 'updream.generate.invoked').copy()
                if kind == 'identity':
                    extra.update(event='progress', conversation_id='wrong')
                self.mutate_source(root, extra)
                result = review(root)
                self.assertEqual(result['status'], 'failed')
                self.assertTrue(result['violations'])

    def test_foreign_error_fails_whole_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            self.mutate_source(root, {'event': 'job.end', 'status': 'failed', 'job_id': 'foreign', 'ts': 2})
            result = review(root)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(len(result['errors']), 1)

    def test_digest_tampering_symlink_and_escape_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            path = root / 'original-artifacts/duration45.json'
            path.write_bytes(path.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'preserved_digest_mismatch'):
                Archive(root)
            with self.assertRaisesRegex(ValueError, 'unsafe_evidence_path'):
                secure_path(root, '../escape')
            alias = root / 'alias'
            alias.symlink_to(path)
            with self.assertRaisesRegex(ValueError, 'unsafe_evidence_path'):
                secure_path(root, 'alias')


if __name__ == '__main__':
    unittest.main()
