"""Historical diagnostic decoding using fixture processes and owned SQL handoff."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
import uuid
from contextvars import copy_context
from shared import telemetry

from scripts.real_machine_hooks import DirectToolEvidence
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
    script = root / 'script'; script.write_text(code)
    env = {**os.environ, 'PYTHONPATH': str(kit), 'EDIT_CONTEXT_JSON': str(root/'context.json')}
    try:
        child = subprocess.run([sys.executable, str(script)], cwd=root, env=env,
                               capture_output=True, text=True, timeout=2)
        return {'ok': child.returncode == 0, 'exit_code': child.returncode,
                'stderr_tail': child.stderr, 'stdout_tail': child.stdout}
    except subprocess.TimeoutExpired as error:
        return {'ok': False, 'exit_code': -9, 'timed_out': True,
                'stderr_tail': (error.stderr or b'').decode(), 'stdout_tail': (error.stdout or b'').decode()}


class EditFailureProcesses(unittest.TestCase):
    def setUp(self):
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':uuid.uuid4().hex}))
        self.scripts = []
        self.results = []

    def run_script(self, code):
        def invoke():
            with tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='edit-error-') as folder:
                self.scripts.append((folder, code))
                return execute(Path(folder), code)

        def summarize(value):
            self.results.append(value)
            failure = media_failure(value, 'edit_script')
            if failure is None:
                self.assertEqual(value['exit_code'],0)
                return dict(result_category='script_success',result_count=1)
            self.assertEqual(value['exit_code'],-9 if failure.code=='edit_timeout' else 1)
            return dict(result_category='script_rejection',result_count=0,
                        failure=dict(error_code=failure.code,error_phase=failure.phase,
                                     reason=failure.code,side_effect_state=failure.side_effect_state))

        return self.trace.call('edit.local_python',invoke,summarize,injection_point=self._testMethodName)

    def tearDown(self):
        wanted = 2 if self._testMethodName=='test_path_type_error_and_unrelated_name_error_reach_the_same_boundary' else 1

        def identity():
            self.assertEqual(len({folder for folder,_ in self.scripts}),wanted)
            self.assertTrue(all(not Path(folder).exists() for folder,_ in self.scripts))
            return dict(matched_count=len(self.scripts),expected_count=wanted)

        def route():
            self.assertEqual([call['name'] for call in self.trace.calls],['edit.local_python']*wanted)
            self.assertEqual(len(self.results),wanted)
            self.assertTrue(all(row['ok']==(row['exit_code']==0) for row in self.results))
            return dict(result_count=len(self.results),expected_count=wanted)

        def unique():
            self.assertEqual(len({code for _,code in self.scripts}),wanted)
            self.assertEqual(len({call['id'] for call in self.trace.calls}),wanted)
            return dict(submit_count=len(self.scripts),expected_count=wanted)

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)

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
            "assert p.read_bytes()==b'non-media fixture'\nprint('verified')\n")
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
        # Seed an archived-protocol fixture; new submissions must reject this kind.
        jid = self.raw_job(uid, cid, tid, kind='edit_script')
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s', (db.encode({'continue_after': True}), jid))
        job = media.claim('editing'); self.assertEqual(job['id'], jid)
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
        self.failed_job = job['id']
        def finish():
            barrier.wait(timeout=5)
            with telemetry.bind(injection_point=self._testMethodName):
                try: return media.finish(job, result=result, failed=True, script_diagnostic=value)
                except db.LeaseLost: return 'lease_lost'
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(copy_context().run,finish) for _ in range(2)]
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
        self.failed_job = job['id']
        with telemetry.bind(injection_point=self._testMethodName), patch.object(
                db, 'enqueue', side_effect=RuntimeError('owned transaction interruption')):
            with self.assertRaisesRegex(RuntimeError, 'owned transaction'):
                media.finish(job, result=result, failed=True, script_diagnostic=value)
        self.assertEqual(self.read(job), before)
        with db.tx() as cur:
            cur.execute('SELECT status,result,lease FROM media_jobs WHERE id=%s', (job['id'],))
            row = cur.fetchone()
        self.assertEqual((row['status'], row['result'], row['lease']), ('running', None, job['lease']))
        with telemetry.bind(injection_point=self._testMethodName):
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


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(EditFailureHandoff)
    unittest.main(verbosity=2)
