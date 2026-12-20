"""Offline negative controls for the live API workflow. No external submission or restart."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import live_generation_workflow as live
import run_real_v6_workflows as runner
from v6_workflow_acceptance import inspect_receipts, WorkflowCapture


CID = 'f'*32
RID = 'test_plan'


def fixture(kind):
    gates = [{'id':str(index)*32, 'kind':name, 'revision':1} for index, name in
             enumerate(('clarify_choice','script_confirm','design_review'),1)]
    turns = [{'id':f'{i:032x}', 'status':'completed', 'conversation_id':CID} for i in range(10)]
    requests = [{'turn_id':t['id'], 'request_id':str(i)*32} for i,t in enumerate(turns[:4])]
    business = dict(case='live_v6_'+kind, business_passed=True, conversation_id=CID, gates=gates,
                    run_id=RID, requests=requests, attempts=[], max_credits=12, reserved_credits=0)
    data = dict(kind=kind, conversation_id=CID, turns=turns, jobs=[], links=[], providers=[], approvals=[], quotes=[],
                decisions=[dict(gate_id=g['id'], request_id=r['request_id']) for g,r in zip(gates,requests[1:])],
                creative=[dict(run_id=RID, confirmed_hash='abc', content_hash='abc', confirmation_gate_id=gates[1]['id'])])
    events = dict(api=[], dsh=[], media=[], gateway=[])
    def emit(role, event, tid, **kw):
        events[role].append(dict(event=event, conversation_id=CID, turn_id=tid, **kw))
    def tool(tid, name, jid=None):
        identity = dict(operation=name, call_id=name+tid)
        emit('dsh','mcp.start',tid, **identity)
        if jid:
            emit('dsh','job.enqueued',tid, job_id=jid, call_id=identity['call_id'])
        emit('dsh','mcp.end',tid, outcome='completed', **identity)
    for turn in turns:
        emit('dsh','turn.start',turn['id'])
    tool(turns[0]['id'],'ask_user')
    tool(turns[1]['id'],'plan_init')
    for i, domain in enumerate(live.STAGES[kind]):
        target, model, phase, cost = [('robot','image_model','design',2), ('wave','paiwo-v7','smoke',10),
                                      ('post',None,'post',0)][i]
        tid, owner = [turns[4+i*2+k]['id'] for k in (0,1)]
        aid, jid = str(i+4)*32, str(i+7)*32
        scope = dict(run_id=RID, domain=domain, phase=phase, shot_ids=[target], generation_settings={'model':model})
        quote = dict(domain=domain, phase=phase, model=model, estimated_credits=cost,
                     items=[dict(id=target, seconds=5, credits=cost)])
        approval = dict(id=aid, conversation_id=CID, run_id=RID, phase=phase, scope=scope,
                        status='pending', consumed_job_id=None)
        data['approvals'].append(approval)
        data['quotes'].append(dict(turn_id=tid, ref_id=aid, quote=quote))
        stage = live.quote_for(data,RID,domain,target)
        business['attempts'].append(stage)
        business['reserved_credits'] += cost
        approval.update(status='consumed', consumed_job_id=jid)
        stage.update(verified=True, job_id=jid, artifact=dict(sha256=jid*2,full_decode=True))
        data['links'].append(dict(id=jid, run_id=RID, approval_id=aid, generation_domain=domain))
        op = 'post_assemble' if domain == 'post' else 'run_generation'
        data['jobs'].append(dict(id=jid, turn_id=owner, kind=op, conversation_id=CID,status='completed',phase='done'))
        tool(tid,'request_approval')
        emit('api','approval.decided',tid, approval_id=aid, status='approved',origin_turn_id=tid)
        tool(owner,op,jid)
        def media(name, **kw):
            emit('media',name,owner,job_id=jid,**kw)
        def command():
            media('job.start')
            media('cli.start',operation=op.replace('_','-'))
        def finish():
            media('cli.end',operation=op.replace('_','-'),exit_code=0)
        command()
        if domain == 'post':
            stage['source_job_id'] = business['attempts'][1]['job_id']
        else:
            task = 'task-' + domain
            key = aid*2
            stage.update(request_key=key, task_id=task, input_sha256=key)
            data['providers'].append(dict(job_id=jid, conversation_id=CID, media_kind=domain, item_id=target,
                request_key=key, task_id=task, input_ref={'sha256':key}, state='completed'))
            media('provider.submit.start',request_key=key)
            if domain == 'video':
                stage.update(params_sha256='b'*64, reference_sha256='7'*64)
                media('updream.generate.invoked', params_sha256='b'*64, invocation_state='returned',request_key=key)
            identity = dict(request_key=key,provider_job_id=task)
            media('provider.submit.end',status='accepted',**identity)
            if domain == 'video' and kind == 'recovery':
                stage['restart_intent'] = dict(pending_after_restart=True, job_id=jid,
                                               original=dict(request_key=key,task_id=task))
                media('provider.wait.start',**identity)
                media('provider.wait.end',status='accepted',**identity)
                finish()
                media('job.deferred',phase='await_provider')
                command()
            media('provider.wait.start',**identity)
            media('provider.wait.end',status='completed',**identity)
        finish()
        media('job.end',status='completed')
    qc, owner = 'a'*32, turns[3]['id']
    data['jobs'].append(dict(id=qc, turn_id=owner, kind='extract_qc', conversation_id=CID,
                             status='completed', phase='done'))
    data['links'].append(dict(id=qc, run_id=RID, approval_id=None, targets=['robot']))
    tool(owner, 'extract_qc', qc)
    for event, fields in [('job.start', {}), ('cli.start', {'operation':'extract-qc'}),
                          ('cli.end', {'operation':'extract-qc','exit_code':0}), ('job.end', {'status':'completed'})]:
        emit('media', event, owner, job_id=qc, **fields)
    data['reviews'] = [dict(target_id='robot',run_id=RID,source_job_id='7'*32,state='confirmed',
                            confirmation_gate_id=gates[-1]['id'],confirmation_revision=1,sha256='7'*64)]
    for turn in turns:
        emit('dsh','turn.end',turn['id'])
    return data, business, events


class GenerationWorkflow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def process(self, kind, alter=None):
        data, report, events = fixture(kind)
        if alter:
            alter(events)
        path = self.root / str(len(list(self.root.iterdir())))
        path.mkdir()
        paths = [(role,path / (role+'.log')) for role in events]
        for role, log in paths:
            log.touch()
        capture = WorkflowCapture(paths,path/'evidence', report['case'],emit_stdout=False)
        capture.preflight()
        for role, log in paths:
            with log.open('a') as stream:
                for event in events[role]:
                    stream.write(json.dumps(event)+'\n')
        return capture.finish(data,report)[0]

    def test_all_original_paths(self):
        for kind in live.STAGES:
            with self.subTest(kind=kind):
                audit = self.process(kind)
                self.assertEqual(audit['status'],'passed',audit['reasons'])
                self.assertEqual(len(audit['task_call_bindings']),len(live.STAGES[kind])+1)

    def test_design_inspection_requires_exact_non_generation_job(self):
        data, business, _ = fixture('design')
        for changes in ({'targets': ['other']}, {'run_id':'other'}, {'approval_id':'unexpected'}):
            wrong = deepcopy(data)
            wrong['links'][-1].update(changes)
            self.assertIn('paid_receipt_or_identity_mismatch', inspect_receipts(wrong,business)[0])
        data['links'].pop()
        data['jobs'].pop()
        self.assertIn('paid_receipt_or_identity_mismatch', inspect_receipts(data,business)[0])
        def extra_submission(events):
            events['media'].append(dict(events['media'][-1], event='provider.submit.start'))
        self.assertIn('incomplete_original_generation_path', self.process('design',extra_submission)['reasons'])

    def test_original_worker_receipt_is_required(self):
        for name, field, wrong in [('approval.decided','approval_id','foreign'),('cli.end','operation','query'),
                ('provider.wait.end','provider_job_id','changed'), ('provider.submit.end','request_key','wrong'),
                ('updream.generate.invoked','params_sha256','a'*64),('job.deferred','phase','other')]:
            with self.subTest(event=name):
                def alter(events):
                    next(r for r in events['api']+events['media'] if r['event']==name)[field] = wrong
                result = self.process('recovery',alter)
                self.assertIn('incomplete_original_generation_path',result['reasons'])

    def test_duplicate_submit_cannot_pass_even_if_same_task(self):
        def duplicate(events):
            events['media'].append(next(r for r in events['media'] if r['event']=='provider.submit.start'))
        self.assertNotEqual(self.process('delivery',duplicate)['status'],'passed')

    def test_assembly_uses_committed_video_and_exact_filename(self):
        data, business, _ = fixture('delivery')
        flow = SimpleNamespace(report=business)
        shot = dict(shot_id='wave',generated_local_path='clip.mp4',
                    takes=[dict(media_job_id='8'*32,task_id='task-video',local_path='clip.mp4')])
        state = dict(phase='POST',video_shots=[shot],post_outputs=[dict(output_video='post/final.mp4',width=90,height=160)])
        stage = business['attempts'][-1]
        with patch.object(live,'compiled_state',return_value=(state,'c'*64)), \
                patch.object(live,'artifact',return_value=dict(width=90,height=160,full_decode=True)) as artifact:
            live.verify_stage(flow,data,stage)
            artifact.assert_called_once_with(flow,stage,'final.mp4')
            shot['takes'][0]['media_job_id'] = 'foreign'
            with self.assertRaisesRegex(ValueError,'original shot'):
                live.verify_stage(flow,data,stage)
            self.assertEqual(artifact.call_count,1)

    def test_changed_original_receipts(self):
        data, business, _ = fixture('recovery')
        for key,field,bad in [('approvals','id','foreign'),('approvals','conversation_id','foreign'),
                  ('reviews','confirmation_revision',2),('reviews','sha256','different'),
                  ('providers','task_id','replaced'),('creative','confirmed_hash',None),('links','run_id','wrong'),
                  ('quotes','turn_id','wrong'),('decisions','request_id','unbound')]:
            with self.subTest(key=key,field=field):
                broken = deepcopy(data)
                broken[key][0][field] = bad
                self.assertIn('paid_receipt_or_identity_mismatch',inspect_receipts(broken,business)[0])
        business['attempts'][1]['restart_intent']['original']['task_id'] = 'wrong'
        self.assertIn('paid_receipt_or_identity_mismatch',inspect_receipts(data,business)[0])

    def test_wrong_model_duration_stale_and_bad_totals_block_before_approval(self):
        data, _, _ = fixture('design_video')
        data['approvals'][-1].update(status='pending',consumed_job_id=None)
        for field,value in [('model','other'),('estimated_credits',True),('items',[dict(id='wave',credits=10,seconds=6)]),
                            ('items',[]), ('items',[dict(id='foreign',credits=10,seconds=5)])]:
            broken = deepcopy(data)
            broken['quotes'][-1]['quote'][field] = value
            with self.assertRaises(ValueError):
                live.quote_for(broken,RID,'video','wave')
        data['approvals'][-1]['consumed_job_id']='old'
        with self.assertRaises(ValueError):
            live.quote_for(data,RID,'video','wave')

    def test_cumulative_budget_blocks_second_stage(self):
        _, b, _ = fixture('design_video')
        stage = b['attempts'].pop()
        b['max_credits'] = 11
        flow = SimpleNamespace(report=b, kind='design_video', request=Mock(),save=Mock())
        with self.assertRaisesRegex(ValueError,'budget'):
            live.approve(flow,stage)
        flow.request.assert_not_called()

    def test_unknown_or_journal_failure_never_replayed(self):
        for failed_save in (True,False):
            stage = dict(domain='image',credits=2,approval_id='1'*32)
            flow = SimpleNamespace(report=dict(attempts=[],max_credits=3),kind='design', path='/api/conversations/'+CID,
                request=Mock(side_effect=TimeoutError()),save=Mock(side_effect=OSError() if failed_save else None))
            with self.assertRaises(OSError):
                live.approve(flow,stage)
            with self.assertRaises(ValueError):
                live.approve(flow,stage)
            self.assertEqual(flow.request.call_count,int(not failed_save))
            self.assertEqual(flow.report['attempts'][0]['status'],'approval_intent')

    def test_offline_and_explicit_launch_gates(self):
        for kind in live.STAGES:
            output = self.root / kind
            args = ['runner','--case',kind,'--output',str(output)]
            with patch.object(sys,'argv',args), redirect_stdout(StringIO()) as text:
                runner.main()
                self.assertEqual(json.loads(text.getvalue())['network_calls'],0)
            for flags in ([], ['--max-credits','0'], ['--max-credits','100001'], ['--max-credits','1']):
                env = dict(XIAOBAI_RUN_REAL_V6_WORKFLOWS='1',
                           XIAOBAI_RUN_PAID_MATERIAL_SHOOT='1' if kind=='recovery' or len(flags)!=2 or flags[1]!='1' else '0')
                with patch.dict(os.environ,env), patch.object(sys,'argv',args+['--execute']+flags), \
                        redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    runner.main()
            self.assertFalse(output.exists())
