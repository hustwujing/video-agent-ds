"""Offline validator counterexamples and real local subprocess failure checks."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from run_v6_browser_contracts import OUTPUT_LIMIT, ROOT, read_transcript, static_server, verify_check


SELECTOR = 'v6_reference_source_notice_browser_contract'
EXECUTION = 'f' * 32


def sample():
    checks = [
        {'operation': 'dedicated_tools_first', 'submit_count': 0, 'result_count': 10},
        {'operation': 'no_duplicate_side_effects', 'submit_count': 0, 'result_count': 1},
        {'operation': 'original_identity_preserved', 'matched_count': 1,
         'job_id': 'partial-video', 'turn_id': 'original-turn'},
    ]
    return [{**row, 'event': 'browser.contract.assertion', 'case': SELECTOR,
             'execution_id': EXECUTION, 'outcome': 'passed'} for row in checks] + [
        {'case': SELECTOR, 'passed': True, 'fidelity': 'browser_contract', 'model_calls': 0,
         'sql_calls': 0, 'blocked_external_requests': 0, 'writes': 0, 'reads': 10}]


def encode(rows):
    return ('\n'.join(json.dumps(row) for row in rows) + '\n').encode()


class BrowserContractRunner(unittest.TestCase):
    def test_interaction_group_requires_all_responses_original_drafts_and_closed_card(self):
        selector = 'interaction_group_independent_choices'
        rows = sample()
        for row in rows:
            row['case'] = selector
        paths = ['/api/conversations/' + 'a'*32 + '/interactions/' + n*32 + '/responses' for n in '4213']
        rows[1].update(submit_count=4, result_count=4)
        rows[2].update(conversation_id='a'*32, response_paths=paths, distinct_requests=4, restored_count=4,
                       first_focus_preserved=True, superseded_readonly=True)
        rows[-1].update(writes=4)
        checks, summary = read_transcript(encode(rows), selector, EXECUTION)
        for name in checks:
            verify_check(name, checks, summary, selector)
        name = 'original_identity_preserved'
        for change in (dict(response_paths=paths[:1]*4), dict(response_paths=paths[::-1]),
                       dict(distinct_requests=3), dict(restored_count=3), dict(first_focus_preserved=False),
                       dict(superseded_readonly=False)):
            invalid = copy.deepcopy(checks)
            invalid[name].update(change)
            with self.subTest(change=change), self.assertRaises(AssertionError):
                verify_check(name, invalid, summary, selector)
        checks['no_duplicate_side_effects']['result_count'] = 1
        with self.assertRaises(AssertionError):
            verify_check('no_duplicate_side_effects', checks, summary, selector)

    def test_todos_browser_evidence_requires_actual_restore_and_original_identity(self):
        for selector, fields, writes in (
            ('child_progress_revision_history', {'conversation_id':'child-progress','child_task_id':'task-b',
                'child_revision':1,'latest_sample_restore':True,'terminal_ignored_late':True}, 0),
            ('agent_settings_builtin_drafts', {'conversation_id':'a'*32,'builtin_count':4,
                'replay_count':2,'server_restore_checked':True,'copy_only':True}, 8),
        ):
            rows = sample()
            for row in rows:row['case'] = selector
            rows[1]['submit_count'] = writes
            rows[2].update(fields)
            rows[-1]['writes'] = writes
            checks, summary = read_transcript(encode(rows), selector, EXECUTION)
            for name in checks:verify_check(name, checks, summary, selector)
            for key in fields:
                bad = copy.deepcopy(checks)
                bad['original_identity_preserved'][key] = None
                with self.subTest(selector=selector, key=key), self.assertRaises(AssertionError):
                    verify_check('original_identity_preserved',bad,summary,selector)

    def test_confirmation_requires_four_distinct_owned_paths_and_retained_stale_card(self):
        selector = 'image_video_post_exact_scope_double_submit_and_stale_confirmation'
        rows = sample()
        for row in rows:
            row['case'] = selector
        paths = ['/api/conversations/' + 'a'*32 + '/approvals/' + n*32 + '/approved' for n in '1249']
        rows[1]['submit_count'] = 4
        rows[2].update(conversation_id='a'*32, approval_paths=paths, stale_card_retained=True)
        rows[-1].update(writes=4, owned_server_closed=True)
        checks, summary = read_transcript(encode(rows), selector, EXECUTION)
        for name in checks:
            verify_check(name, checks, summary, selector)
        name = 'original_identity_preserved'
        for change in (dict(approval_paths=paths[::-1]), dict(approval_paths=paths[:1]*4),
                       dict(approval_paths=paths[:2]), dict(approval_paths=paths[:2]+[paths[2].replace('4','3'),paths[3]]),
                       dict(stale_card_retained=False), dict(conversation_id='b'*32)):
            invalid = copy.deepcopy(checks)
            invalid[name].update(change)
            with self.subTest(change=change), self.assertRaises(AssertionError):
                verify_check(name, invalid, summary, selector)

    def test_preview_original_scope_cannot_be_replaced_by_active_conversation(self):
        rows=sample()
        for row in rows:row['case']='library_preview_scope'
        rows[2].update(conversation_id='a'*32,preview_conversation_id='b'*32,scope_checks=4)
        checks,summary=read_transcript(encode(rows),'library_preview_scope',EXECUTION)
        verify_check('original_identity_preserved',checks,summary,'library_preview_scope')
        checks['original_identity_preserved']['preview_conversation_id']='a'*32
        with self.assertRaises(AssertionError):
            verify_check('original_identity_preserved',checks,summary,'library_preview_scope')

    def test_summary_alone_missing_duplicate_and_wrong_identity_rejected(self):
        original = sample()
        variants = [original[-1:], original[:-2] + original[-1:], original + [original[0]]]
        for key in ('case', 'execution_id', 'operation', 'outcome'):
            rows = copy.deepcopy(original)
            rows[0][key] = 'wrong'
            variants.append(rows)
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                read_transcript(encode(rows), SELECTOR, EXECUTION)

    def test_actual_counts_external_access_and_wrong_original_rejected(self):
        checks, summary = read_transcript(encode(sample()), SELECTOR, EXECUTION)
        for name in checks:
            verify_check(name, checks, summary, SELECTOR)
        for key in ('writes', 'model_calls', 'sql_calls', 'blocked_external_requests'):
            bad = {**summary, key: 1}
            with self.subTest(key=key), self.assertRaises(AssertionError):
                verify_check('dedicated_tools_first', checks, bad, SELECTOR)
        checks['original_identity_preserved']['job_id'] = 'another-job'
        with self.assertRaises(AssertionError):
            verify_check('original_identity_preserved', checks, summary, SELECTOR)

    def test_non_utf8_and_oversized_transcript_rejected(self):
        for raw in (b'\xff', b'x' * (OUTPUT_LIMIT + 1)):
            with self.subTest(size=len(raw)), self.assertRaises((UnicodeError, ValueError)):
                read_transcript(raw, SELECTOR, EXECUTION)

    def run_child(self, script, timeout=3):
        parent = ROOT / '.data' / 'source-migration' / 'tmp'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            code = (
                'import sys,os\nfrom pathlib import Path\n'
                'from scripts.real_machine_hooks import DirectToolEvidence\n'
                'from tests.run_v6_browser_contracts import invoke_browser\n'
                "with DirectToolEvidence('local_subprocess_counterexample', {'execution_id':'" + EXECUTION + "'}) as e:\n"
                ' e.call("actual_local_python", lambda: invoke_browser([sys.executable,"-c",' + repr(script)
                + '],dict(os.environ),Path(' + repr(directory) + ')/"node.stdout",e,timeout=' + repr(timeout)
                + '),lambda raw:{"result_category":"local_exit","actual_bytes":len(raw)})\n'
            )
            run = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env={**os.environ, 'PYTHONPATH': str(ROOT)},
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=8)
            raw = (Path(directory) / 'node.stdout').read_bytes()
            metadata = json.loads((Path(directory) / 'capture.json').read_text())
            self.assertEqual(metadata['saved_bytes'], len(raw))
            self.assertEqual(metadata['saved_sha256'], hashlib.sha256(raw).hexdigest())
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(b'"event":"tool.end"', run.stdout)
            self.assertIn(b'"outcome":"failed"', run.stdout)
            self.assertIn(b'"passed":false', run.stdout)
            return run, raw, metadata

    def test_real_subprocess_failure_preserves_original_stderr(self):
        run, raw, metadata = self.run_child('import sys;print("original failure marker",file=sys.stderr);sys.exit(7)')
        self.assertEqual(raw, b'original failure marker\n')
        self.assertIn(raw, run.stdout)
        self.assertTrue(metadata['complete'])
        self.assertEqual(metadata['bytes'], len(raw))
        self.assertEqual(metadata['sha256'], metadata['saved_sha256'])

    def test_real_subprocess_output_limit_and_timeout_cannot_pass(self):
        _, raw, metadata = self.run_child('import sys;sys.stdout.write("x"*' + str(OUTPUT_LIMIT + 1) + ')')
        self.assertEqual(len(raw), OUTPUT_LIMIT)
        self.assertFalse(metadata['complete'])
        self.assertEqual(metadata['bytes'], OUTPUT_LIMIT + 1)
        self.assertEqual(metadata['sha256'], hashlib.sha256(b'x' * (OUTPUT_LIMIT + 1)).hexdigest())
        self.assertEqual(metadata['error_code'], 'raw_evidence_limit')
        _, raw, metadata = self.run_child('import time;print("before timeout",flush=True);time.sleep(2)', timeout=.2)
        self.assertEqual(raw, b'before timeout\n')
        self.assertFalse(metadata['complete'])
        self.assertFalse(metadata['stream_complete'])
        self.assertEqual(metadata['error_code'], 'raw_evidence_stream_incomplete')

    def test_server_owns_random_loopback_port_and_closes(self):
        import socket
        from urllib.parse import urlsplit
        from urllib.request import urlopen
        with static_server() as base:
            parsed = urlsplit(base)
            self.assertEqual(parsed.hostname, '127.0.0.1')
            with urlopen(base, timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read(1024 * 1024))
        with socket.socket() as sock:
            sock.settimeout(1)
            self.assertNotEqual(sock.connect_ex(('127.0.0.1', parsed.port)), 0)


if __name__ == '__main__':
    unittest.main()
