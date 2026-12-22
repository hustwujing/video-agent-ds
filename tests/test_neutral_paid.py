"""Offline protocol counterexamples only. No runner, external tool, DB or network."""
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from shared import db, direct_execution, direct_takes
from shared.credit_pricing import CreditPolicy, credit_units
from legacy_shoot_capture import ShootCapture, run_verified
from scripts.real_machine_acceptance import ProcessCollector, FileLogCapture, evaluate_collected, evidence_record
from material_shoot_direct import Unsupported, ledger
import neutral_paid as neutral
import run_real_paid_matrix as matrix
from test_direct_offers import make_offers
from test_direct_story import state


class NeutralControls(unittest.TestCase):
    def setUp(self):
        for name in ('socket.socket.connect','shared.db.connect','subprocess.run'):
            self.enterContext(patch(name, side_effect=AssertionError('offline only')))

    def test_manifest_and_explicit_single_selection(self):
        path = Path(__file__).parent / 'real_machine_cases.json'
        cases = json.loads(path.read_text())['cases']
        for selector, seconds in ((neutral.BATCH,4800),(neutral.SEQUENTIAL,10800)):
            row, = [row for row in cases if row['selector'] == selector]
            self.assertEqual(row['suite_args'][:2], ['--case', selector])
            self.assertEqual(row['execution_class'], 'exclusive')
            self.assertEqual(row['fidelity'], 'end_to_end_no_mock')
            self.assertEqual(row['requires_env_values'], {'XIAOBAI_RUN_PAID_MATERIAL_SHOOT':'1'})
            self.assertFalse(row['acceptance_policy']['expected_errors'])
            self.assertEqual(matrix.invocation_seconds(selector,2400), seconds)
            for amount in (600,1000):
                neutral.require_selection([selector], amount, ['media'])
            for amount in (599,1001):
                with self.assertRaises(ValueError):
                    neutral.require_selection([selector], amount, ['media'])
            with self.assertRaises(ValueError):
                neutral.require_selection([selector], 1000, [])
            with self.assertRaises(ValueError):
                neutral.require_selection([selector,selector], 1000, ['media'])

    def test_compiled_target_identity_and_exact_approval(self):
        route = make_offers('ark-video').resolve('video','sed2','ark').route
        case = dict(uid='a'*32,cid='b'*32)
        policy = CreditPolicy(unit_weight=50, reference_weight=0, minimum=0)
        offer = SimpleNamespace(route=route, ttl_seconds=600, policy_for=Mock(return_value=policy))
        for scopes in neutral.SCOPES.values():
            for targets in scopes:
                plan = state()
                rows = [dict(plan['video_shots'][0],**shot) for shot in neutral.script(targets)]
                plan.update(video_shots=rows, blueprint_id='free_create', design_image_stage=[])
                def check():
                    return neutral.preflight(case,plan,{},offer,targets)
                original = check()
                items = [dict(id=t,credits='200.0000') for t in targets]
                attempt = dict(quote=dict(items=items))
                neutral.check_approval(attempt, original, original['quote_digest'])
                with self.assertRaises(ValueError):
                    neutral.check_approval(attempt, original, '0'*64)
                with patch.dict(items[0], credits=201), self.assertRaises(ValueError):
                    neutral.check_approval(attempt, original, original['quote_digest'])
                with patch.dict(rows[0], prompt='另一段风景'), self.assertRaises(ValueError):
                    check()
                with patch.dict(rows[0], duration_sec=5), self.assertRaises(ValueError):
                    check()
                with patch.dict(plan, bound_characters=[{}]), self.assertRaises(ValueError):
                    check()
                with patch.object(offer,'policy_for',return_value=CreditPolicy(unit_weight=49,reference_weight=0,minimum=0)), self.assertRaises(ValueError):
                    check()
        for ids in ((),neutral.TARGETS[::-1], ('shot_04',), ('shot_01','shot_01')):
            with self.assertRaises(ValueError):
                neutral.script(ids)

    def test_no_next_approval_on_unknown_or_scope_change(self):
        for error in (TimeoutError(), Unsupported('unavailable','unavailable',{})):
            success = dict(job_id='first',provider_tasks=['task'],videos=[])
            with patch.object(matrix,'normal',side_effect=[success,error]) as send:
                with self.assertRaises((TimeoutError,RuntimeError)) as raised:
                    matrix.neutral_control(neutral.SEQUENTIAL, Mock())
                self.assertNotIsInstance(raised.exception,Unsupported)
                self.assertEqual([c.args[2] for c in send.call_args_list], [['shot_01'],['shot_02']])

    def proof(self, selector):
        audit = ShootCapture.__new__(ShootCapture)
        audit.offset, audit.returned, audit.calls = 0, [], []
        audit.media_source, audit.selector = 'service_log_1', selector
        budget = dict(reserved_credits=600, blocked=False)
        entries, fixtures, logs, videos, tasks = [], [], [], [], []
        audit.budget = SimpleNamespace(report=dict(attempts=entries,fixtures=fixtures,credit_budget=budget))
        for i, targets in enumerate(neutral.SCOPES[selector]):
            cid, uid, tid, jid, aid = (k+str(i) for k in ('c','u','t','j','a'))
            digest = db.fingerprint(targets)
            hashes = {k:db.fingerprint(neutral.PROMPTS[k]) for k in targets}
            fixtures.append(dict(identity=dict(cid=cid,uid=uid,tid=tid),cleanup_complete=True,
                                 neutral=dict(prompt_hashes=hashes,quote_digest=digest)))
            audit.returned.append(jid)
            for operation in ('generation_approval','submit_when_admitted'):
                audit.calls.append(dict(name=operation, conversation_id=cid,turn_id=tid))
            ids = dict(conversation_id=cid,job_id=jid)
            order = 'direct.' + aid
            units = credit_units(200)
            total = units * len(targets)
            quote = dict(items=[dict(id=t, credits=200) for t in targets])
            attempt = dict(cid=cid,uid=uid,turn_id=tid,approval_id=aid,job_id=jid,shot_ids=list(targets),
                           quote_digest=digest,phase='batch' if selector == neutral.BATCH else 'smoke',
                           state='completed',settled=True,quote=quote,reserved_credits=200*len(targets),
                           settled_units=total,provider_requests=[],direct_receipts=[])
            txs = [dict(kind='grant',account_version=1,units=total,available_after=total,frozen_after=0),
                   dict(kind='freeze',account_version=2,units=total,available_after=0,frozen_after=total,order_key=order)]
            for j, target in enumerate(targets):
                task = 'task-'+target
                tasks.append(task)
                key = direct_execution.request_key(jid,target)
                sha = db.fingerprint(task)
                request = dict(ids,item_id=target,task_id=task,request_key=key,state='completed')
                attempt['provider_requests'].append(request)
                attempt['direct_receipts'].append(dict(request, media_kind='video',charged_target=target,
                                                       settled_units=units,delivery_digest=sha))
                videos.append(dict(asset_id=direct_takes.asset_id(jid,target),job_id=jid,shot_id=target,
                                   version=1,task_id=task,request_key=key,packets=96,duration_sec=4,
                                   content=dict(bytes=123,sha256=sha)))
                for operation, status in [('submit','accepted'),('query','completed')]:
                    logs.append(dict(event='media.direct.observed',identities=dict(ids,request_key=key),
                                     source_id=audit.media_source,operation=operation,state=status))
                txs.append(dict(kind='settle',order_key=order,target=target,account_version=3+j,units=units,
                                available_after=0,frozen_after=total-units*(j+1)))
            logs.append(dict(event='media.direct.finishing',identities=ids,status='completed',source_id=audit.media_source))
            cur = Mock()
            cur.fetchall.return_value = txs
            attempt['credit_transactions'] = ledger(cur,uid,attempt)
            entries.append(attempt)
        result = dict(case=selector,passed=True,jobs=list(audit.returned),videos=videos,provider_tasks=tasks)
        return audit, result, logs

    def test_distinct_jobs_and_three_original_receipts_required(self):
        for selector in neutral.SCOPES:
            audit, result, rows = self.proof(selector)
            self.assertTrue(audit.verify(result, rows))
            attempts = audit.budget.report['attempts']
            self.assertFalse(audit.verify(result, rows[1:]))
            self.assertFalse(audit.verify(result, [rows[0], *rows]))
            changes = [
                (result,dict(videos=result['videos'][::-1])),
                (result,dict(provider_tasks=[])),
                (attempts[0],dict(quote_digest='different')),
                (attempts[0]['credit_transactions'][-1],dict(frozen_after=1)),
                (attempts[0],dict(settled_units=0)),
                (audit.budget.report['fixtures'][0],dict(cleanup_complete=False)),
                (result['videos'][0],dict(content=result['videos'][1]['content'])),
                (audit.calls[0],dict(name='another_tool')),
            ]
            if selector == neutral.SEQUENTIAL:
                changes.append((attempts[1],dict(approval_id=attempts[0]['approval_id'])))
            for obj, change in changes:
                with self.subTest(key=list(change)), patch.dict(obj,change):
                    self.assertFalse(audit.verify(result,rows))

    def test_nested_collectors_link_serial_and_grouped_calls(self):
        root = Path(__file__).resolve().parents[1]
        catalog = json.loads((root / 'tests/real_machine_cases.json').read_text())['cases']
        for selector in neutral.SCOPES:
            row, = [c for c in catalog if c['selector'] == selector]
            proof, result, logs = self.proof(selector)
            with tempfile.TemporaryDirectory(dir=root/'.data') as folder, patch('legacy_shoot_capture.MediaPoolProof') as pool:
                log = Path(folder)/'media.log'
                log.touch()
                pool.return_value.log = log
                pool.return_value.before = {}
                pool.return_value.finish.return_value = {'complete':True}
                budget = SimpleNamespace(output=Path(folder)/'report.json',result=Mock(),
                                         report=dict(proof.budget.report,attempts=[]))
                outer = ProcessCollector()
                outer.add_source('process_output')
                capture = FileLogCapture([log],outer)

                def action():
                    for attempt in proof.budget.report['attempts']:
                        identity = dict(cid=attempt['cid'],tid=attempt['turn_id'])
                        ids = dict(conversation_id=identity['cid'],turn_id=identity['tid'],request_id=budget.audit.run_id)
                        budget.audit.call(ids, 'generation_approval', lambda:attempt['quote'],
                                          lambda q:dict(result_category='direct_quote',result_count=len(q['items'])))
                        budget.audit.submit(identity,'submit_when_admitted',lambda:attempt)
                        budget.report['attempts'].append(attempt)
                    with log.open('a') as out:
                        for item in logs:
                            out.write(json.dumps({**item, **item['identities']})+'\n')
                    return result

                output = StringIO()
                with redirect_stdout(output):
                    run_verified(budget,selector,[log],action)
                outer.feed('process_output',output.getvalue().encode())
                outer.finish_source('process_output')
                capture.finish()
                gate = evaluate_collected(row,evidence_record(selector,output.getvalue()),outer.report())
                self.assertEqual(gate['status'],'passed',gate['reasons'])
