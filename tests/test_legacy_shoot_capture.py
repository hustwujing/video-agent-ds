"""Strict paid audit counterexamples. Offline evidence only."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.real_machine_acceptance import ProcessCollector, FileLogCapture, evaluate_collected, evidence_record
from legacy_shoot_capture import exact_generation, run_verified


class ShootProofTests(unittest.TestCase):
    def setUp(self):
        self.ids = dict(conversation_id='cid',job_id='job')
        self.provider = dict(self.ids,request_key='key')
        self.task = dict(self.provider,provider_job_id='task')
        self.events = [
            dict(self.ids,event='job.start',phase='queued'),
            dict(self.provider,event='provider.submit.start'),
            dict(self.provider,event='updream.generate.invoked',params_sha256='a'*64,invocation_state='returned'),
            dict(self.task,event='provider.submit.end',status='accepted'),
            dict(self.task,event='provider.wait.start'),
            dict(self.task,event='provider.wait.end',status='completed'),
            dict(self.ids,event='job.end',status='completed')]
        self.attempt = dict(cid='cid',job_id='job',turn_id='tid',approval_id='approval',state='completed',
                            settled=True,reserved_credits=1,shot_ids=['shot'],
                            provider_requests=[dict(self.provider,item_id='shot',task_id='task',state='completed')])

    def test_bind_final_takes_beside_reference_assets(self):
        from legacy_shoot_capture import delivered_videos
        jid = '1234abcd' + 'e'*24
        assets, requests, videos = [], [], []
        for i in range(3):
            shot, task = f'shot_{i}', f'task_{i}'
            name = f'{shot}_v1.mp4'
            assets.extend([dict(id=f'ref{i}',name=f'1234abcd-{i}-{shot}_silent_up.mp4'),
                           dict(id=f'take{i}',name=f'1234abcd-{i+3}-{name}')])
            requests.append(dict(job_id=jid, item_id=shot,task_id=task,state='completed'))
            videos.append(dict(shot_id=shot,task_id=task,version=1,status='completed',
                               local_path='generated/'+name,tech_ok=True))
        def matched():
            return delivered_videos(jid,assets,dict(video_results=videos),requests[::-1],3)
        self.assertEqual([v['id'] for v, _ in matched()], ['take0','take1','take2'])
        for change in (dict(version=2),dict(tech_ok=False),dict(shot_id='shot_1'),
                       dict(task_id='task_1'),dict(media_job_id='different'),dict(status='failed'),
                       dict(local_path='shot_0_silent_up.mp4')):
            with patch.dict(videos[0], change), self.assertRaises(ValueError):
                matched()
        with patch.dict(assets[1], name='1234abcd-3-unrelated-shot_0_v1.mp4'), self.assertRaises(ValueError):
            matched()
        assets.append(dict(assets[1],id='duplicate'))
        with self.assertRaises(ValueError):
            matched()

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
        rows[-1]['status'] = 'cancelled'
        pause = [dict(event=e,phase='recover_provider',identities=self.ids) for e in ('job.deferred','job.start')]
        rows[4:4] = pause
        attempt = dict(self.attempt,state='cancelled',cancel_intent=dict(job_id='job',cid='cid'))
        self.assertTrue(exact_generation(attempt,rows,cancelled=True))
        self.assertFalse(exact_generation(attempt,rows))
        self.assertFalse(exact_generation(attempt,rows[:4]+rows[5:],cancelled=True))
        self.assertFalse(exact_generation(dict(attempt,cancel_intent={}),rows,cancelled=True))
        self.assertFalse(exact_generation(attempt,rows[:-2]+rows[-1:],cancelled=True))

    def test_restart_proof_binds_supervisors_and_supplier_receipt(self):
        from legacy_shoot_capture import ShootCapture
        def inventory(pid):
            return dict(supervisors=[dict(supervisor_pid=pid)])
        def service(pid):
            return dict(worker=dict(MainPID=str(pid),InvocationID=str(pid),NRestarts='0'))
        intent = dict(job_id='job',original=self.task,pending_after_restart=True,before=service(1),after=service(2))
        capture = ShootCapture.__new__(ShootCapture)
        capture.selector = 'paid_restart_after_acceptance'
        capture.offset = 0
        capture.pool = Mock(before=inventory(1))
        capture.pool.snapshot.return_value = inventory(2)
        capture.budget = SimpleNamespace(report=dict(attempts=[dict(self.attempt,restart_intent=intent)]))
        intent['original'] = dict(request_key='key',task_id='task')
        self.assertTrue(capture.pool_receipt()['complete'])
        for field, value in [('job_id','another'),('pending_after_restart',False),('after',service(3)),
                             ('original',dict(request_key='other',task_id='task'))]:
            with patch.dict(intent,{field:value}), self.assertRaises(ValueError):
                capture.pool_receipt()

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
                            if absent and r['event']=='updream.generate.invoked':
                                continue
                            out.write(json.dumps(r)+'\n')
                    return dict(case=selector,passed=True,job_id='job',asset_id='video',duration_sec=2,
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
                state='cancelled' if cancelled else 'completed'
                attempt=dict(self.attempt,cid=cid,turn_id=tid,job_id=jid,approval_id=approval,state=state,
                             provider_requests=[dict(conversation_id=cid,job_id=jid,task_id=task,
                                                     request_key=key,item_id='shot',state='completed')])
                if cancelled:
                    attempt.update(cancel_intent=dict(job_id=jid,cid=cid))
                else:
                    videos.append(dict(asset_id='v'+str(index),duration_sec=1,packets=1,
                                       job_id=jid,shot_id='shot',task_id=task,version=1,
                                       content=dict(bytes=1,sha256='f'*64)))
                attempts.append(attempt)
                fixtures.append(dict(identity=dict(cid=cid,tid=tid),cleanup_complete=True))
                for event in self.events:
                    ids=dict(conversation_id=cid,job_id=jid,turn_id=tid)
                    if 'request_key' in event:
                        ids['request_key']=key
                    if 'provider_job_id' in event:
                        ids['provider_job_id']=task
                    rows.append(dict(event,identities=ids,source_id=audit.media_source))
                rows[-1]['status']=state
            audit.budget=SimpleNamespace(report=dict(attempts=attempts,fixtures=fixtures,credit_budget=dict(blocked=False)))
            result=dict(passed=True,videos=videos)
            if change:
                result.update(replacement_job_id='j1',stopped_provider_task='p0',replacement_provider_tasks=['p1'])
            else:
                result.update(jobs=list(audit.returned),provider_tasks=['p0','p1','p2'])
            self.assertTrue(audit.verify(result,rows))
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
