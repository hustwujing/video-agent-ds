"""Strict paid audit counterexamples. Offline evidence only."""
from contextlib import redirect_stdout
from io import StringIO
import json
from hashlib import sha256
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.real_machine_acceptance import ProcessCollector, FileLogCapture, evaluate_collected, evidence_record
from legacy_shoot_capture import exact_generation, run_verified
from shared import direct_execution, direct_takes
from shared.credit_pricing import credit_units


class ShootProofTests(unittest.TestCase):
    def setUp(self):
        self.ids = dict(conversation_id='cid',job_id='job')
        self.key = direct_execution.request_key('job','shot')
        self.provider = dict(self.ids,request_key=self.key)
        self.task = dict(self.provider,provider_job_id='task')
        self.events = [
            dict(self.provider,event='media.direct.observed',operation='submit',state='accepted'),
            dict(self.provider,event='media.direct.observed',operation='query',state='completed'),
            dict(self.ids,event='media.direct.finishing',status='completed')]
        request = dict(self.provider,item_id='shot',task_id='task',state='completed')
        self.attempt = dict(cid='cid',job_id='job',turn_id='tid',approval_id='approval',state='completed',
                            settled=True,reserved_credits=1,shot_ids=['shot'], settled_units=credit_units(1),
                            quote=dict(items=[dict(id='shot', credits=1)], supports_cancel=False),
                            direct_receipts=[self.receipt(request)],provider_requests=[request])

    def receipt(self, row):
        return dict(row,media_kind='video',delivery_digest='b'*64,charged_target='shot',settled_units=credit_units(1))

    def test_wire_and_terminal_match_the_original_task(self):
        rows = [dict(r,identities=r) for r in self.events]
        self.assertTrue(exact_generation(self.attempt,rows))
        for index in range(len(rows)):
            with self.subTest(index=index):
                self.assertFalse(exact_generation(self.attempt,rows[:index]+rows[index+1:]))
                self.assertFalse(exact_generation(self.attempt,rows+[rows[index]]))
        for change in (dict(task_id='other'),dict(request_key='other'),dict(item_id='other')):
            receipt = dict(self.attempt['provider_requests'][0], **change)
            self.assertFalse(exact_generation(dict(self.attempt,provider_requests=[receipt]),rows))

    def test_cancelled_is_verified_only_if_original_task_was_drained(self):
        rows = [dict(r,identities=r) for r in self.events]
        accepted = dict(self.attempt['provider_requests'][0],state='accepted')
        attempt = dict(self.attempt,accepted_request=accepted,cancel_intent=dict(job_id='job',cid='cid'),
                       cancel_outcome='cannot_cancel')
        self.assertTrue(exact_generation(attempt,rows,cancelled=True))
        self.assertFalse(exact_generation(attempt,rows))
        for change in (dict(cancel_intent={}), dict(cancel_outcome='cancelled'), dict(state='cancelled'),
                       dict(accepted_request=dict(accepted,task_id='wrong')),dict(settled_units=0)):
            self.assertFalse(exact_generation(dict(attempt,**change),rows,cancelled=True))

    def test_restart_proof_binds_supervisors_and_supplier_receipt(self):
        from legacy_shoot_capture import ShootCapture
        def inventory(pid):
            return dict(supervisors=[dict(supervisor_pid=pid,pid=11*pid)])
        def service(pid):
            return dict(worker=dict(MainPID=str(pid),InvocationID=str(pid),NRestarts='0'))
        intent = dict(job_id='job',original=self.task,pending_after_restart=True,before=service(1),after=service(2))
        capture = ShootCapture.__new__(ShootCapture)
        capture.selector = 'paid_restart_after_acceptance'
        capture.offset = 0
        capture.pool = Mock(before=inventory(1))
        capture.pool.snapshot.return_value = inventory(2)
        capture.budget = SimpleNamespace(report=dict(attempts=[dict(self.attempt,restart_intent=intent)]))
        intent['original'] = dict(request_key=self.key,task_id='task',state='accepted')
        self.attempt['direct_receipts'][0]['attempt_id'] = 123
        capture.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = capture.directory/'worker.log'
        log.touch()
        capture.media_source = 'service_log_0'
        capture.collector = ProcessCollector()
        source = FileLogCapture([log],capture.collector)
        with log.open('w') as stream:
            for index,row in enumerate(self.events):
                fields = (dict(route='ark-video', attempt='123',upstream_id_sha256=sha256(b'task').hexdigest())
                          if index < 2 else dict(committed=True,asset_count=1))
                stream.write(json.dumps(dict(row,turn_id='tid',pid=11 if index == 0 else 22,
                                             service='media-worker',**fields))+'\n')
        source.finish(directory=capture.directory)
        self.assertTrue(capture.pool_receipt()['complete'])
        proof = json.loads((capture.directory/'restart-wire.json').read_bytes())
        self.assertEqual([q['pid'] for q in proof['replacement_queries']], [22])
        self.assertEqual(proof['submit_pid'],11)
        for field, value in [('job_id','another'),('pending_after_restart',False),('after',service(3)),
                             ('original',dict(request_key='other',task_id='task'))]:
            with patch.dict(intent,{field:value}), self.assertRaises(ValueError):
                capture.pool_receipt()
        capture.pool.snapshot.return_value = dict(supervisors=[dict(supervisor_pid=2, pid=23)])
        with self.assertRaisesRegex(ValueError,'replacement'):
            capture.pool_receipt()
        capture.pool.snapshot.return_value = inventory(2)
        (capture.directory/'service_log_0.raw.log').write_bytes(b'')
        with self.assertRaisesRegex(ValueError,'snapshot changed'):
            capture.pool_receipt()

    def test_restart_requires_real_media_log_before_submission(self):
        action = Mock()
        with self.assertRaisesRegex(ValueError, 'actual media process log'):
            run_verified(SimpleNamespace(report={}), 'paid_restart_after_acceptance', [], action)
        action.assert_not_called()

    def test_two_collectors_and_original_delivery(self):
        selector = 'paid_v3_gesture_control'
        root = Path(__file__).resolve().parents[1]
        case = next(c for c in json.loads((root/'tests/real_machine_cases.json').read_text())['cases']
                    if c['selector']==selector)
        for absent in (False,True):
            with tempfile.TemporaryDirectory(dir=root/'.data') as folder, patch('legacy_shoot_capture.MediaPoolProof') as pool:
                log = Path(folder)/'media.log'
                log.touch()
                pool.return_value.log = log
                pool.return_value.before = {}
                pool.return_value.finish.return_value = {'complete':True}
                cid = dict(cid='cid',tid='tid')
                budget = SimpleNamespace(output=Path(folder)/'report.json',result=Mock(),
                                         report=dict(attempts=[],credit_budget=dict(blocked=False),
                                                     fixtures=[dict(identity=cid,cleanup_complete=True)]))
                outer = ProcessCollector()
                outer.add_source('process_output')
                capture = FileLogCapture([log],outer)
                def action():
                    budget.audit.submit(cid,'submit_when_admitted',lambda:dict(job_id='job'))
                    budget.report['attempts'].append(self.attempt)
                    with log.open('a') as out:
                        for r in self.events:
                            if absent and r.get('operation')=='submit':
                                continue
                            out.write(json.dumps(r)+'\n')
                    return dict(case=selector,passed=True,job_id='job',asset_id=direct_takes.asset_id('job','shot'),duration_sec=4,request_key=self.key,
                                shot_id='shot',task_id='task',version=1,
                                video_packets=20,content=dict(bytes=12,sha256='b'*64))
                output = StringIO()
                with redirect_stdout(output):
                    if absent:
                        with self.assertRaises(ValueError):
                            run_verified(budget,selector,[log],action)
                    else:
                        run_verified(budget,selector,[log],action)
                outer.feed('process_output',output.getvalue().encode())
                outer.finish_source('process_output')
                capture.finish()
                gate = evaluate_collected(case,evidence_record(selector,output.getvalue()),outer.report())
                self.assertEqual(gate['status'],'needs_review' if absent else 'passed',gate['reasons'])
                self.assertIsNone(budget.audit)

    def test_multiple_original_approvals_cannot_exchange_turns_or_tasks(self):
        from legacy_shoot_capture import ShootCapture
        for change in (True,False):
            audit = ShootCapture.__new__(ShootCapture)
            audit.offset=0
            audit.media_source='service_log_2'
            audit.selector='paid_generation_change_mind' if change else 'paid_v3_trouble_sequential'
            audit.returned=[]
            audit.calls=[]
            attempts,fixtures,rows,videos=[],[],[],[]
            for index in range(2 if change else 3):
                cid,tid,jid,task,key,approval=[prefix+str(index) for prefix in ('c','t','j','p','k','a')]
                audit.returned.append(jid)
                audit.calls.append(dict(name='submit_when_admitted',conversation_id=cid,turn_id=tid))
                cancelled=change and index==0
                key = direct_execution.request_key(jid,'shot')
                request = dict(conversation_id=cid,job_id=jid,task_id=task,request_key=key,item_id='shot',state='completed')
                attempt=dict(self.attempt,cid=cid,turn_id=tid,job_id=jid,approval_id=approval,
                             provider_requests=[request],direct_receipts=[self.receipt(request)])
                if cancelled:
                    attempt.update(cancel_intent=dict(job_id=jid,cid=cid),cancel_outcome='cannot_cancel',
                                   accepted_request=dict(request,state='accepted'))
                    audit.calls.append(dict(name='media.cancel',conversation_id=cid,turn_id=tid))
                videos.append(dict(asset_id=direct_takes.asset_id(jid,'shot'),duration_sec=4,packets=1,
                                   job_id=jid,shot_id='shot',task_id=task,version=1,request_key=key,
                                   content=dict(bytes=1,sha256='b'*64)))
                attempts.append(attempt)
                fixtures.append(dict(identity=dict(cid=cid,tid=tid),cleanup_complete=True,prompt_sha256=key))
                for event in self.events:
                    ids=dict(conversation_id=cid,job_id=jid,turn_id=tid)
                    if 'request_key' in event:
                        ids['request_key']=key
                    if 'provider_job_id' in event:
                        ids['provider_job_id']=task
                    rows.append(dict(event,identities=ids,source_id=audit.media_source))
            audit.budget=SimpleNamespace(report=dict(attempts=attempts,fixtures=fixtures,credit_budget=dict(blocked=False)))
            result=dict(passed=True,videos=videos)
            if change:
                result.update(replacement_job_id='j1',original_job_id='j0',cancel_outcome='cannot_cancel',original_provider_task='p0',replacement_provider_tasks=['p1'])
            else:
                result.update(jobs=list(audit.returned),provider_tasks=['p0','p1','p2'])
            self.assertTrue(audit.verify(result,rows))
            with patch.dict(videos[0]['content'], sha256='a'*64):
                self.assertFalse(audit.verify(result,rows))
            with patch.dict(audit.calls[0],turn_id='t1'):
                self.assertFalse(audit.verify(result,rows))
            with patch.dict(attempts[0]['provider_requests'][0],task_id='p1'):
                self.assertFalse(audit.verify(result,rows))
            with patch.dict(fixtures[0],cleanup_complete=False):
                self.assertFalse(audit.verify(result,rows))

    def test_sandbox_receipt_persisted_before_cleanup_or_process_review(self):
        from seeded_sandbox_receipts import SandboxCapture
        audit = SandboxCapture.__new__(SandboxCapture)
        snapshot = dict(conversation_id='owned',executions=[])
        with tempfile.TemporaryDirectory() as folder, patch('real_edit_acceptance.sql_snapshot',return_value=snapshot):
            audit.directory = Path(folder)
            path = audit.directory/'sql.json'
            with self.assertRaises(ValueError):
                audit.save_snapshot('foreign')
            self.assertFalse(path.exists())
            audit.save_snapshot('owned')
            with self.assertRaises(FileExistsError):
                audit.save_snapshot('owned')
            self.assertEqual(snapshot, json.loads(path.read_bytes()))

    def test_active_sandbox_only_accepts_original_unfinished_tool(self):
        from seeded_sandbox_receipts import SandboxCapture
        import os
        original=dict(event='tool.start',job_id='j',conversation_id='c',turn_id='t',sequence=4,
                      execution_id='e',execution_revision=0,operation='execute_python',outcome='started',call_id='e:1')
        for kind in ('active','finished','timeout'):
            with tempfile.TemporaryFile() as log:
                audit=SandboxCapture.__new__(SandboxCapture)
                audit.media_source='media'
                audit.capture=SimpleNamespace(files=[('media',None,log.fileno(),os.fstat(log.fileno()),None)])
                log.write((json.dumps(dict(original,job_id='other'))+'\n').encode())
                log.write((json.dumps(original)+'\n').encode())
                if kind!='active':
                    log.write((json.dumps(dict(original,event='tool.end'))+'\n').encode())
                if kind=='finished':
                    log.write((json.dumps(dict(original,event='job.end'))+'\n').encode())
                log.flush()
                case=dict(cid='c',tid='t')
                if kind=='active':
                    self.assertEqual(audit.running_tool(case,'j')['call_id'],'e:1')
                elif kind=='finished':
                    with self.assertRaises(ValueError):
                        audit.running_tool(case,'j')
                else:
                    with patch('seeded_sandbox_receipts.time.monotonic',side_effect=[0,1,190]),self.assertRaises(TimeoutError):
                        audit.running_tool(case,'j')
