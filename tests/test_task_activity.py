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
import edit_kit


class TaskActivity(unittest.TestCase):
    def journal(self,root):return runner.Journal(root/'events.ndjson',0,0)

    def records(self,root):return [json.loads(line) for line in (root/'events.ndjson').read_text().splitlines()]

    def test_explicit_reports_are_bounded_deduplicated_and_do_not_set_task_status(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);journal=self.journal(root)
            from activity_case_capture import exercise

            def run():
                with patch.object(runner.time,'monotonic',return_value=100):
                    journal.report('正在核对素材尺寸。');journal.report('重复频率过高的通报')
                with patch.object(runner.time,'monotonic',return_value=105):
                    journal.report('正在核对素材尺寸。');journal.report('尺寸已核对，开始调整排版。')
                self.assertEqual(len(self.records(root)),2)
                value=snapshot(self.records(root)[-1]['activity'])
                self.assertEqual(value['reports'][0]['elapsed_ms'],5000)
                self.assertEqual(value['reports'][-1]['text'],'尺寸已核对，开始调整排版。')
                self.assertEqual(value['operations'],0);self.assertNotIn('status',value)
                for index in range(60):
                    with patch.object(runner.time,'monotonic',return_value=110+5*index):journal.report(f'正在核对第 {index} 批内容。')
                self.assertEqual(len(journal.reported),48);self.assertEqual(len(journal.reports),3)
                journal.stage('agent_checking');before=len(self.records(root));journal.report('迟到通报')
                self.assertEqual(len(self.records(root)),before)
                return (sum(r['kind'] == 'activity' for r in self.records(root)), sum(row['id'] == n for n, row in enumerate(journal.reports, 46)))

            exercise(self, run,
                     expected={'Journal.report': (runner.Journal.report, 65)}, expected_records=48, expected_messages=3)

    def test_report_snapshot_rejects_private_raw_or_malformed_content(self):
        values=['authorization: private','/workspace/edit/private','https://example.test/private','x'*161,
                'asset_id=private','bad\x00text',{'reasoning':'private'}]
        from activity_case_capture import exercise

        def run():
            for text in values:
                with self.subTest(text=text):
                    value=snapshot({'reports':[{'id':1,'text':text,'elapsed_ms':0}]})
                    self.assertEqual(value['reports'],[])
            value=snapshot({'reports':[{'id':1,'text':'正在检查输出文件。','elapsed_ms':0,'reasoning':'PRIVATE','status':'completed'}]})
            self.assertNotIn('PRIVATE',json.dumps(value));self.assertNotIn('completed',json.dumps(value))
            for identity in (True,0,49):
                self.assertEqual(snapshot({'reports':[{'id':identity,'text':'正在检查。','elapsed_ms':0}]})['reports'],[])
            return (len(value['reports']), int(value['reports'][0]['text'] == '正在检查输出文件。'))

        exercise(self, run,
                 expected={'task_activity.snapshot': (snapshot, 11)}, expected_records=1, expected_messages=1)

    def test_real_code_process_can_report_without_exposing_its_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/'reports.ndjson';popen=subprocess.Popen
            def local_process(*args,**kwargs):kwargs['cwd']=root;return popen(*args,**kwargs)
            environment={'XIAOBAI_TASK_REPORT':str(path),'PYTHONPATH':os.pathsep.join(map(str,(ROOT/'edit-worker',ROOT/'shared')))}
            from activity_case_capture import exercise

            def run():
                with patch.dict(os.environ,environment),patch.object(code_tool.subprocess,'Popen',local_process):
                    result=code_tool.execute('python',{'code':"import edit_kit\nassert edit_kit.report_progress('正在检查输入格式。')\nprint('PRIVATE TOOL OUTPUT')"})
                self.assertEqual(result['exit_code'],0,result)
                self.assertEqual(json.loads(path.read_text()),{'text':'正在检查输入格式。'})
                self.assertNotIn('PRIVATE',path.read_text())
                return (len(path.read_bytes().splitlines()), int(json.loads(path.read_text())['text'] == '正在检查输入格式。'))

            exercise(self, run,
                     expected={'code_tool.execute': (code_tool.execute, 1)}, expected_records=1, expected_messages=1)

    def test_report_sink_is_bounded_and_failure_does_not_block_work(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/'reports.ndjson'
            from activity_case_capture import exercise

            def run():
                with patch.dict(os.environ,{'XIAOBAI_TASK_REPORT':str(path)}):
                    accepted = sum(edit_kit.report_progress('正在检查文件。'*10) for _ in range(900))
                    rows = path.read_bytes().splitlines()
                    self.assertTrue(all(json.loads(row) == {'text': '正在检查文件。'*10} for row in rows))
                    self.assertEqual(len(rows), accepted)
                    self.assertLessEqual(path.stat().st_size,65536)
                    self.assertFalse(edit_kit.report_progress('x'*161))
                    path.unlink();os.mkfifo(path)
                    self.assertFalse(edit_kit.report_progress('正常处理继续。'))
                    path.unlink();path.symlink_to(root/'other')
                    self.assertFalse(edit_kit.report_progress('正常处理继续。'))
                    self.assertFalse((root/'other').exists())
                return (accepted, len(rows))

            limit = 65536 // len((json.dumps({'text': '正在检查文件。'*10}, ensure_ascii=False) + '\n').encode())
            exercise(self, run,
                     expected={'edit_kit.report_progress': (edit_kit.report_progress, 903)},
                     expected_records=limit, expected_messages=limit)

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
                result=code_tool.execute('python',{'code':"import csv,io;print(sum(int(r[0]) for r in csv.reader(io.StringIO('1\\n2\\n'))))"})
            self.assertEqual(result['exit_code'],0);self.assertEqual(result['stdout'].strip(),'3')
            records=[json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([r['status'] for r in records],['started','finished'])
            self.assertEqual(records[0]['id'],records[1]['id'])
            self.assertEqual(set(records[0]),{'id','kind','status','observed_ms','operation','native_call_id','outcome'})
            self.assertEqual(set(records[1]),{'id','kind','status','observed_ms','operation','outcome','exit_code'})
            self.assertEqual(records[0]['operation'],'execute_python')
            self.assertEqual(records[1]['outcome'],'completed')
            self.assertEqual(records[1]['exit_code'],0)

    def test_failed_script_and_broken_observation_still_end_operation(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'events'
            with patch.dict(os.environ,{'XIAOBAI_TASK_ACTIVITY':str(path)}):
                result=code_tool.execute('python',{'code':'broken syntax )'})
            self.assertEqual(result['exit_code'],1)
            self.assertEqual([json.loads(line)['status'] for line in path.read_text().splitlines()],['started','finished'])
            with patch.dict(os.environ,{'XIAOBAI_TASK_ACTIVITY':str(Path(folder)/'missing/events')}):
                self.assertEqual(code_tool.execute('python',{'code':'bad )'})['exit_code'],1)

    def test_failed_script_keeps_only_bounded_internal_diagnostic(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);activity=root/'activity.ndjson';popen=subprocess.Popen
            def local_process(*args,**kwargs):kwargs['cwd']=root;return popen(*args,**kwargs)
            code="import sys;sys.stderr.write('x'*3000+'ffmpeg bad option');raise SystemExit(1)"
            with patch.dict(os.environ,{'XIAOBAI_TASK_ACTIVITY':str(activity)}),patch.object(code_tool.subprocess,'Popen',local_process):
                result=code_tool.execute('python',{'code':code})
            self.assertEqual(result['exit_code'],1)
            saved=code_tool.failure_issue(result)
            self.assertEqual(saved['code'],'script_command_failed');self.assertEqual(saved['exit_code'],1)
            self.assertLessEqual(len(saved['stderr_tail'].encode()),2048)
            self.assertTrue(saved['stderr_tail'].endswith('ffmpeg bad option'))
            self.assertRegex(saved['stderr_tail_sha256'],r'^[0-9a-f]{64}$')

    def test_side_effect_free_agent_failure_retries_in_same_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);delivery=root/'deliverables';delivery.mkdir();status=root/'result.json';journal=self.journal(root)
            journal.last_issue={'code':'script_command_failed','exit_code':1,'stderr_tail':'ffmpeg bad option'}
            spec={'harness':'deepseek','runtime_options':{'agent_retries':5,'task_seconds':60,'dsh_timeout':30}}
            def failure(*args):
                journal.last_issue={'code':'script_command_failed','exit_code':1,'stderr_tail':'ffmpeg bad option'}
                return args[-1]==2
            with patch.object(runner,'run_harness',side_effect=failure) as run:
                ok,retries=runner.run_with_retries(spec,'extract frames','http://gateway',journal,delivery,status)
            self.assertTrue(ok);self.assertEqual(retries,2);self.assertEqual(run.call_count,3)
            self.assertEqual([call.args[-1] for call in run.call_args_list],[0,1,2])
            retry=[row for row in self.records(root) if row['kind']=='retry']
            self.assertEqual([(row['attempt'],row['max_attempts']) for row in retry],[(1,5),(2,5)])
            self.assertIn('ffmpeg bad option',run.call_args_list[1].args[1])

    def test_agent_failure_with_delivery_or_result_is_never_replayed(self):
        for terminal in ('delivery','result'):
            with self.subTest(terminal=terminal),tempfile.TemporaryDirectory() as folder:
                root=Path(folder);delivery=root/'deliverables';delivery.mkdir();status=root/'result.json';journal=self.journal(root)
                journal.last_issue={'code':'script_command_failed','exit_code':1}
                if terminal=='delivery':(delivery/'partial.png').write_bytes(b'partial')
                else:status.write_text('{}')
                spec={'harness':'deepseek','runtime_options':{'agent_retries':5,'task_seconds':60,'dsh_timeout':30}}
                with patch.object(runner,'run_harness',return_value=False) as run:
                    ok,retries=runner.run_with_retries(spec,'task','http://gateway',journal,delivery,status)
                self.assertFalse(ok);self.assertEqual(retries,0);run.assert_called_once()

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
                    def close(self):pass
                    def read1(self,size):
                        release.wait(3)
                        if self.sent:return b''
                        self.sent=True;return b'{}'
                opener=types.SimpleNamespace(connect=lambda:None,request=lambda *args,**kwargs:None,
                    getresponse=lambda:Response(),close=lambda:None,sock=None)
                bridge=model_transport.server('http://upstream',harness,'private-key',lambda issue:None,activity=observe)
                server=Thread(target=bridge.serve_forever,daemon=True);server.start()
                route='responses' if harness=='codex' else 'messages'
                def request():
                    with client.open(Request(f'http://127.0.0.1:{bridge.server_port}/v1/{route}',data=b'{"prompt":"SECRET"}'),timeout=4) as response:
                        results.append(response.read())
                worker=Thread(target=request)
                try:
                    with patch.object(model_transport,'HTTPConnection',return_value=opener):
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
