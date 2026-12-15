"""Real local files and collector replay; no SQL, network or cloud execution."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import real_machine_acceptance as audit
from scripts import review_recorded_ownership as replay


def encoded(value):
    return (json.dumps(value, sort_keys=True) + '\n').encode()


class RecordedOwnership(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log = self.root / 'shared.log'
        self.target = self.root / 'target'; self.target.mkdir()
        self.foreign = self.root / 'foreign'; self.foreign.mkdir()
        self.ids = {key: str(index) * 32 for index, key in enumerate(replay.IDENTITIES, 1)}
        self.owned = {key: str(index) * 32 for index, key in enumerate(replay.IDENTITIES, 5)}
        self.policy = {'schema_version': 1, 'log_phases': ['execution'], 'expected_errors': [], 'agent_required': False}
        self.case = {'selector': 'target', 'acceptance_policy': self.policy}
        self.errors = [{**self.ids, 'event': name, 'status': 'failed',
                        'error_code': 'actual_reference_failure', 'error_phase': 'execution'}
                       for name in ('cli.end', 'cli.failed', 'job.result.prepared', 'job.end')]
        self.build()

    def build(self, extras=(), *, repeated=False):
        prefix = encoded({'event': 'job.start', **self.owned})
        foreign_bytes = b''.join(encoded(row) for row in self.errors)
        raw = prefix + foreign_bytes + b''.join(encoded(row) for row in extras)
        if repeated:
            raw += foreign_bytes
        self.log.write_bytes(raw)
        self.write_snapshot(self.target, 'target', self.owned, 0, len(raw))
        begin = len(raw) - len(foreign_bytes) if repeated else len(prefix)
        self.write_snapshot(self.foreign, 'reference', self.ids, begin, begin + len(foreign_bytes))

    def write_snapshot(self, root, selector, ids, start, end):
        collector = audit.ProcessCollector()
        info = self.log.stat()
        raw = self.log.read_bytes()[start:end]
        collector.add_source('service_log_0', 'journal', device=info.st_dev, inode=info.st_ino,
                             path_sha256=replay.digest(os.fsencode(str(self.log.absolute()))),
                             start_offset=start, end_offset=end, captured_end_offset=end, available_bytes=len(raw))
        collector.feed('service_log_0', raw); collector.finish_source('service_log_0')
        assertions = encoded({'event': 'case.phase', 'case': selector, 'phase': 'execution', **ids})
        collector.add_source('audit_assertions', 'sql_receipts')
        collector.feed('audit_assertions', assertions); collector.finish_source('audit_assertions')
        (root / 'assertions.ndjson').write_bytes(assertions)
        sources = [{'source_id': name} for name in ('service_log_0', 'audit_assertions')]
        claim = {'schema_version': 1, 'collection_scope': 'distributed', 'identities': {'conversation_id': ids['conversation_id']},
                 'process_logs': {'complete': True, 'sources': sources, 'phases': ['execution'],
                                  'phase_refs': {'execution': [replay.digest(assertions)]}, 'errors': []},
                 'tool_routing': {'complete': True, 'sources': sources, 'mode': 'not_applicable', 'agent_calls': 0,
                                  'reason': 'local attribution fixture without Agent', 'absence_asserted': True}}
        collection = collector.report()
        receipts = {'conversation_id': ids['conversation_id'],
                    'jobs': [{'id': ids['job_id'], 'conversation_id': ids['conversation_id'], 'turn_id': ids['turn_id'],
                              'kind': 'reference_discover' if selector == 'reference' else 'agent_edit',
                              'status': 'failed' if selector == 'reference' else 'completed'}],
                    'turns': [{'id': ids['turn_id'], 'conversation_id': ids['conversation_id'], 'trace_id': ids['trace_id']}]}
        for name, value in (('collection', collection), ('claim', claim), ('sql-receipts', receipts)):
            (root / (name + '.json')).write_bytes(encoded(value))
        review = audit.evaluate_collected({'selector': selector, 'acceptance_policy': self.policy}, claim, collection)
        review.update(policy=self.policy, **{name + '_sha256': replay.digest((root / (name + '.json')).read_bytes())
                                           for name in ('collection', 'claim')})
        (root / 'review.json').write_bytes(encoded(review))

    def verify(self):
        return replay.verify(self.target, [self.foreign], {'service_log_0': self.log})

    def change(self, root, name, mutate):
        path = root / (name + '.json'); value = json.loads(path.read_bytes()); mutate(value)
        path.write_bytes(encoded(value))
        if name in ('collection', 'claim'):
            self.change(root, 'review', lambda row: row.update({name + '_sha256': replay.digest(path.read_bytes())}))

    def test_exact_foreign_errors_reaudit_without_removing_any_observation(self):
        before = {str(p): p.read_bytes() for root in (self.target, self.foreign) for p in root.iterdir()}
        token, original, proof = self.verify()
        collection = deepcopy(original['collection'])
        base = audit.evaluate_collected(self.case, original['claim'], collection)
        result = audit.evaluate_collected(self.case, original['claim'], collection, foreign_ownership=token)
        self.assertEqual(base['status'], 'needs_review')
        self.assertEqual(result['status'], 'passed', result)
        self.assertEqual(len(proof['verified_observations']), 4)
        self.assertEqual(collection, original['collection'])
        for path, raw in before.items(): self.assertEqual(Path(path).read_bytes(), raw)
        foreign_review = json.loads((self.foreign / 'review.json').read_bytes())
        self.assertEqual(foreign_review['status'], 'failed')
        self.assertEqual(foreign_review['observed_errors'], 4)

    def test_changed_line_sha_and_identity_cannot_be_authorized_by_rehashing_snapshot(self):
        for field in ('sha256', *replay.IDENTITIES):
            with self.subTest(field=field):
                self.build()
                def mutate(row):
                    error = next(item for item in row['observations'] if item['signals'])
                    if field == 'sha256': error[field] = '0' * 64
                    else: error['identities'][field] = 'a' * 32
                self.change(self.foreign, 'collection', mutate)
                with self.assertRaisesRegex(ValueError, 'projection'):
                    self.verify()

    def test_modified_range_or_missing_source_fails_closed(self):
        self.change(self.foreign, 'collection', lambda row: row['sources'][0].update(start_offset=0))
        with self.assertRaisesRegex(ValueError, 'range'): self.verify()
        self.build()
        self.change(self.foreign, 'collection', lambda row: row['sources'][0].update(complete=False))
        with self.assertRaisesRegex(ValueError, 'gap'): self.verify()
        self.build()
        self.log.unlink()
        with self.assertRaises(FileNotFoundError): self.verify()

    def test_identical_bytes_at_different_absolute_offset_are_not_same_event(self):
        self.build(repeated=True)
        with self.assertRaisesRegex(ValueError, 'offset or bytes'): self.verify()

    def test_exact_sql_job_and_turn_must_exist_in_independent_snapshot(self):
        for field in ('id', 'conversation_id', 'turn_id', 'status'):
            with self.subTest(field=field):
                self.build()
                self.change(self.foreign, 'sql-receipts', lambda row: row['jobs'][0].update({field: 'a' * 32}))
                with self.assertRaisesRegex(ValueError, 'SQL job ownership'): self.verify()
        self.build()
        self.change(self.foreign, 'sql-receipts', lambda row: row.update(jobs=[]))
        with self.assertRaisesRegex(ValueError, 'SQL job ownership'): self.verify()

    def test_case_self_reported_registry_and_label_cannot_exempt_errors(self):
        token, original, _ = self.verify()
        fake = {'verified_observations': [row['sha256'] for row in original['collection']['observations'] if row['signals']]}
        claim = {**original['claim'], 'foreign_ownership': fake}
        result = audit.evaluate_collected(self.case, claim, original['collection'], foreign_ownership=fake)
        self.assertIn('unattributed_process_errors', result['reasons'])
        self.assertIn('foreign_ownership_not_verified', result['reasons'])
        altered = deepcopy(original['collection'])
        for row in altered['observations']:
            if row['signals']: row['case'] = 'reference'
        result = audit.evaluate_collected(self.case, original['claim'], altered, foreign_ownership=token)
        self.assertIn('foreign_ownership_not_verified', result['reasons'])
        self.assertIn('unattributed_process_errors', result['reasons'])

    def test_unknown_fifth_error_stays_unattributed_and_own_error_stays_failed(self):
        for own in (False, True):
            with self.subTest(own=own):
                ids = self.owned if own else {key: 'a' * 32 for key in replay.IDENTITIES}
                self.build([{'event': 'unexpected.failed', **ids, 'error_code': 'unknown_failure'}])
                token, original, proof = self.verify()
                result = audit.evaluate_collected(self.case, original['claim'], original['collection'], foreign_ownership=token)
                self.assertEqual(len(proof['verified_observations']), 4)
                self.assertEqual(result['status'], 'failed' if own else 'needs_review', result)
                self.assertIn('unexplained_collected_error' if own else 'unattributed_process_errors', result['reasons'])

    def test_same_job_or_same_own_case_cannot_be_exempted(self):
        self.change(self.target, 'sql-receipts', lambda row: row['jobs'].append({
            'id': self.ids['job_id'], 'turn_id': self.ids['turn_id'], 'conversation_id': self.owned['conversation_id']}))
        token, original, proof = self.verify()
        self.assertEqual(proof['verified_observations'], [])
        result = audit.evaluate_collected(self.case, original['claim'], original['collection'], foreign_ownership=token)
        self.assertIn('unattributed_process_errors', result['reasons'])
        with self.assertRaisesRegex(ValueError, 'own-case'):
            replay.verify(self.target, [self.target], {'service_log_0': self.log})

    def test_symlink_replaced_inode_or_changed_raw_source_rejected(self):
        original = self.log.read_bytes()
        self.log.write_bytes(original.replace(b'actual_reference_failure', b'changed_reference_error!'))
        with self.assertRaises(ValueError): self.verify()
        self.build()
        original = self.log.read_bytes()
        self.log.rename(self.root / 'original-inode.log'); self.log.write_bytes(original)
        with self.assertRaisesRegex(ValueError, 'inode'): self.verify()
        self.build()
        self.log.rename(self.root / 'moved.log'); self.log.symlink_to(self.root / 'moved.log')
        with self.assertRaises(OSError): self.verify()

    def test_original_review_digest_and_snapshot_size_are_required(self):
        self.change(self.foreign, 'review', lambda row: row.update(claim_sha256='0' * 64))
        with self.assertRaisesRegex(ValueError, 'review binding'): self.verify()
        self.build()
        (self.foreign / 'claim.json').write_bytes(b' ' * (replay.MAX_FILE + 1))
        with self.assertRaisesRegex(ValueError, 'byte budget'): self.verify()

    def test_duplicate_foreign_snapshots_and_duplicate_original_lines_are_ambiguous(self):
        with self.assertRaisesRegex(ValueError, 'distinct'):
            replay.verify(self.target, [self.foreign, self.foreign], {'service_log_0': self.log})
        self.errors.append(deepcopy(self.errors[0]))
        self.build()
        with self.assertRaisesRegex(ValueError, 'Ambiguous foreign original line'): self.verify()

    def test_cli_writes_separate_exclusive_report_and_preserves_original_policies(self):
        case_path = self.root / 'manifest.json'; case_path.write_bytes(encoded({'cases': [self.case]}))
        output = self.root / 'independent.json'
        command = [sys.executable, '-m', 'scripts.review_recorded_ownership', '--target', str(self.target),
                   '--foreign', str(self.foreign), '--log', 'service_log_0=' + str(self.log),
                   '--case', str(case_path), '--selector', 'target', '--output', str(output)]
        result = subprocess.run(command, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        report = json.loads(output.read_bytes())
        self.assertEqual(report['acceptance']['status'], 'passed')
        self.assertFalse(report['business_execution_verified'])
        self.assertEqual(report['original_status'], 'needs_review')
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        before = output.read_bytes()
        again = subprocess.run(command, capture_output=True, timeout=15)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(output.read_bytes(), before)
        self.change(self.target, 'review', lambda row: row['policy'].update(expected_errors=[{'code': 'changed'}]))
        command[-1] = str(self.root / 'untrusted-policy.json')
        rejected = subprocess.run(command, capture_output=True, timeout=15)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertFalse(Path(command[-1]).exists())


if __name__ == '__main__':
    unittest.main()
