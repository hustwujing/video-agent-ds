"""Real shipped script processes and owned SQL failure-to-director handoff."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
from shared import db, edit_diagnostics, edit_runtime, media, turns
from shared.errors import media_failure
from shared.settings import DATA


def execute(root, code):
    kit = root / 'kit'; kit.mkdir()
    for name, raw in edit_runtime.bundle()[0].items():
        (kit / name).write_bytes(raw)
    source = root / 'original.dat'; source.write_bytes(b'non-media fixture')
    (root / 'context.json').write_text(json.dumps({'inputs': [{'local_path': str(source)}]}))
    (root / 'job.json').write_text(json.dumps({'language': 'python', 'timeout': 2,
                                              'output_name': None, 'has_run': False}))
    (root / 'script').write_text(code)
    child = subprocess.run([sys.executable, '-c',
        'from pathlib import Path; import remote_worker; remote_worker.WORK_DIR=Path.cwd(); remote_worker.main()'],
        cwd=root, env={**os.environ, 'PYTHONPATH': str(kit)},
        capture_output=True, text=True, timeout=12, check=True)
    receipt = json.loads(child.stdout)
    return {'ok': receipt['exit_code'] == 0, 'exit_code': receipt['exit_code'],
            'timed_out': receipt.get('timed_out', False),
            'stderr_tail': receipt['stderr'], 'stdout_tail': receipt['stdout']}


class EditFailureProcesses(unittest.TestCase):
    def run_script(self, code):
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='edit-error-') as folder:
            return execute(Path(folder), code)

    def test_path_type_error_and_unrelated_name_error_reach_the_same_boundary(self):
        samples = [("import edit_kit\np=edit_kit.require_input()\np.replace('before','after')\n", 'TypeError', 3),
                   ("values=[13,21]\nprint(unavailable_value)\n", 'NameError', 2)]
        for code, expected, line in samples:
            with self.subTest(kind=expected):
                value = self.run_script(code)
                failure = media_failure(value, 'edit_script')
                self.assertEqual(failure.code, 'edit_python_error')
                self.assertIn(f'第 {line} 行', failure.message)
                evidence = edit_diagnostics.continuation(value)
                self.assertEqual(evidence['exception_type'], expected)
                self.assertIn(expected, evidence['stderr_tail'])
                self.assertNotIn('Traceback', db.encode(failure.public()))
                self.assertFalse(failure.retryable)

    def test_documented_string_conversion_preserves_arbitrary_input(self):
        value = self.run_script("import edit_kit\np=edit_kit.require_input()\n"
            "assert str(p).replace('original','renamed').endswith('renamed.dat')\n"
            "assert p.read_bytes()==b'non-media fixture'\nedit_kit.report({'summary':'verified'})\n")
        self.assertEqual(value['exit_code'], 0, value)
        self.assertIsNone(media_failure(value, 'edit_script'))

    def test_dynamic_selector_failure_preserves_evidence_and_execution_phase(self):
        value = self.run_script('import edit_kit\nrole="reference_document"\np=edit_kit.require_input(role=role)')
        failure = media_failure(value, 'edit_script')
        self.assertEqual((failure.code, failure.phase, failure.retryable),
                         ('edit_input_selector_invalid', 'execution', False))
        evidence = edit_diagnostics.continuation(value)
        self.assertIn('reference_document', evidence['stderr_tail'])
        self.assertNotIn('reference_document', db.encode(failure.public()))

    def test_command_and_timeout_evidence_remains_bounded_and_scrubbed(self):
        value = self.run_script("import sys,time\nprint('partial output',flush=True)\n"
            "print('password=private-canary',file=sys.stderr,flush=True)\ntime.sleep(4)\n")
        self.assertNotEqual(value['exit_code'], 0)
        evidence = edit_diagnostics.continuation(value)
        self.assertIn('partial output', evidence['stdout_tail'])
        self.assertNotIn('private-canary', db.encode(evidence))
        evidence = edit_diagnostics.continuation({'stderr_tail': '错\"\\\n\t' * 10000,
                                                  'stdout_tail': 'value ' * 20000})
        self.assertLess(len(db.encode(evidence).encode()), 4600)


class EditFailureHandoff(lab.RealMySQL):
    def fixture(self):
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED'] = '0'
        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        spec = {'input_mode': 'none', 'language': 'python', 'code': 'print(1)',
                'title': 'owned diagnostic', 'output_target': 'report', 'continue_after': True}
        submitted = media.submit(cid, lease, tid, 'edit_script', '', spec)
        job = media.claim('editing'); self.assertEqual(job['id'], submitted['job_id'])
        return job

    def result(self):
        value = {'ok': False, 'exit_code': 1, 'stderr_tail':
                 'Traceback (most recent call last):\n  File "/workspace/script", line 4, in <module>\n'
                 'TypeError: incompatible argument; password=private-canary\n'}
        failure = media_failure(value, 'edit_script')
        return {'code': failure.code, 'message': failure.message, 'error': failure.public()}, value

    def read(self, job):
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='media' LIMIT 3",
                        (job['conversation_id'],))
            callbacks = [db.decode(row['payload']) for row in cur.fetchall()]
            cur.execute('SELECT payload FROM conversation_events WHERE conversation_id=%s ORDER BY seq LIMIT 32',
                        (job['conversation_id'],))
            events = [db.decode(row['payload']) for row in cur.fetchall()]
        return callbacks, events

    def test_failed_result_and_private_callback_commit_once_across_workers(self):
        job = self.fixture(); result, value = self.result(); barrier = Barrier(2)
        def finish():
            barrier.wait(timeout=5)
            try: return media.finish(job, result=result, failed=True, script_diagnostic=value)
            except db.LeaseLost: return 'lease_lost'
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(finish) for _ in range(2)]
            self.assertEqual(sorted(f.result(timeout=15) for f in futures), ['failed', 'lease_lost'])
        callbacks, events = self.read(job)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(callbacks[0]['script_diagnostic'], edit_diagnostics.continuation(value))
        self.assertIn('TypeError', callbacks[0]['script_diagnostic']['stderr_tail'])
        self.assertNotIn('private-canary', db.encode(callbacks))
        self.assertIn('TypeError', turns.input_text({'source': 'media', 'payload': db.encode(callbacks[0])}))
        self.assertNotIn('script_diagnostic', db.encode(events))
        self.assertNotIn('Traceback', db.encode(events))

    def test_expired_lease_cannot_publish_diagnostics_or_terminal_event(self):
        job = self.fixture(); result, value = self.result()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (job['id'],))
        with self.assertRaises(db.LeaseLost):
            media.finish(job, result=result, failed=True, script_diagnostic=value)
        self.assertEqual(self.read(job)[0], [])

    def test_callback_insert_failure_rolls_back_result_events_and_quota(self):
        job = self.fixture(); result, value = self.result(); before = self.read(job)
        with patch.object(db, 'enqueue', side_effect=RuntimeError('owned transaction interruption')):
            with self.assertRaisesRegex(RuntimeError, 'owned transaction'):
                media.finish(job, result=result, failed=True, script_diagnostic=value)
        self.assertEqual(self.read(job), before)
        with db.tx() as cur:
            cur.execute('SELECT status,result,lease FROM media_jobs WHERE id=%s', (job['id'],))
            row = cur.fetchone()
        self.assertEqual((row['status'], row['result'], row['lease']), ('running', None, job['lease']))
        self.assertEqual(media.finish(job, result=result, failed=True, script_diagnostic=value), 'failed')

    def test_cancelled_and_successful_results_do_not_receive_failed_script_evidence(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                job = self.fixture(); result, value = self.result()
                if cancelled:
                    with db.tx() as cur: media.cancel(cur, job['conversation_id'], job['id'])
                outcome = media.finish(job, result=result if cancelled else {'ok': True},
                    failed=cancelled, clean=True, script_diagnostic=value)
                self.assertEqual(outcome, 'cancelled' if cancelled else 'completed')
                callbacks, _ = self.read(job)
                self.assertEqual(len(callbacks), 1)
                self.assertNotIn('script_diagnostic', callbacks[0])


if __name__ == '__main__': unittest.main(verbosity=2)
