"""Task progress is based on observed calls, bounded and free of task contents."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event,Thread
import types
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'sandbox-runtime'),str(ROOT/'shared'),str(ROOT/'edit-worker')]
spec=importlib.util.spec_from_file_location('task_activity_runner',ROOT/'sandbox-runtime/runner.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
from shared.task_activity import snapshot
import code_tool
import model_transport


class TaskActivity(unittest.TestCase):
    def journal(self,root):return runner.Journal(root/'events.ndjson',0,0)

    def records(self,root):return [json.loads(line) for line in (root/'events.ndjson').read_text().splitlines()]

    def test_observed_model_and_operation_lifecycles_without_fake_totals(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);journal=self.journal(root)
            journal.activity('model-1','model','started')
            journal.activity('operation-1','execute','started')
            journal.activity('operation-1','execute','started')
            current=self.records(root)[-1]['activity'];self.assertEqual(current['operations'],1)
            self.assertEqual(current['current']['kind'],'execute')
            journal.activity('model-1','model','finished')
            self.assertEqual(self.records(root)[-1]['activity']['current']['kind'],'execute')
            journal.activity('operation-1','execute','finished')
            ended=self.records(root)[-1]['activity']
            self.assertEqual(ended['operations'],1);self.assertEqual(ended['responses'],1);self.assertIsNone(ended['current'])
            self.assertNotIn('percent',ended)

    def test_late_activity_cannot_overwrite_delivery_checking(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);journal=self.journal(root)
            journal.activity('model-1','model','started');journal.stage('agent_checking')
            count=len(self.records(root));journal.activity('model-1','model','finished')
            self.assertEqual(len(self.records(root)),count)
            self.assertEqual(self.records(root)[-1]['stage'],'agent_checking')

    def test_public_snapshot_strips_contents_and_rejects_malformed_fields(self):
        raw={'operations':2,'responses':1,'current':{'id':'x','kind':'execute','elapsed_ms':5,'code':'SECRET','path':'/private'},
             'recent':[{'id':'a','kind':'read','duration_ms':1,'text':'SECRET'}],'prompt':'SECRET'}
        cleaned=snapshot(raw);self.assertNotIn('SECRET',json.dumps(cleaned));self.assertNotIn('/private',json.dumps(cleaned))
        for bad in ({'operations':True},{'operations':-1},{'current':{'id':'x','kind':[]}}, {'current':{'id':'/secret','kind':'execute'}}):
            self.assertIsNone(snapshot(bad))

    def test_csv_script_reports_start_finish_but_not_script_or_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/'activity.ndjson';popen=subprocess.Popen
            def local_process(*args,**kwargs):kwargs['cwd']=root;return popen(*args,**kwargs)
            with patch.dict(os.environ,{'XIAOBAI_TASK_ACTIVITY':str(path)}),patch.object(code_tool.subprocess,'Popen',local_process):
                result=code_tool.execute({'language':'python','code':"import csv,io;print(sum(int(r[0]) for r in csv.reader(io.StringIO('1\\n2\\n'))))"})
            self.assertEqual(result['exit_code'],0);self.assertEqual(result['stdout'].strip(),'3')
            records=[json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([r['status'] for r in records],['started','finished'])
            self.assertEqual(records[0]['id'],records[1]['id'])
            self.assertTrue(all(set(r)=={'id','kind','status','observed_ms'} for r in records))

    def test_failed_script_and_broken_observation_still_end_operation(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'events'
            with patch.dict(os.environ,{'XIAOBAI_TASK_ACTIVITY':str(path)}):
                result=code_tool.execute({'language':'python','code':'broken syntax )'})
            self.assertEqual(result['exit_code'],1)
            self.assertEqual([json.loads(line)['status'] for line in path.read_text().splitlines()],['started','finished'])
            with patch.dict(os.environ,{'XIAOBAI_TASK_ACTIVITY':str(Path(folder)/'missing/events')}):
                self.assertEqual(code_tool.execute({'language':'python','code':'bad )'})['exit_code'],1)

    def test_recent_history_and_active_state_are_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);journal=self.journal(root)
            for index in range(20):
                journal.activity('op-'+str(index),'read','started');journal.activity('op-'+str(index),'read','finished')
            self.assertEqual(len(self.records(root)[-1]['activity']['recent']),3)
            for index in range(30):journal.activity('model-'+str(index),'model','started')
            self.assertLessEqual(len(journal.active),16)

    def test_model_progress_arrives_before_response_for_all_harnesses(self):
        from urllib.request import ProxyHandler,Request,build_opener
        client=build_opener(ProxyHandler({}))
        for harness in ('deepseek','claude','codex'):
            with self.subTest(harness=harness):
                started=Event();release=Event();notices=[];results=[]
                def observe(*args):
                    notices.append(args)
                    if args[-1]=='started':started.set()
                class Response:
                    status=200;headers={};sent=False
                    def __enter__(self):return self
                    def __exit__(self,*args):pass
                    def read1(self,size):
                        release.wait(3)
                        if self.sent:return b''
                        self.sent=True;return b'{}'
                opener=types.SimpleNamespace(open=lambda *args,**kwargs:Response())
                bridge=model_transport.server('http://upstream',harness,'private-key',lambda issue:None,activity=observe)
                server=Thread(target=bridge.serve_forever,daemon=True);server.start()
                route='responses' if harness=='codex' else 'messages'
                def request():
                    with client.open(Request(f'http://127.0.0.1:{bridge.server_port}/v1/{route}',data=b'{"prompt":"SECRET"}'),timeout=4) as response:
                        results.append(response.read())
                worker=Thread(target=request)
                try:
                    with patch.object(model_transport,'build_opener',return_value=opener):
                        worker.start();self.assertTrue(started.wait(2));self.assertEqual(len(notices),1)
                        release.set();worker.join(3)
                    self.assertEqual(results,[b'{}']);self.assertEqual([n[-1] for n in notices],['started','finished'])
                    self.assertEqual(notices[0][0],notices[1][0]);self.assertNotIn('SECRET',str(notices))
                    self.assertNotIn('private-key',str(notices))
                finally:
                    release.set();worker.join(3);bridge.shutdown();bridge.server_close();server.join(2)

    def test_native_read_write_and_command_events_do_not_publish_contents(self):
        events={
            'claude':[{'type':'stream_event','event':{'type':'content_block_start','content_block':{'type':'tool_use','id':'read','name':'Read','input':'SECRET'}}},
                {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'read','content':'SECRET'}]}}],
            'codex':[{'type':'item.started','item':{'type':'command_execution','id':'execute','command':'SECRET'}},
                {'type':'item.completed','item':{'type':'command_execution','id':'execute','exit_code':0,'aggregated_output':'SECRET'}}]}
        for harness,stream in events.items():
            with self.subTest(harness=harness),tempfile.TemporaryDirectory() as folder:
                root=Path(folder);control=root/'control';control.mkdir();journal=self.journal(root)
                class Process:
                    def __init__(self,*args,**kwargs):self.stdin=io.StringIO();self.stdout=io.StringIO(''.join(json.dumps(e)+'\n' for e in stream))
                    def __enter__(self):return self
                    def __exit__(self,*args):pass
                    def wait(self):return 0
                with patch.object(runner,'ROOT',root),patch.object(runner,'CONTROL',control),patch.object(runner.subprocess,'Popen',Process):
                    self.assertTrue(runner.native({'harness':harness,'model':'fixture'},'CSV task','http://localhost',journal))
                records=self.records(root);self.assertNotIn('SECRET',json.dumps(records))
                activity=[r['activity'] for r in records if r['kind']=='activity']
                self.assertEqual(len(activity),2);self.assertEqual(activity[0]['operations'],1);self.assertIsNone(activity[-1]['current'])
                self.assertEqual(activity[-1]['recent'][0]['kind'],'read' if harness=='claude' else 'execute')


if __name__=='__main__':unittest.main()
