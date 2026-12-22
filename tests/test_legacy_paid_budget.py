"""Offline tests: real private journals, controlled SQL/quote/submit boundaries.

No cloud/MySQL/restart runs and no claim of real supplier acceptance.
"""
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import ast
import io
import re
import sqlite3
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import legacy_paid_budget as journal
import run_real_material_shoot as shoot
import run_real_paid_matrix as matrix
import run_real_v3_template_shoots as templates
import run_real_upload_reshoot as upload


class LegacyPaidBudget(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(patch.object(journal, 'DATA', self.root))
        self.enterContext(patch.object(socket, 'create_connection', side_effect=AssertionError('offline network')))
        self.enterContext(patch.object(shoot.db, 'tx', side_effect=AssertionError('offline SQL')))
        self.enterContext(patch.object(matrix.subprocess, 'run', side_effect=AssertionError('offline process/restart')))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.items = [{'id': 'a'*32, 'current_version': 'v1'}]
        self.output = self.root / 'original.json'

    def test_gesture_and_multi_actor_fixtures_keep_the_selected_material_identity(self):
        gesture = next(row for row in templates.SCENARIOS if row['selector']=='paid_v3_gesture_control')
        for scenario in (gesture, matrix.TROUBLE):
            self.assertIn('大肥鱼', scenario['topic'])
            self.assertEqual(scenario['characters'][0], 'char_dafeiyu')
            self.assertEqual(tuple(scenario['slots'].values()), scenario['characters'])
        self.assertEqual(matrix.TROUBLE['characters'], ('char_dafeiyu', 'char_doubao'))
        self.assertNotEqual(gesture['characters'], matrix.SINGLE['characters'])

    def flow(self, limit=10):
        return journal.PaidInvocation(self.output, limit)

    def fixture(self, flow):
        def create(items, *, original_identity):
            original = json.loads(flow.output.read_text())['fixtures'][-1]
            self.assertEqual(original['identity'], original_identity)
            self.assertEqual(original['state'], 'create_intent')
            return dict(original_identity)
        with patch.object(shoot, 'create_case', side_effect=create):
            return flow.create_case(self.items)

    @contextmanager
    def transport(self, flow, prices=(4,)):
        prices = iter(prices)
        records = {'sql': [], 'quotes': [], 'submit': []}
        plan = {'run_id': 'original-run'}
        manifest = {'original': {'sha256': 'b'*64, 'size': 12}}
        def approval(case, plan, manifest, phase, shots):
            self.assertTrue(json.loads(flow.output.read_text())['credit_budget']['blocked'])
            price = next(prices)
            response = {'approval_id': ('%032x' % (len(records['quotes']) + 1)), 'status': 'pending',
                        'quote': {'domain': 'video', 'direct': True, 'supports_cancel': False, 'phase': phase, 'estimated_credits': price,
                                  'items': [{'id': shot, 'credits': price if index == 0 else 0}
                                            for index, shot in enumerate(shots)]}}
            records['quotes'].append(response)
            return response
        cur = Mock(); cur.rowcount = 1
        cur.fetchone.return_value = {'quote_digest':'d'*64,'scope': {'domain': 'video', 'direct_batch': {'fixture': True}, 'quote_digest':'d'*64, 'shot_ids': ['shot_01']}, 'status': 'pending'}
        def execute(sql, args):
            saved = json.loads(flow.output.read_text())
            if 'approvals' in sql:
                attempt = saved['attempts'][-1]
                self.assertEqual(attempt['state'], 'submit_intent')
                self.assertEqual(attempt['reserved_credits'], attempt['quote']['estimated_credits'])
                self.assertEqual(attempt['args']['approval_id'], attempt['approval_id'])
            records['sql'].append((sql, args))
        cur.execute.side_effect = execute
        @contextmanager
        def transaction(): yield cur
        def send(case, rid, args):
            saved = json.loads(flow.output.read_text())
            self.assertEqual(saved['attempts'][-1]['args'], args)
            self.assertEqual(saved['attempts'][-1]['dedupe_key'], shoot.db.fingerprint(['direct-admission-v1',case['uid'],case['cid'],rid,args,'d'*64]))
            records['submit'].append((case.copy(), rid, args.copy()))
            return {'job_id': '%032x' % (100 + len(records['submit']))}
        with ExitStack() as stack:
            stack.enter_context(patch.object(shoot, 'confirm_fixture_script'))
            stack.enter_context(patch.object(shoot, 'validate_quote'))
            records['grant'] = stack.enter_context(patch('direct_fixture_credits.grant_for_case'))
            quote = stack.enter_context(patch.object(shoot, 'generation_approval', side_effect=approval))
            stack.enter_context(patch.object(shoot.db, 'tx', transaction))
            stack.enter_context(patch.object(shoot.db, 'fence', side_effect=lambda *a: {'owner_id': flow.current['identity']['uid'], 'director_turn_id':flow.current['identity']['tid']}))
            stack.enter_context(patch.object(shoot.turns, 'assert_running'))
            stack.enter_context(patch.object(shoot.generation_scope, 'require_current'))
            stack.enter_context(patch.object(shoot.materials, 'release'))
            sender = stack.enter_context(patch.object(shoot, 'submit_when_admitted', side_effect=send))
            yield plan, manifest, records, quote, sender, cur

    def terminal_rows(self, flow, jid, state='completed'):
        attempt = flow.attempt(jid)
        from shared import direct_execution
        from shared.credit_pricing import credit_units
        rows = [{'job_id': jid, 'conversation_id': attempt['cid'], 'item_id': 'shot_01',
                 'request_key': direct_execution.request_key(jid,'shot_01'), 'task_id': 'original-task', 'state': state, 'error_code': None}]
        attempt['provider_requests'] = rows
        attempt['direct_receipts'] = [dict(rows[0], media_kind='video', delivery_digest='f'*64,
            charged_target='shot_01', settled_units=credit_units(attempt['quote']['estimated_credits']))]
        return rows

    def test_missing_invalid_budget_all_entrypoints_fail_before_fixture(self):
        for entry in (shoot, matrix, templates, upload):
            for amount in (None, '0', '-1', '1.5', '100001', '１２', 'true'):
                argv = ['entry', '--output', str(self.output)]
                if amount is not None: argv += ['--max-credits', amount]
                with self.subTest(entry=entry.__name__, amount=amount), patch.object(sys, 'argv', argv), redirect_stderr(io.StringIO()), \
                        patch.object(shoot, 'create_case', side_effect=AssertionError('fixture before validation')):
                    with self.assertRaises(SystemExit): entry.main()
                self.assertFalse(self.output.exists())

    def test_private_exclusive_journal_and_preallocated_fixture(self):
        flow = self.flow(); case = self.fixture(flow)
        self.assertEqual(flow.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(flow.output.read_text())['fixtures'][0]['identity'], case)
        with self.assertRaises(FileExistsError): self.flow()
        other = {**case, 'tid': 'f'*32}
        with self.assertRaises(ValueError): flow.fixture(other)

    def test_create_unknown_keeps_preallocated_identity_and_no_cleanup(self):
        flow = self.flow()
        with patch.object(shoot, 'create_case', side_effect=TimeoutError('controlled commit unknown')) as creator:
            try:
                flow.create_case(self.items)
            except TimeoutError:
                with patch.object(shoot, 'cleanup', side_effect=AssertionError('unknown cannot clean')):
                    self.assertFalse(flow.cleanup(None))
            else: self.fail('commit unknown was swallowed')
        self.assertEqual(creator.call_count, 1)
        self.assertEqual(flow.current['state'], 'create_intent')
        self.assertEqual(json.loads(flow.output.read_text())['fixtures'][0]['identity'], flow.current['identity'])
        with self.assertRaisesRegex(RuntimeError, 'reconciliation'): flow.create_case(self.items)

    def test_identity_fsync_failure_prevents_sql_creation(self):
        flow = self.flow()
        with patch.object(journal.os, 'fsync', side_effect=OSError('controlled disk')), \
                patch.object(shoot, 'create_case') as creator:
            with self.assertRaises(OSError): flow.create_case(self.items)
        creator.assert_not_called(); self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_no_budget_submit_is_rejected_without_confirmation(self):
        with patch.object(shoot, 'confirm_fixture_script') as confirm:
            with self.assertRaises(TypeError): shoot.submit({}, {}, {})
            with self.assertRaises(ValueError): shoot.submit({}, {}, {}, budget=None)
        confirm.assert_not_called()

    def test_real_quote_boundary_reservation_and_multi_fixture_cumulative_limit(self):
        flow = self.flow(); first = self.fixture(flow)
        with self.transport(flow, (4, 7)) as (plan, manifest, calls, _, sender, _):
            jid = shoot.submit(first, plan, manifest, 'shot_01', budget=flow)
            flow.settle(jid, 'completed', rows=self.terminal_rows(flow, jid))
            with patch.object(shoot, 'cleanup', return_value=True): self.assertTrue(flow.cleanup(first))
            second = self.fixture(flow)
            with self.assertRaisesRegex(RuntimeError, 'cumulative'): shoot.submit(second, plan, manifest, 'shot_01', budget=flow)
            self.assertEqual(sender.call_count, 1)
            self.assertEqual(len(calls['quotes']), 2)
            self.assertEqual(flow.report['credit_budget']['reserved_credits'], 4)
            self.assertEqual(sum('UPDATE approvals' in q for q, _ in calls['sql']), 1)
            self.assertNotEqual(first['cid'], second['cid'])

    def test_unknown_submit_and_receipt_disk_failure_never_replay(self):
        for mode in ('unknown', 'receipt_disk'):
            self.output = self.root / (mode + '.json'); flow = self.flow(); case = self.fixture(flow)
            with self.subTest(mode=mode), self.transport(flow) as (plan, manifest, calls, _, sender, _):
                if mode == 'unknown': sender.side_effect = TimeoutError('controlled unknown')
                else:
                    real_send = sender.side_effect
                    def send(*args):
                        result = real_send(*args)
                        flow.save = Mock(side_effect=OSError('controlled receipt persistence'))
                        return result
                    sender.side_effect = send
                with self.assertRaises((TimeoutError, OSError)): shoot.submit(case, plan, manifest, 'shot_01', budget=flow)
                with self.assertRaisesRegex(RuntimeError, 'reconciliation'): shoot.submit(case, plan, manifest, 'shot_01', budget=flow)
                self.assertEqual(sender.call_count, 1); self.assertEqual(len(calls['quotes']), 1)
                self.assertEqual(flow.report['credit_budget']['reserved_credits'], 4)
                self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_duplicate_confirmation_is_same_call_identity_and_one_reservation(self):
        flow = self.flow(); case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, calls, _, sender, _):
            def duplicate(original, rid, args):
                saved = json.loads(flow.output.read_text())['attempts'][0]
                self.assertTrue(saved['duplicate_confirmation_intent'])
                self.assertEqual((original, rid, args), (case, plan['run_id'], calls['submit'][0][2]))
                return {'job_id': saved['job_id']}
            with patch.object(shoot, 'submit_direct', side_effect=duplicate) as replay:
                shoot.submit(case, plan, manifest, 'shot_01', replay=True, budget=flow)
            calls['grant'].assert_called_once_with(case['uid'],4)
            self.assertEqual(sender.call_count, 1); self.assertEqual(replay.call_count, 1)
            self.assertEqual(flow.report['credit_budget']['reserved_credits'], 4)
            self.assertEqual(len(flow.report['attempts']), 1)

    def test_changed_digest_after_quote_prevents_approval_and_submit(self):
        flow = self.flow()
        case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, calls, _, sender, cur):
            cur.fetchone.return_value['scope']['quote_digest'] = 'e'*64
            with self.assertRaisesRegex(ValueError,'scope changed'):
                shoot.submit(case,plan,manifest,'shot_01',budget=flow)
            sender.assert_not_called()
            self.assertFalse(any('UPDATE approvals' in sql for sql,_ in calls['sql']))
            self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_quote_reservation_fsync_failure_prevents_approval_and_submit(self):
        flow = self.flow(); case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, calls, quote, sender, _):
            actual = quote.side_effect
            def broken(*args):
                result = actual(*args)
                flow.save = Mock(side_effect=OSError('controlled reservation disk failure'))
                return result
            quote.side_effect = broken
            with self.assertRaises(OSError): shoot.submit(case, plan, manifest, 'shot_01', budget=flow)
            self.assertFalse(calls['sql']); sender.assert_not_called()
            self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_provider_unknown_and_terminal_save_failure_cannot_release_budget(self):
        flow = self.flow(); case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, _, _, _, _):
            jid = shoot.submit(case, plan, manifest, 'shot_01', budget=flow)
        with self.assertRaisesRegex(RuntimeError, 'unresolved'):
            flow.settle(jid, 'cancelled', rows=self.terminal_rows(flow, jid, 'unknown'))
        with patch.object(flow, 'save', side_effect=OSError('controlled terminal disk')):
            with self.assertRaises(OSError): flow.settle(jid, 'completed', rows=self.terminal_rows(flow, jid))
        self.assertTrue(flow.report['credit_budget']['blocked']); self.assertFalse(flow.attempt(jid)['settled'])

    def test_provider_original_ids_bound_and_history_sentinel(self):
        flow = self.flow(); case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, _, _, _, _):
            jid = shoot.submit(case, plan, manifest, 'shot_01', budget=flow)
        row = self.terminal_rows(flow, jid)[0]
        for rows, exception in [([row], None), ([row]*65, RuntimeError), ([{**row, 'conversation_id':'f'*32}], ValueError),
                                ([{**row, 'item_id':'foreign-shot'}], ValueError)]:
            cur = Mock(); cur.fetchall.return_value = rows
            @contextmanager
            def transaction(): yield cur
            with patch.object(journal.db, 'tx', transaction):
                if exception:
                    with self.assertRaises(exception): flow.provider_rows(jid)
                else: self.assertEqual(flow.provider_rows(jid), rows)
            sql, args = cur.execute.call_args.args
            self.assertEqual(args, (jid, case['cid'])); self.assertIn('LIMIT 65', sql)
            self.assertEqual(cur.execute.call_count, 1)

    def test_sandbox_journal_is_not_generation_quote_and_unknown_blocks_followup(self):
        flow = self.flow(); case = self.fixture(flow)
        args = {'instruction':'controlled text', 'input_mode':'none', 'input_refs':[], 'result_mode':'text', 'expected_artifacts':[]}
        with patch('shared.runtime_config.value', return_value=7): attempt = flow.begin_sandbox(case, args)
        saved = json.loads(flow.output.read_text())['attempts'][0]
        self.assertEqual(saved['args'], args); self.assertEqual(saved['turn_id'], case['tid'])
        self.assertEqual(saved['run_id'], ''); self.assertNotIn('quote', saved)
        self.assertEqual(flow.report['credit_budget']['reserved_credits'], 0)
        with self.assertRaisesRegex(RuntimeError, 'reconciliation'): flow.begin_sandbox(case, args)
        flow.submitted(attempt, {'job_id':'9'*32})
        cur = Mock(); cur.fetchone.side_effect = [None, {'id':1}]
        @contextmanager
        def transaction(): yield cur
        with patch.object(journal.db, 'tx', transaction):
            with self.assertRaisesRegex(RuntimeError, 'model request'): flow.settle_sandbox('9'*32, {'revision':0})
        self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_restart_preflight_rejects_before_journal_or_fixture(self):
        argv = ['entry', '--case', 'paid_restart_after_acceptance', '--max-credits','10', '--output',str(self.output)]
        with patch.object(sys, 'argv', argv), patch.object(matrix, 'require_enabled'):
            with self.assertRaisesRegex(ValueError, 'exclusive'): matrix.main()
        self.assertFalse(self.output.exists())
        with patch.object(sys, 'argv', argv+['--allow-service-restart']), patch.object(matrix, 'require_enabled'), \
                patch.object(matrix, 'worker_snapshot') as snapshot:
            with self.assertRaisesRegex(ValueError, 'actual media process log'):
                matrix.main()
            snapshot.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_success_requires_cleanup_and_cleanup_failure_preserves_original(self):
        flow = self.flow(); case = self.fixture(flow)
        flow.result({'case':'controlled','passed':True})
        with self.assertRaisesRegex(RuntimeError, 'cleaned'): flow.finish()
        try:
            raise ValueError('original business error')
        except ValueError as error:
            flow.report['credit_budget']['blocked'] = True
            with patch.object(shoot, 'cleanup', side_effect=AssertionError('unknown cannot clean')):
                self.assertFalse(flow.cleanup(case))
            flow.failure(error)
        self.assertEqual(json.loads(flow.output.read_text())['error_type'], 'ValueError')
        self.assertFalse(flow.report['passed'])


    def test_existing_create_case_default_and_preallocated_paths_keep_identity(self):
        cur = Mock()
        @contextmanager
        def transaction(): yield cur
        with patch.object(shoot.db, 'tx', transaction), patch.object(shoot.materials, 'pin_runtime_dependencies'):
            first = shoot.create_case([])
            self.assertEqual(first['username'], 'real-material-' + first['uid'][:12])
            second = shoot.create_case([], original_identity=first)
            self.assertEqual(second, first)
        account_calls = [call for call in cur.execute.call_args_list if 'INSERT INTO accounts' in call.args[0]]
        self.assertEqual(len(account_calls), 2)
        self.assertEqual(account_calls[0].args[1], account_calls[1].args[1])
        with self.assertRaises(ValueError): shoot.create_case([], original_identity={**first,'lease':'other'})

    def test_actual_quote_adapter_uses_original_pinned_workspace_and_tools_approval(self):
        flow = self.flow(); case = self.fixture(flow)
        (self.root / 'tmp').mkdir()
        store = Mock(); tool = Mock(); tool.approval.return_value = {'original': True}
        @contextmanager
        def pinned(*args):
            self.assertEqual(args, ('turn',case['tid'],case['cid']))
            yield self.root
        with patch.object(shoot,'DATA',self.root), patch.object(shoot,'ObjectStore',return_value=store), \
                patch.object(shoot.library_paths,'pinned_task',pinned), patch('tools.Tools',return_value=tool):
            result = shoot.generation_approval(case, {'run_id':'run-original'}, {}, 'smoke', ['shot_01'])
        self.assertEqual(result, {'original': True})
        self.assertEqual(tool.manifest, {})
        store.hydrate.assert_called_once()
        self.assertEqual(tool.approval.call_args.args[0], 'run-original')
        self.assertEqual(tool.approval.call_args.args[1]['shot_ids'], ['shot_01'])

    def test_all_nine_matrix_selectors_remain_executable_under_explicit_window(self):
        fake = Mock(report={})
        fake.deadline.side_effect = lambda seconds: nullcontext()
        invoked = []
        def action(name):
            def run(*args, **kwargs):
                invoked.append(name)
                self.assertTrue(fake is (kwargs.get('budget') or args[-1]))
                return {'case':name,'passed':True}
            return run
        with ExitStack() as stack:
            for name in ('normal','trouble_batch','trouble_sequential','cancelled','restarted','generation_changed','sandbox_case'):
                stack.enter_context(patch.object(matrix,name,side_effect=action(name)))
            stack.enter_context(patch.object(matrix,'require_enabled'))
            stack.enter_context(patch.object(matrix,'template_boundary'))
            stack.enter_context(patch.object(journal,'PaidInvocation',return_value=fake))
            stack.enter_context(patch.object(sys,'argv',['entry','--max-credits','10','--allow-service-restart',
                                                          '--process-log',str(self.root/'media.log')]))
            def audited(budget, selector, logs, action):
                self.assertEqual(logs, [self.root/'media.log'])
                return action()
            stack.enter_context(patch('legacy_shoot_capture.run_verified', side_effect=audited))
            inspect = stack.enter_context(patch.object(matrix,'worker_snapshot'))
            matrix.main()
            inspect.assert_called_once_with()
        fake.deadline.assert_called_once_with(49200)
        self.assertEqual(len(invoked), 9)
        self.assertEqual(invoked.count('sandbox_case'), 2)
        fake.finish.assert_called_once()

    def test_cleanup_failure_never_masks_original_business_exception(self):
        flow = self.flow(); case = self.fixture(flow)
        with patch.object(shoot,'cleanup',side_effect=OSError('controlled cleanup')):
            try:
                raise ValueError('original business')
            except ValueError:
                self.assertFalse(flow.cleanup(case))
        self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_post_submit_cancel_and_lease_loss_never_complete_or_release(self):
        from shared.errors import Cancelled
        for reason in ('lease','parent_cancel','turn_cancel','turn_terminal','owner','other_turn'):
            self.output=self.root/(reason+'.json');flow=self.flow();case=self.fixture(flow)
            with self.transport(flow) as (plan,manifest,calls,_,sender,cur):
                parent={'owner_id':case['uid'],'director_turn_id':case['tid']}
                def fence(cursor,cid,lease):
                    self.assertEqual((cid,lease),(case['cid'],case['lease']))
                    if calls['submit']:
                        if reason=='lease':raise shoot.db.LeaseLost()
                        if reason=='parent_cancel':return {**parent,'director_cancel_requested':1}
                        if reason=='owner':return {**parent,'owner_id':'f'*32}
                        if reason=='other_turn':return {**parent,'director_turn_id':'f'*32}
                        cur.rowcount=0
                    return parent
                with patch.object(shoot.db,'fence',side_effect=fence),patch.object(shoot.materials,'release') as release:
                    with self.assertRaises((Cancelled,shoot.db.LeaseLost)):
                        shoot.submit(case,plan,manifest,'shot_01',budget=flow)
                    release.assert_not_called()
                self.assertEqual(sender.call_count,1)
                self.assertEqual(flow.attempt(calls['submit'] and '%032x'%101)['state'],'submitted')
                self.assertTrue(flow.report['credit_budget']['blocked'])
                updates=[(sql,args) for sql,args in calls['sql'] if 'UPDATE turns' in sql]
                self.assertEqual(len(updates),int(reason in ('turn_cancel','turn_terminal')))
                for sql,args in updates:
                    self.assertIn("status='running'",sql);self.assertIn('cancel_requested IS NULL',sql)
                    self.assertEqual(args,(case['tid'],case['cid'],case['uid']))

    def test_sandbox_post_submit_lease_loss_and_cancel_do_not_release(self):
        from shared.errors import Cancelled
        for reason in ('lease','cancel'):
            self.output=self.root/('sandbox-'+reason+'.json');flow=self.flow();case=self.fixture(flow)
            cur=Mock();cur.rowcount=0
            @contextmanager
            def transaction():yield cur
            def fence(*args):
                if reason=='lease':raise shoot.db.LeaseLost()
                return {'owner_id':case['uid'],'director_turn_id':case['tid']}
            def submit(cid,lease,tid,kind,rid,args):
                saved=json.loads(flow.output.read_text())['attempts'][0]
                self.assertEqual(saved['state'],'submit_intent');self.assertEqual(saved['args'],args)
                self.assertEqual((cid,lease,tid,kind,rid),(case['cid'],case['lease'],case['tid'],'agent_edit',''))
                return {'job_id':'9'*32}
            with patch.object(matrix,'select_items',return_value=self.items),patch.object(flow,'create_case',return_value=case), \
                    patch.object(matrix.media,'submit',side_effect=submit) as sender,patch.object(shoot.db,'tx',transaction), \
                    patch.object(shoot.db,'fence',side_effect=fence),patch.object(shoot.materials,'release') as release, \
                    patch.object(matrix,'wait_sandbox',side_effect=AssertionError('late seed cannot continue')):
                with self.assertRaises((Cancelled,shoot.db.LeaseLost)):
                    matrix.sandbox_case('controlled',update=True,budget=flow)
                sender.assert_called_once();release.assert_not_called()
            self.assertEqual(flow.attempt('9'*32)['state'],'submitted')
            self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_real_schema_nullable_cancel_predicates_accept_only_original_running_turn(self):
        # Execute the real predicates using SQL NULL semantics, not mocked rowcounts.
        # SQLite cannot prove MySQL locking/index plans; root reviews those separately.
        root=Path(__file__).resolve().parents[1]
        schema=(root/'shared/schema.sql').read_text()
        table=schema.split('CREATE TABLE IF NOT EXISTS turns (',1)[1].split(') ENGINE=',1)[0]
        field=re.search(r'\bcancel_requested\s+([^,\n]+)',table).group(1)
        self.assertEqual(field.strip(),'DATETIME(6)')  # nullable; no DEFAULT 0
        self.assertIn('UNIQUE KEY uk_turn_id(id)',table)
        tree=ast.parse((root/'tests/run_real_material_shoot.py').read_text())
        queries=[]
        for node in tree.body:
            if isinstance(node,ast.FunctionDef) and node.name in ('submit','complete_seed'):
                for call in ast.walk(node):
                    if isinstance(call,ast.Call) and isinstance(call.func,ast.Attribute) and call.func.attr=='execute':
                        sql=ast.literal_eval(call.args[0])
                        if 'turns FORCE INDEX' in sql:queries.append(sql)
        self.assertEqual(len(queries),2)
        with sqlite3.connect(':memory:') as conn:
            conn.execute('CREATE TABLE turns(id TEXT PRIMARY KEY,conversation_id TEXT,owner_id TEXT,status TEXT,cancel_requested TEXT NULL,is_deleted INTEGER)')
            values=('a'*32,'b'*32,'c'*32)
            for sql in queries:
                self.assertIn('FORCE INDEX (uk_turn_id)',sql)
                self.assertIn('cancel_requested IS NULL',sql)
                executable=sql.replace(' FORCE INDEX (uk_turn_id)','').replace(' FOR UPDATE','').replace('%s','?')
                for status,cancel,deleted,owner,cid,tid,expected in (
                    ('running',None,0,values[2],values[1],values[0],1),
                    ('running','2026-12-16 12:00:00.123456',0,values[2],values[1],values[0],0),
                    ('cancelled',None,0,values[2],values[1],values[0],0),
                    ('completed',None,0,values[2],values[1],values[0],0),
                    ('running',None,1,values[2],values[1],values[0],0),
                    ('running',None,0,'d'*32,values[1],values[0],0),
                    ('running',None,0,values[2],'d'*32,values[0],0),
                    ('running',None,0,values[2],values[1],'d'*32,0),
                ):
                    conn.execute('DELETE FROM turns')
                    conn.execute('INSERT INTO turns VALUES(?,?,?,?,?,?)',(tid,cid,owner,status,cancel,deleted))
                    result=conn.execute(executable,values)
                    actual=len(result.fetchall()) if sql.startswith('SELECT') else result.rowcount
                    self.assertEqual(actual,expected,(sql,status,cancel,deleted,owner,cid,tid))
                conn.execute('DELETE FROM turns')
                conn.execute('INSERT INTO turns VALUES(?,?,?,?,?,?)',(*values,'running',None,0))
                bad=executable.replace('cancel_requested IS NULL','cancel_requested=0')
                result=conn.execute(bad,values)
                self.assertEqual(len(result.fetchall()) if sql.startswith('SELECT') else result.rowcount,0)

    def test_complete_seed_lock_order_and_sandbox_caller_are_shared(self):
        flow=self.flow();case=self.fixture(flow);events=[]
        cur=Mock();cur.rowcount=1
        @contextmanager
        def transaction():
            events.append('begin');yield cur;events.append('commit')
        def fence(cursor,cid,lease):
            self.assertIs(cursor,cur);events.append('parent')
            return {'owner_id':case['uid'],'director_turn_id':case['tid']}
        def execute(sql,args):
            self.assertEqual(events[-1],'parent');self.assertIn('UPDATE turns',sql);events.append('turn')
        def release(cursor,kind,tid):
            self.assertEqual(events[-1],'turn');self.assertEqual((kind,tid),('turn',case['tid']));events.append('material')
        cur.execute.side_effect=execute
        with patch.object(shoot.db,'tx',transaction),patch.object(shoot.db,'fence',side_effect=fence), \
                patch.object(shoot.materials,'release',side_effect=release):shoot.complete_seed(case)
        self.assertEqual(events,['begin','parent','turn','material','commit'])
        self.assertIs(matrix.complete_seed,shoot.complete_seed)

    def test_cleanup_false_cannot_emit_a_success_receipt(self):
        flow=self.flow();case=self.fixture(flow)
        with patch.object(shoot,'cleanup',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'no success receipt'):flow.cleanup(case)
        self.assertTrue(flow.report['credit_budget']['blocked'])
        self.assertFalse(flow.report['passed'])

    def test_cancelled_original_can_finish_but_credits_are_not_refunded(self):
        flow = self.flow(4); case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, _, _, _, _):
            jid = shoot.submit(case,plan,manifest,'shot_01',budget=flow)
        flow.record_cancel(jid)
        with self.assertRaisesRegex(RuntimeError,'repeat'): flow.record_cancel(jid)
        rows = self.terminal_rows(flow,jid)
        with self.assertRaisesRegex(RuntimeError,'Unverified'):
            flow.settle(jid,'cancelled',rows=rows)
        with self.assertRaisesRegex(ValueError,'unsupported cancellation'):
            flow.settle(jid,'completed',rows=rows)
        flow.attempt(jid).update(cancel_outcome='cannot_cancel', accepted_request=dict(rows[0],state='accepted'))
        flow.settle(jid,'completed',rows=rows)
        with patch.object(shoot,'cleanup',return_value=True): flow.cleanup(case)
        flow.result({'case':'controlled_cancel','passed':True});flow.finish()
        saved=json.loads(flow.output.read_text())
        self.assertTrue(saved['passed']);self.assertEqual(saved['credit_budget']['reserved_credits'],4)
        with self.assertRaisesRegex(RuntimeError,'remaining'): flow.available()


    def test_missing_targets_and_unknown_history_never_settle(self):
        flow = self.flow(); case = self.fixture(flow)
        with self.transport(flow) as (plan, manifest, _, _, _, _):
            jid = shoot.submit(case,plan,manifest,'shot_01',budget=flow)
        for state in ('unknown','closed_unknown','expired_unknown','accepted','submitting','collecting','cancelled'):
            with self.subTest(state=state):
                with self.assertRaisesRegex(RuntimeError,'unresolved'):
                    flow.settle(jid,'failed',rows=self.terminal_rows(flow,jid,state))
                self.assertTrue(flow.report['credit_budget']['blocked'])
        rows=self.terminal_rows(flow,jid)
        flow.attempt(jid)['shot_ids'].append('missing_original_target')
        with self.assertRaisesRegex(RuntimeError,'unresolved'): flow.settle(jid,'failed',rows=rows)
        self.assertTrue(flow.report['credit_budget']['blocked'])
        flow.attempt(jid)['shot_ids']=['shot_01']
        with self.assertRaisesRegex(RuntimeError,'completed receipt'):
            flow.settle(jid,'completed',rows=self.terminal_rows(flow,jid,'rejected'))
        self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_fixed_point_provider_quote_never_rounds_or_casts_through_float(self):
        self.assertEqual(journal.quoted_credits('200.0000'), 200)
        for raw in (0, '0.0000', '200.0001', '1.0e2', '20.00000', True, 20.0, -1):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                journal.quoted_credits(raw)

    def test_malformed_quote_stops_before_any_paid_submission(self):
        from copy import deepcopy
        flow=self.flow();case=self.fixture(flow)
        attempt=flow.begin(case,'run-original',{},'smoke',['shot_01'])
        original={'approval_id':'c'*32,'status':'pending','quote':{'domain':'video','phase':'smoke','direct':True,'supports_cancel':False,
                  'estimated_credits':4,'items':[{'id':'shot_01','credits':4}]}}
        variants=[{'status':'approved'}, {'quote':{**original['quote'],'direct':False}},
                  {'quote':{**original['quote'],'supports_cancel':None}}, {'quote':{**original['quote'],'estimated_credits':True}},
                  {'quote':{**original['quote'],'items':[None]}},
                  {'quote':{**original['quote'],'items':[{'id':'other','credits':4}]}},
                  {'quote':{**original['quote'],'items':[{'id':'shot_01','credits':3}]}},
                  {'quote':{**original['quote'],'domain':'image'}}]
        for delta in variants:
            with self.subTest(delta=delta):
                with self.assertRaises(ValueError): flow.reserve(attempt,{**deepcopy(original),**delta},
                    dict(approval_id=original['approval_id'], phase='smoke', shot_ids=['shot_01']))
                self.assertEqual(flow.report['credit_budget']['reserved_credits'],0)
                self.assertTrue(flow.report['credit_budget']['blocked'])

    def test_sandbox_terminal_checks_exact_original_job_and_recorded_slot_limit(self):
        flow=self.flow();case=self.fixture(flow)
        with patch('shared.runtime_config.value',return_value=7): attempt=flow.begin_sandbox(case,{'input_mode':'none'})
        self.assertEqual(attempt['limits']['SANDBOX_CAPACITY'],7)
        flow.submitted(attempt,{'job_id':'9'*32});flow.record_restart('9'*32)
        with self.assertRaisesRegex(RuntimeError,'repeat'):flow.record_restart('9'*32)
        cur=Mock();cur.fetchone.return_value=None
        @contextmanager
        def transaction():yield cur
        with patch.object(journal.db,'tx',transaction):flow.settle_sandbox('9'*32,{'revision':1,'execution_revision':1})
        self.assertEqual(cur.execute.call_count,2)
        for call in cur.execute.call_args_list:
            self.assertIn('LIMIT 1',call.args[0]);self.assertEqual(call.args[1],('9'*32,))
        self.assertFalse(flow.report['credit_budget']['blocked'])
        self.assertEqual(flow.report['credit_budget']['reserved_credits'],0)


class ActualCompilerQuote(unittest.TestCase):
    def test_real_local_compiler_dry_run_quote_matches_budget_protocol(self):
        from shared.direct_admission import Sale, public_quote
        from shared.media_routes import RouteChoice
        from test_direct_offers import make_offers
        from test_direct_story import build, state

        offers = make_offers('ark-video')
        offer = offers.resolve('video', 'sed2')
        choice = RouteChoice(role='video', explicit=offer.route.ref, selection_revision=3)
        with patch.object(journal.db, 'tx', side_effect=AssertionError('offline SQL')):
            story = build(state(), 'ark-video', route=offer.route, policy_for=offer.policy_for)
            sale = Sale.from_plans(story.plans, offers.registry, choice)
            quote = public_quote(sale, None, 'batch')
        self.assertEqual(quote['estimated_credits'], '4.0000')
        self.assertEqual(quote['items'][0]['credits'], quote['estimated_credits'])
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data') as folder:
            root = Path(folder)
            with patch.object(journal, 'DATA', root), redirect_stdout(io.StringIO()):
                flow = journal.PaidInvocation(root/'quote.json', 4)
                with patch.object(shoot, 'create_case', side_effect=lambda items, original_identity: original_identity):
                    case = flow.create_case([])
                attempt = flow.begin(case, 'run', {}, 'batch', ['s'])
                flow.reserve(attempt, {'approval_id':'c'*32,'status':'pending','quote':quote},
                             {'approval_id':'c'*32,'phase':'batch','shot_ids':['s']})
                self.assertEqual(flow.report['credit_budget']['reserved_credits'], 4)


if __name__ == '__main__': unittest.main()
