"""Offline stage fixture faults. SQL and network calls are explicitly blocked."""
from contextlib import contextmanager, redirect_stdout
import io
import json
from pathlib import Path
import signal
import socket
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import run_real_v3_stage_matrix as stage
import v3_stage_journal as evidence
from shared.errors import Cancelled


class StageJournalContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(patch.object(evidence, 'DATA', self.root))
        self.enterContext(patch.object(socket, 'create_connection', side_effect=AssertionError('No network')))
        self.enterContext(patch.object(stage.db, 'tx', side_effect=AssertionError('No SQL')))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.original = {'uid': '1'*32, 'cid': '2'*32, 'tid': '3'*32, 'lease': '4'*32,
                         'username': 'real-material-' + '1'*12}

    def journal(self):
        return evidence.StageJournal(self.root/'report.json', self.original, stage.stage_limits())

    def test_gate_precedes_journal_fixture_sql_and_remote(self):
        with patch.dict(stage.os.environ, {'XIAOBAI_RUN_PAID_MATERIAL_SHOOT': '0'}), \
                patch.object(stage, 'StageJournal') as journal, patch.object(stage, 'select_items') as items:
            with self.assertRaisesRegex(RuntimeError, 'XIAOBAI_RUN_PAID_MATERIAL_SHOOT'):
                stage.main(['--output', str(self.root/'report.json')])
        journal.assert_not_called(); items.assert_not_called()

    def test_durable_intent_and_exact_identity_precede_call(self):
        journal = self.journal()
        def call():
            saved = json.loads(journal.output.read_text())
            self.assertEqual(saved['original_identity'], self.original)
            self.assertEqual(saved['operations'][0]['status'], 'intent')
            self.assertEqual(saved['operations'][0]['original'], self.original)
            self.assertEqual(journal.output.stat().st_mode & 0o777, 0o600)
            return {'job_id': 'a'*32}
        journal.invoke('submit', self.original, call, lambda result: result)
        self.assertEqual(json.loads(journal.output.read_text())['operations'][0]['receipt']['job_id'], 'a'*32)
        with self.assertRaises(FileExistsError):
            self.journal()

    def test_write_failure_before_submit_never_calls_or_cleans(self):
        journal = self.journal(); call = Mock(); cleanup = Mock()
        with patch.object(evidence.os, 'fsync', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                journal.invoke('submit', self.original, call)
        call.assert_not_called()
        original_error = OSError('disk')
        journal.finalize(self.original, cleanup, original_error)
        cleanup.assert_not_called()
        with self.assertRaises(RuntimeError):
            journal.invoke('submit', self.original, call)

    def test_unknown_is_one_call_retained_and_never_replayed(self):
        journal = self.journal(); call = Mock(side_effect=TimeoutError('unknown')); cleanup = Mock()
        with self.assertRaises(TimeoutError):
            journal.invoke('submit', self.original, call)
        with self.assertRaises(RuntimeError):
            journal.invoke('submit', self.original, call)
        journal.finalize(self.original, cleanup, TimeoutError('unknown'))
        call.assert_called_once(); cleanup.assert_not_called()
        saved = json.loads(journal.output.read_text())
        self.assertEqual(saved['operations'][0]['status'], 'unknown')
        self.assertFalse(saved['passed'])

    def test_receipt_persistence_failure_blocks_next_operation(self):
        journal = self.journal(); real_save = journal.save; count = 0
        def save(**kw):
            nonlocal count
            count += 1
            if count == 2:
                with patch.object(evidence.os, 'fsync', side_effect=OSError('receipt')):
                    real_save(**kw)
            else:
                real_save(**kw)
        submit = Mock(return_value={'job_id': 'a'*32})
        with patch.object(journal, 'save', side_effect=save):
            with self.assertRaises(OSError):
                journal.invoke('submit', self.original, submit, lambda row: row)
        saved = json.loads(journal.output.read_text())
        self.assertEqual(saved['operations'][0]['status'], 'intent')
        with self.assertRaises(RuntimeError):
            journal.invoke('next', self.original, submit)
        submit.assert_called_once()

    def test_completed_stages_are_saved_but_not_emitted_before_cleanup(self):
        journal = self.journal()
        for selector in evidence.SELECTORS:
            journal.start(selector); journal.record(selector, actual_count=1)
        self.assertEqual(self.stdout.getvalue(), '')
        def clean(case):
            self.assertEqual(json.loads(journal.output.read_text())['cleanup_status'], 'intent')
            return True
        journal.finalize(self.original, clean)
        rows = [json.loads(line) for line in self.stdout.getvalue().splitlines()]
        self.assertEqual([row['case'] for row in rows], list(evidence.SELECTORS))
        self.assertTrue(all(row['passed'] and row['cleanup_complete'] for row in rows))
        self.assertEqual(json.loads(journal.output.read_text())['process_acceptance'].split(';')[0], 'needs_review')

    def test_failure_report_keeps_completed_and_failed_stage_without_masking_original(self):
        journal = self.journal(); journal.start(evidence.SELECTORS[0]); journal.record(evidence.SELECTORS[0], count=1)
        journal.start(evidence.SELECTORS[1]); original = ValueError('business')
        journal.finalize(self.original, Mock(side_effect=TimeoutError('cleanup')), original)
        saved = json.loads(journal.output.read_text())
        self.assertEqual([row['status'] for row in saved['stages']], ['completed', 'failed'])
        self.assertEqual(saved['error_type'], 'ValueError')
        self.assertEqual(saved['cleanup_error_type'], 'TimeoutError')
        self.assertFalse(saved['passed']); self.assertTrue(original.__notes__)

    def test_cleanup_false_or_final_disk_failure_never_emits_pass(self):
        journal = self.journal()
        for selector in evidence.SELECTORS:
            journal.start(selector); journal.record(selector)
        with self.assertRaises(RuntimeError):
            journal.finalize(self.original, lambda case: False)
        self.assertFalse(any(json.loads(line)['passed'] for line in self.stdout.getvalue().splitlines()))

    @contextmanager
    def fake_transaction(self, cur):
        @contextmanager
        def tx():
            yield cur
        with patch.object(stage.db, 'tx', side_effect=tx), patch.object(stage.materials, 'pin_runtime_dependencies'):
            yield

    def test_new_turn_cas_uses_original_lease_and_nullable_cancel(self):
        journal = self.journal(); case = dict(self.original); cur = Mock(rowcount=1)
        cur.fetchone.return_value = {'id': case['tid']}
        checked = []
        with self.fake_transaction(cur), patch.object(stage, 'seed_parent', side_effect=lambda cursor, original: checked.append(dict(original))) as fence:
            stage.new_turn(case, 'explicit test request', journal)
        fence.assert_called_once(); self.assertEqual(checked, [self.original])
        calls = cur.execute.call_args_list
        self.assertIn('cancel_requested IS NULL', calls[0].args[0])
        self.assertIn('status=\'completed\'', calls[0].args[0])
        self.assertIn('director_cancel_requested IS NULL', calls[1].args[0])
        self.assertEqual(calls[1].args[1][-2:], (self.original['lease'], self.original['tid']))
        self.assertNotEqual(case['tid'], self.original['tid'])

    def test_new_turn_rejects_cancelled_old_turn_without_parent_update(self):
        journal = self.journal(); case = dict(self.original); cur = Mock(rowcount=1)
        cur.fetchone.return_value = None
        with self.fake_transaction(cur), patch.object(stage, 'seed_parent'):
            with self.assertRaises(Cancelled):
                stage.new_turn(case, 'request', journal)
        self.assertEqual(cur.execute.call_count, 1); self.assertEqual(case, self.original)

    def test_new_turn_rejects_lost_parent_cas_without_insert(self):
        journal = self.journal(); case = dict(self.original); cur = Mock(rowcount=0)
        cur.fetchone.return_value = {'id': case['tid']}
        with self.fake_transaction(cur), patch.object(stage, 'seed_parent'):
            with self.assertRaises(stage.db.LeaseLost):
                stage.new_turn(case, 'request', journal)
        self.assertEqual(cur.execute.call_count, 2); self.assertEqual(case, self.original)

    def test_submit_unknown_does_not_finish_turn_or_poll(self):
        journal = self.journal()
        with patch.object(stage.media, 'submit', side_effect=TimeoutError('unknown')) as submit, \
                patch.object(stage, 'complete_seed') as finish, patch.object(stage, 'wait_job') as wait:
            with self.assertRaises(TimeoutError):
                stage.submit_and_wait(self.original, 'video_read', 'run', {'asset_id': 'a'*32}, journal)
        submit.assert_called_once(); finish.assert_not_called(); wait.assert_not_called()

    def test_original_terminal_failure_is_saved_without_provider_body(self):
        journal = self.journal()
        with patch.object(stage.media, 'submit', return_value={'job_id': 'a'*32}) as submit, \
                patch.object(stage, 'complete_seed'), \
                patch.object(stage, 'wait_job', return_value={'status': 'failed', 'result': {'private': 'do-not-print'}}):
            with self.assertRaisesRegex(RuntimeError, 'original job did not complete: failed') as caught:
                stage.submit_and_wait(self.original, 'video_read', 'run', {'asset_id': 'b'*32}, journal)
        submit.assert_called_once(); self.assertNotIn('do-not-print', str(caught.exception))
        self.assertEqual(journal.report['operations'][0]['terminal']['status'], 'failed')

    def test_cleanup_indexed_sentinel_and_nonretired_attempt_never_pass(self):
        cur = Mock(); cur.fetchone.return_value = {'phase': 'done'}
        cur.fetchall.return_value = [{'id': i, 'state': 'retired'} for i in range(65)]
        with self.fake_transaction(cur):
            with self.assertRaisesRegex(RuntimeError, 'sentinel'):
                stage.wait_cleanup(self.original, 'a'*32)
        self.assertIn('FORCE INDEX (uk_allocation_attempt)', cur.execute.call_args.args[0])
        self.assertIn('LIMIT 65', cur.execute.call_args.args[0])
        cur.fetchall.return_value = [{'id': 1, 'state': 'expired_unknown'}]
        with self.fake_transaction(cur), patch.object(stage.time, 'sleep'), \
                patch.object(stage.time, 'monotonic', side_effect=[0, 0, 301]):
            with self.assertRaises(TimeoutError):
                stage.wait_cleanup(self.original, 'a'*32)

    def test_byte_and_operation_limits_block_before_side_effect(self):
        journal = self.journal(); call = Mock()
        with self.assertRaises(ValueError):
            journal.invoke('oversized', {'value': 'x'*evidence.MAX_BYTES}, call)
        call.assert_not_called()

    def test_operation_count_limit_and_completed_journal_reject_further_work(self):
        journal = self.journal(); call = Mock()
        for index in range(evidence.MAX_OPERATIONS):
            journal.invoke('local_fixture_operation', {'index': index}, call)
        with self.assertRaises(RuntimeError):
            journal.invoke('overflow', {}, call)
        self.assertEqual(call.call_count, evidence.MAX_OPERATIONS)

    def test_cleanup_receipt_disk_failure_never_emits_success(self):
        journal = self.journal()
        for selector in evidence.SELECTORS:
            journal.start(selector); journal.record(selector)
        def cleanup(case):
            journal.save = Mock(side_effect=OSError('final receipt'))
            return True
        with self.assertRaises(OSError):
            journal.finalize(self.original, cleanup)
        rows = [json.loads(line) for line in self.stdout.getvalue().splitlines()]
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(row['business_passed'] and not row['passed'] for row in rows))

    def test_main_failure_preserves_original_error_and_actual_selector(self):
        failure = ValueError('catalog fixture failure')
        with patch.object(stage, 'require_enabled'), patch.object(stage, 'select_items', return_value=[]), \
                patch.object(stage, 'create_case', side_effect=lambda items, original_identity: dict(original_identity)), \
                patch.object(stage, 'search', side_effect=failure), \
                patch.object(stage, 'cleanup', side_effect=TimeoutError('cleanup')):
            with self.assertRaises(ValueError) as caught:
                stage.main(['--output', str(self.root/'report.json')])
        self.assertIs(caught.exception, failure)
        saved = json.loads((self.root/'report.json').read_text())
        self.assertEqual(saved['stages'][0]['case'], evidence.SELECTORS[0])
        self.assertEqual(saved['stages'][0]['status'], 'failed')
        self.assertEqual(saved['cleanup_error_type'], 'TimeoutError')

    def test_total_wall_deadline_restores_signal_without_background_thread(self):
        before = signal.getsignal(signal.SIGALRM)
        with self.assertRaises(evidence.StageDeadlineExceeded):
            with evidence.wall_deadline(.02):
                try:
                    time.sleep(1)
                except Exception:
                    self.fail('SDK-style exception handler must not swallow the total deadline')
        self.assertEqual(signal.getsignal(signal.SIGALRM), before)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0., 0.))

    def test_cleanup_total_deadline_covers_ownership_and_preserves_original_error(self):
        journal = self.journal()
        original = ValueError('original business failure')
        real_deadline = evidence.wall_deadline
        before = signal.getsignal(signal.SIGALRM)
        with patch.object(evidence, 'wall_deadline', side_effect=lambda seconds: real_deadline(.02)) as deadline:
            journal.finalize(self.original, lambda case: time.sleep(1), original)
        deadline.assert_called_once_with(300)
        saved = json.loads(journal.output.read_text())
        self.assertEqual(saved['error_type'], 'ValueError')
        self.assertEqual(saved['cleanup_error_type'], 'StageDeadlineExceeded')
        self.assertFalse(saved['cleanup_complete']); self.assertFalse(saved['passed'])
        self.assertTrue(original.__notes__)
        self.assertEqual(signal.getsignal(signal.SIGALRM), before)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0., 0.))

    def test_cleanup_total_deadline_without_business_error_is_not_success(self):
        journal = self.journal()
        for selector in evidence.SELECTORS:
            journal.start(selector); journal.record(selector)
        real_deadline = evidence.wall_deadline
        with patch.object(evidence, 'wall_deadline', side_effect=lambda seconds: real_deadline(.02)):
            with self.assertRaises(evidence.StageDeadlineExceeded):
                journal.finalize(self.original, lambda case: time.sleep(1))
        rows = [json.loads(line) for line in self.stdout.getvalue().splitlines()]
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(row['business_passed'] and not row['passed'] for row in rows))

    def job_row(self, **changes):
        return {'id': 'a'*32, 'conversation_id': self.original['cid'], 'owner_id': self.original['uid'],
                'turn_id': self.original['tid'], 'kind': 'video_read', 'status': 'completed', 'phase': 'done',
                'result_bytes': 12, 'result': '{"ok": true}', **changes}

    def test_original_job_wait_has_sql_byte_sentinel_and_exact_identity(self):
        cur = Mock(); cur.fetchone.return_value = self.job_row(result_bytes=stage.MAX_RESULT_BYTES)
        with self.fake_transaction(cur):
            row = stage.wait_job('a'*32, 1200, case=self.original, kind='video_read')
        self.assertEqual(row['result'], {'ok': True})
        sql, args = cur.execute.call_args.args
        self.assertIn('COALESCE(OCTET_LENGTH(result),0) AS result_bytes', sql)
        self.assertIn('CASE WHEN OCTET_LENGTH(result)<=%s THEN result ELSE NULL END AS result', sql)
        self.assertIn('FORCE INDEX (uk_media_id) WHERE id=%s AND is_deleted=0 LIMIT 1', sql)
        self.assertEqual(args, (stage.MAX_RESULT_BYTES, 'a'*32))
        for field in ('id', 'conversation_id', 'owner_id', 'turn_id', 'kind'):
            with self.subTest(field=field):
                cur.fetchone.return_value = self.job_row(**{field: 'foreign'})
                with self.fake_transaction(cur), patch.object(stage.db, 'decode') as decode:
                    with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                        stage.wait_job('a'*32, 1200, case=self.original, kind='video_read')
                decode.assert_not_called()

    def test_job_result_overflow_missing_and_timeout_do_not_decode_or_resubmit(self):
        cur = Mock()
        for supplied, reason in ((self.job_row(result_bytes=stage.MAX_RESULT_BYTES + 1, result=None), 'byte bound'),
                                  (None, 'missing')):
            cur.fetchone.return_value = supplied
            with self.fake_transaction(cur), patch.object(stage.db, 'decode') as decode, \
                    patch.object(stage.media, 'submit') as submit:
                with self.assertRaisesRegex(RuntimeError, reason):
                    stage.wait_job('a'*32, 1200, case=self.original, kind='video_read')
            decode.assert_not_called(); submit.assert_not_called()
        cur.fetchone.return_value = self.job_row(status='running', phase='review', result=None, result_bytes=0)
        with self.fake_transaction(cur), patch.object(stage.time, 'monotonic', side_effect=[0, 0, 1200, 1200]), \
                patch.object(stage.time, 'sleep') as sleep, patch.object(stage.media, 'submit') as submit:
            with self.assertRaises(TimeoutError):
                stage.wait_job('a'*32, 1200, case=self.original, kind='video_read')
        sleep.assert_not_called(); submit.assert_not_called()

    def test_terminal_cancelled_keeps_original_status_without_followup(self):
        cur = Mock(); cur.fetchone.return_value = self.job_row(status='cancelled', result=None, result_bytes=0)
        with self.fake_transaction(cur), patch.object(stage.media, 'submit') as submit:
            result = stage.wait_job('a'*32, 1200, case=self.original, kind='video_read')
        self.assertEqual(result['status'], 'cancelled'); self.assertIsNone(result['result'])
        submit.assert_not_called()

    def test_completed_reference_rejection_keeps_exact_visible_error(self):
        from shared import discovery_diagnostics as diagnostics
        @diagnostics.observe
        def original():
            diagnostics.record('discovery_source_unavailable', 'reference_source',
                               diagnostics.ReferenceSourceError('video_search', 'http_non200', status=412))
            return {'status': 'no_reliable_result', 'video_candidates': []}
        with patch.object(diagnostics, '_evidence', return_value={'reference': 'a'*32}), \
                patch.object(diagnostics.telemetry, 'event'):
            result = original()
        saved = stage.discovery_evidence(result)
        self.assertEqual(result['status'], 'search_incomplete')
        self.assertEqual(saved['warnings'][0]['message'], '参考网站暂时拒绝了访问请求')
        self.assertEqual(saved['warnings'][0]['side_effect_state'], 'none')
        self.assertIn('不能据此判断没有匹配结果', saved['user_message'])
        import copy
        for key, wrong in (('code', 'discovery_model_unknown'), ('side_effect_state', 'unknown'),
                           ('guidance', ''), ('phase', 'execution'), ('retryable', True)):
            with self.subTest(field=key):
                changed = copy.deepcopy(result); changed['warnings'][0][key] = wrong
                with self.assertRaises(AssertionError):
                    stage.discovery_evidence(changed)

    def test_completed_reference_without_warnings_keeps_empty_result_distinct(self):
        result = {'status': 'no_reliable_result', 'partial_result': False, 'warning_count': 0, 'warnings': []}
        self.assertFalse(stage.discovery_evidence(result)['partial_result'])
        with self.assertRaises(AssertionError):
            stage.discovery_evidence({'partial_result': False, 'warning_count': 1, 'warnings': []})


if __name__ == '__main__':
    unittest.main()
