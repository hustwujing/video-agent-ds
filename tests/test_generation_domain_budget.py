"""Offline budget/real-journal checks; every SQL, CLI and external boundary is a controlled double."""
from contextlib import ExitStack, contextmanager, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import run_real_generation_domains as entry


class GenerationDomainBudget(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / 'original.json'

    @contextmanager
    def flow(self, limit, prices):
        calls = {'approvals': [], 'sql': [], 'submitted': [], 'verified': []}
        with ExitStack() as stack:
            stack.enter_context(patch.object(entry, 'ObjectStore', return_value=object()))
            flow = entry.Canary('video_repair', self.output, max_credits=limit)
            flow.case = {'cid': 'owned-cid', 'tid': 'original-turn', 'lease': 'original-lease'}
            flow.report['run_id'] = 'original-run'
            flow.repair = Mock()
            profile = dict(model='sed2',provider='ark',price_version='test')
            flow.report['profiles'] = [dict(profile,domain='video',targets=['original-shot'])]
            flow.save()
            @contextmanager
            def workspace():
                yield Path(self.directory.name), {}
            flow.workspace = workspace
            price_iter = iter(prices)
            def approval(rid, args):
                self.assertTrue(json.loads(self.output.read_text())['credit_budget']['blocked'])
                calls['approvals'].append((rid, args))
                price = next(price_iter)
                item = dict(id='original-shot',credits=price,mode='text_to_video',resolution='480p',
                            aspect_ratio='16:9', duration_sec=4, enable_audio=False)
                return {'approval_id': 'approval-' + str(len(calls['approvals'])),
                        'quote': dict(profile,domain='video',estimated_credits=price,items=[item],
                                      direct=True,phase=args['phase'])}
            context = Mock(); context.approval.side_effect = approval
            stack.enter_context(patch.object(entry, 'Tools', return_value=context))
            stack.enter_context(patch.object(entry, 'run_cli', return_value={}))
            stack.enter_context(patch.object(entry, 'read_state', return_value={}))
            stack.enter_context(patch.object(entry, 'confirm_fixture_script'))
            cur = Mock()
            cur.fetchone.return_value = {'scope': dict(direct_batch={},domain='video',shot_ids=['original-shot']),
                                          'status': 'pending'}
            cur.rowcount = 1
            def execute(sql, params):
                saved = json.loads(self.output.read_text())
                attempt = saved['jobs'][-1]
                self.assertEqual(attempt['approval_id'], 'approval-' + str(len(calls['approvals'])))
                self.assertEqual(entry.credit_units(attempt['reserved_credits']), entry.credit_units(attempt['quote']['estimated_credits']))
                self.assertTrue(saved['credit_budget']['blocked'])
                calls['sql'].append(sql)
            cur.execute.side_effect = execute
            @contextmanager
            def transaction():yield cur
            stack.enter_context(patch.object(entry.db, 'tx', transaction))
            stack.enter_context(patch.object(entry.db, 'fence'))
            stack.enter_context(patch.object(entry.db, 'event'))
            stack.enter_context(patch.object(entry.generation_scope, 'require_current'))
            def submit(case, rid, args):
                saved = json.loads(self.output.read_text())
                self.assertEqual(saved['jobs'][-1]['approval_id'], args['approval_id'])
                self.assertTrue(saved['credit_budget']['blocked'])
                calls['submitted'].append(dict(args))
                return {'job_id': 'job-' + str(len(calls['submitted']))}
            sender = stack.enter_context(patch('run_real_material_shoot.submit_when_admitted', side_effect=submit))
            waiter = stack.enter_context(patch.object(entry, 'wait_job', return_value={'status': 'completed', 'result': {}}))
            flow.verify_original = Mock(side_effect=lambda attempt: calls['verified'].append(attempt['job_id']))
            yield flow, calls, sender, waiter

    def generate(self, flow, phase='smoke'):
        flow.generate('video', phase, selected=['original-shot'], max_credits=flow.remaining_credits())

    def test_cli_missing_invalid_and_unbounded_budget_fail_before_any_fixture(self):
        for value in (None, '0', '-1', '1.5', 'true', '100001', '999999999999999999', '１２', ' 1'):
            argv = ['entry', '--case', 'video', '--output', str(self.output)]
            if value is not None:argv += ['--max-credits', value]
            with self.subTest(value=value), patch.object(entry.sys, 'argv', argv), \
                    patch.object(entry, 'require_enabled') as enabled, patch.object(entry, 'Canary') as constructor, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                entry.main()
            enabled.assert_not_called(); constructor.assert_not_called()
            self.assertFalse(self.output.exists())
        self.assertEqual(entry.credit_limit('1'), 1)
        self.assertEqual(entry.credit_limit('100000'), 100000)

    def test_over_budget_quote_is_recorded_but_never_approved_or_submitted(self):
        with self.flow(5, [6]) as (flow, calls, sender, _):
            with self.assertRaisesRegex(RuntimeError, 'budget'):self.generate(flow)
            self.assertEqual(calls['sql'], []); sender.assert_not_called()
            saved = json.loads(self.output.read_text())
            self.assertEqual(saved['jobs'][0]['quote']['estimated_credits'], 6)
            self.assertEqual(saved['credit_budget']['reserved_credits'], 0)
            self.assertTrue(saved['credit_budget']['blocked'])
            with self.assertRaisesRegex(RuntimeError, 'reconciliation'):self.generate(flow)
            self.assertEqual(len(calls['approvals']), 1)

    def test_completed_first_stage_retains_charge_and_second_cannot_reuse_total(self):
        with self.flow(10, [3, 8]) as (flow, calls, sender, _):
            self.generate(flow)
            first = dict(flow.report['jobs'][0])
            self.assertEqual(flow.remaining_credits(), 7)
            sql_count = len(calls['sql'])
            with self.assertRaisesRegex(RuntimeError, 'budget'):self.generate(flow, 'repair')
            self.assertEqual(sender.call_count, 1); self.assertEqual(len(calls['sql']), sql_count)
            self.assertEqual(flow.report['jobs'][0], first)
            self.assertEqual(json.loads(self.output.read_text())['credit_budget']['reserved_credits'], 3)

    def test_exact_total_repair_succeeds_once_per_original_approval(self):
        with self.flow(10, [6, 4]) as (flow, calls, sender, _):
            self.generate(flow); self.generate(flow, 'repair')
            saved = json.loads(self.output.read_text())
            self.assertEqual(saved['credit_budget']['reserved_credits'], 10)
            self.assertEqual(saved['credit_budget']['remaining_credits'], 0)
            self.assertEqual([a['approval_id'] for a in calls['submitted']], ['approval-1', 'approval-2'])
            self.assertEqual(calls['verified'], ['job-1', 'job-2'])
            with self.assertRaisesRegex(RuntimeError, 'remaining'):self.generate(flow)
            self.assertEqual(sender.call_count, 2)
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_direct_decimal_prices_reserve_exact_units(self):
        with self.flow(10, ['0.0001', '9.9999']) as (flow, calls, sender, _):
            self.generate(flow)
            self.assertEqual(flow.remaining_credits(), '9.9999')
            self.generate(flow, 'repair')
            self.assertEqual(flow.report['credit_budget']['reserved_credits'], 10)
            self.assertEqual(sender.call_count, 2)

    def test_unknown_submit_keeps_reservation_and_original_identity_without_retry(self):
        with self.flow(10, [4]) as (flow, calls, sender, _):
            sender.side_effect = TimeoutError('controlled unknown submit')
            with self.assertRaises(TimeoutError):self.generate(flow)
            saved = json.loads(self.output.read_text())
            self.assertEqual(saved['jobs'][0]['approval_id'], 'approval-1')
            self.assertNotIn('job_id', saved['jobs'][0])
            self.assertEqual(saved['credit_budget']['reserved_credits'], 4)
            self.assertTrue(saved['credit_budget']['blocked'])
            with self.assertRaisesRegex(RuntimeError, 'reconciliation'):self.generate(flow)
            self.assertEqual(sender.call_count, 1); self.assertEqual(len(calls['approvals']), 1)

    def test_failed_job_or_completed_but_unverified_artifact_never_releases_budget(self):
        for failure in ('failed', 'artifact'):
            self.output = Path(self.directory.name) / (failure + '.json')
            with self.subTest(failure=failure), self.flow(10, [4]) as (flow, calls, sender, waiter):
                if failure == 'failed':waiter.return_value = {'status': 'failed', 'result': {'error': {'code': 'fixture'}}}
                else:flow.verify_original.side_effect = ValueError('controlled artifact mismatch')
                with self.assertRaises((RuntimeError, ValueError)):self.generate(flow)
                self.assertEqual(flow.report['credit_budget']['reserved_credits'], 4)
                with self.assertRaisesRegex(RuntimeError, 'reconciliation'):self.generate(flow)
                self.assertEqual(sender.call_count, 1)
                self.assertEqual(flow.report['jobs'][0]['job_id'], 'job-1')

    def test_journal_failure_before_quote_or_before_approval_stops_all_later_stages(self):
        for point in ('before_quote', 'reservation'):
            self.output = Path(self.directory.name) / (point + '.json')
            with self.subTest(point=point), self.flow(10, [4]) as (flow, calls, sender, _):
                save = flow.save
                def failing_save():
                    if point == 'before_quote' or flow.report['credit_budget']['reserved_credits']:
                        raise OSError('controlled journal failure')
                    save()
                flow.save = failing_save
                with self.assertRaises(OSError):self.generate(flow)
                self.assertEqual(calls['sql'], []); sender.assert_not_called()
                with self.assertRaisesRegex(RuntimeError, 'reconciliation'):self.generate(flow)
                self.assertEqual(len(calls['approvals']), 0 if point == 'before_quote' else 1)
                if point == 'reservation':
                    saved = json.loads(self.output.read_text())
                    self.assertTrue(saved['credit_budget']['blocked'])
                    self.assertEqual(saved['jobs'][0]['approval_id'], 'approval-1')

    def test_failed_final_journal_keeps_memory_and_disk_blocked_after_completion(self):
        with self.flow(10, [4]) as (flow, calls, sender, _):
            save = flow.save
            def failing_save():
                if flow.report['jobs'] and not flow.report['credit_budget']['blocked']:
                    raise OSError('controlled completed journal failure')
                save()
            flow.save = failing_save
            with self.assertRaises(OSError):self.generate(flow)
            self.assertTrue(json.loads(self.output.read_text())['credit_budget']['blocked'])
            self.assertTrue(flow.report['credit_budget']['blocked'])
            with self.assertRaisesRegex(RuntimeError, 'reconciliation'):self.generate(flow)
            self.assertEqual(sender.call_count, 1)

    def test_actual_file_fsync_failure_never_approves_or_submits_reserved_attempt(self):
        with self.flow(10, [4]) as (flow, calls, sender, _):
            fsync = entry.os.fsync
            def fail_reservation(fd):
                if flow.report['credit_budget']['reserved_credits']:
                    raise OSError('controlled file fsync failure')
                return fsync(fd)
            with patch.object(entry.os, 'fsync', side_effect=fail_reservation), self.assertRaises(OSError):
                self.generate(flow)
            self.assertEqual(calls['sql'], []); sender.assert_not_called()
            saved = json.loads(self.output.read_text())
            self.assertTrue(saved['credit_budget']['blocked'])
            self.assertEqual(saved['jobs'][0]['approval_id'], 'approval-1')
            with self.assertRaisesRegex(RuntimeError, 'reconciliation'):self.generate(flow)

    def test_failure_to_save_diagnostic_never_masks_original_failure(self):
        flow = Mock(); flow.report = {}
        flow.start.side_effect = TimeoutError('controlled original failure')
        flow.save.side_effect = OSError('controlled diagnostic fsync failure')
        with patch.object(entry.sys, 'argv', ['entry', '--case', 'video', '--output', str(self.output),
                                             '--max-credits', '10']), \
                patch.object(entry, 'require_enabled'), patch.object(entry, 'Canary', return_value=flow), \
                self.assertRaisesRegex(TimeoutError, 'original failure') as failure:
            entry.main()
        flow.generate.assert_not_called()
        self.assertIn('OSError', failure.exception.__notes__[0])

    def test_invalid_actual_quote_never_reaches_approval_update(self):
        for price in (True, 0, -1, 1.5, '4', float('nan')):
            self.output = Path(self.directory.name) / ('price-' + str(type(price).__name__) + str(len(str(price))) + '.json')
            # Different numeric invalid values can share a display length.
            if self.output.exists():self.output = self.output.with_name(self.output.stem + '-next.json')
            with self.subTest(price=price), self.flow(10, [price]) as (flow, calls, sender, _):
                with self.assertRaisesRegex(RuntimeError, 'price'):self.generate(flow)
                self.assertEqual(calls['sql'], []); sender.assert_not_called()

    def test_exclusive_output_cannot_restart_original_invocation(self):
        with patch.object(entry, 'ObjectStore', return_value=object()):
            entry.Canary('video', self.output, max_credits=10)
            before = self.output.read_bytes()
            with self.assertRaises(FileExistsError):entry.Canary('video', self.output, max_credits=10)
            self.assertEqual(self.output.read_bytes(), before)

    def test_fixture_commit_unknown_keeps_original_identity_and_forbids_restart(self):
        with patch.object(entry, 'ObjectStore', return_value=object()), \
                patch.object(entry, 'select_items', return_value=[]):
            flow = entry.Canary('video', self.output, max_credits=10)
            def uncertain(items, *, original_identity):
                self.assertEqual(json.loads(self.output.read_text())['fixture_intent'], original_identity)
                raise TimeoutError('fixture commit result unknown')
            with patch.object(entry, 'create_case', side_effect=uncertain) as create:
                with self.assertRaises(TimeoutError):flow.start()
                with self.assertRaisesRegex(RuntimeError, 'reconcile'):flow.start()
                create.assert_called_once()
            self.assertIsNone(flow.case)

    def test_fixture_intent_write_failure_prevents_sql_creation(self):
        with patch.object(entry, 'ObjectStore', return_value=object()), \
                patch.object(entry, 'select_items', return_value=[]), \
                patch.object(entry, 'create_case') as create:
            flow = entry.Canary('video', self.output, max_credits=10)
            with patch.object(flow, 'save', side_effect=OSError('intent fsync failed')):
                with self.assertRaises(OSError):flow.start()
            with self.assertRaisesRegex(RuntimeError, 'reconcile'):flow.start()
            create.assert_not_called()

    def test_cli_passes_remaining_budget_to_each_stage(self):
        for name, phases in (('image_then_video', [('image', 'design'), ('video', 'smoke')]),
                             ('image_repair', [('image', 'design'), ('image', 'repair')]),
                             ('video_repair', [('video', 'smoke'), ('video', 'repair')])):
            flow = Mock(); flow.remaining_credits.side_effect = [10, 6]
            with self.subTest(name=name), patch.object(entry.sys, 'argv',
                    ['entry', '--case', name, '--output', str(self.output), '--max-credits', '10']), \
                    patch('generation_domain_direct.unsupported_goal', return_value=None), \
                    patch.object(entry, 'require_enabled'), patch.object(entry, 'Canary', return_value=flow) as constructor:
                entry.main()
            constructor.assert_called_once_with(name, self.output, max_credits=10)
            self.assertEqual([(c.args, c.kwargs) for c in flow.generate.call_args_list],
                             [(phases[0], {'max_credits': 10}), (phases[1], {'max_credits': 6})])


if __name__ == '__main__':unittest.main()
