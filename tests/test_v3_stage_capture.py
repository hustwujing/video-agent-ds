"""One capture for ten selectors, with an independent outer collector."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.real_machine_acceptance import FileLogCapture,ProcessCollector,evaluate_collected,evidence_record
from v3_stage_capture import StageCapture, LOCAL, JOBS, SELECTORS, reported
from v3_stage_journal import StageJournal


class StageProof(unittest.TestCase):
    def test_creation_fields_match_current_video_analysis_contract(self):
        from run_real_v3_stage_matrix import analysis_request
        asset_id='a'*32
        self.assertEqual(analysis_request(asset_id),dict(asset_id=asset_id,user_confirmed=True,
                                                        creative_goal='拆解手势舞镜头',max_shots=4))

    def test_measured_delivery_cannot_be_inferred_from_execution_presence(self):
        size = dict(width=480,height=854,bytes=143219)
        for message,expected in [('480x854, 143219字节',True),('480 × 854，143219 字节。',True),
                                 ('854x480, 143219字节',False),('480x854, 1432190字节',False),
                                 ('480x854, 143219',False),('unverified',False)]:
            task = dict(status='completed',summary=message)
            self.assertEqual(reported(dict(task_result=task),size),expected)
            task['status']='failed'
            self.assertFalse(reported(dict(task_result=task),size))
        self.assertFalse(reported(dict(execution=True),size))

    def test_stage_claims_bind_actual_ids_and_only_after_cleanup(self):
        root = Path(__file__).resolve().parents[1]
        cases = [c for c in json.loads((root/'tests/real_machine_cases.json').read_text())['cases']
                 if c['selector'] in SELECTORS]
        self.assertEqual(len(cases),10)
        from itertools import product
        for wrong, short in product(('', 'job', 'cleanup'), (False, True)):
            with self.subTest(wrong=wrong, short=short),tempfile.TemporaryDirectory() as d, \
                    patch('v3_stage_capture.MediaPoolProof') as pool,patch('v3_stage_journal.DATA',Path(d)):
                folder=Path(d)
                (folder/'logs').mkdir()
                logs = [folder/'logs'/name for name in ('media-worker.log','model-gateway.log')]
                for log in logs:
                    log.touch()
                pool.return_value.data=folder
                pool.return_value.log=logs[0]
                pool.return_value.before={}
                pool.return_value.finish.return_value=dict(complete=True)
                outer=ProcessCollector()
                outer.add_source('process_output')
                capture=FileLogCapture(logs,outer)
                original=dict(uid='1'*32,cid='2'*32,tid='3'*32,lease='4'*32,username='real-material-'+'1'*12)
                journal=StageJournal(folder/'receipt.json',original,{},without_public_discovery=short)
                audit=journal.audit=StageCapture(logs,journal.output,without_public_discovery=short)
                out=io.StringIO()
                with redirect_stdout(out):
                    jobs=[]
                    self.assertEqual(len(journal.selectors), 9 if short else 10)
                    self.assertEqual(journal.selectors, audit.selectors)
                    self.assertEqual(audit.jobs, ('video_read','reference_analyze','agent_edit') if short else JOBS)
                    for i,selector in enumerate(journal.selectors):
                        journal.start(selector)
                        if i<len(LOCAL):
                            for cmd in LOCAL[i]:
                                journal.observed(cmd,lambda:{'ok':True})
                            journal.record(selector,checked=True)
                            continue
                        kind=audit.jobs[i-len(LOCAL)]
                        tid,jid=str(i)*32,str(i+1).rjust(32,'0')
                        jobs.append(dict(id=jid,turn_id=tid,conversation_id=original['cid'],kind=kind,status='completed'))
                        journal.invoke('media_submit',dict(tid=tid,kind=kind),lambda:dict(job_id=jid),lambda r:r)
                        journal.report['operations'][-1]['terminal']=dict(job_id=jid,status='completed')
                        with logs[0].open('a') as log:
                            for event,status in [('job.start','running'),('job.end','completed')]:
                                log.write(json.dumps(dict(event=event,status=status,conversation_id=original['cid'],
                                    turn_id=tid,job_id=jid if wrong!='job' else 'other'))+'\n')
                        journal.record(selector,job_id=jid)
                    audit.snapshot=dict(jobs=jobs,conversation_id=original['cid'],providers=[])
                    self.assertNotIn('"acceptance"',out.getvalue())
                    with patch('v3_stage_capture.verified_tools',return_value=[]):
                        if wrong:
                            with self.assertRaises((ValueError,RuntimeError)):
                                journal.finalize(original,lambda c:wrong!='cleanup')
                        else:
                            journal.finalize(original,lambda c:True)
                outer.feed('process_output',out.getvalue().encode())
                outer.finish_source('process_output')
                capture.finish()
                if wrong:
                    self.assertNotIn('"acceptance"',out.getvalue())
                    continue
                for case in cases:
                    if short and case['selector']=='adapter_reference_discover_real':
                        self.assertNotIn(case['selector'],out.getvalue())
                        continue
                    claim=evidence_record(case['selector'],out.getvalue())
                    gate=evaluate_collected(case,claim,outer.report())
                    self.assertEqual(gate['status'],'passed',(case['id'],gate))
