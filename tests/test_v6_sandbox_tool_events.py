"""Actual local MCP/script execution plus controlled native event streams, no cloud."""
import io
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_task_activity as fixture
from shared.settings import ROOT
runner=fixture.runner


class SandboxToolEvents(unittest.TestCase):
    def test_activity_lock_contention_does_not_block_and_records_gap(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'activity'
            with path.open('a+b') as locked:
                fcntl.flock(locked.fileno(),fcntl.LOCK_EX)
                completed=subprocess.run([sys.executable,'-c',
                    'import activity;activity.begin(operation="execute_python",request_id="original")'],
                    env={**os.environ,'PYTHONPATH':str(ROOT/'sandbox-runtime'),
                         'XIAOBAI_TASK_ACTIVITY':str(path)},capture_output=True,timeout=2)
            self.assertEqual(completed.returncode,0,completed.stderr)
            self.assertEqual(path.stat().st_size,0)
            self.assertTrue(Path(str(path)+'.gap').is_file())

    def test_real_mcp_operations_preserve_original_request_and_exit_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            bootstrap=('import sys,code_tool\noriginal=code_tool.subprocess.Popen\n'
                       'def local(*a,**k):\n k["cwd"]=sys.argv[1]\n return original(*a,**k)\n'
                       'code_tool.subprocess.Popen=local\ncode_tool.main()')
            requests=[{'id':identifier,'method':'tools/call','params':{'name':name,'arguments':{'code':code}}}
                for identifier,name,code in [('first','execute_python','print(2)'),
                    ('second','execute_bash','exit 7'),
                    ('measurement','execute_python','assert False, "width: expected=320 actual=319"'),('third','execute_python','import time;time.sleep(3)')]]
            completed=subprocess.run([sys.executable,'-c',bootstrap,str(root)],
                input=''.join(json.dumps(row)+'\n' for row in requests),text=True,capture_output=True,timeout=10,
                env={**os.environ,'PYTHONPATH':str(ROOT/'sandbox-runtime')+':'+str(ROOT/'shared'),
                     'XIAOBAI_TASK_ACTIVITY':str(root/'activity'),'XIAOBAI_SANDBOX_CODE_TIMEOUT_SECONDS':'1'})
            self.assertEqual(completed.returncode,0,completed.stderr)
            notices=[json.loads(line) for line in (root/'activity').read_text().splitlines()]
            self.assertEqual(len(notices),8)
            self.assertEqual(notices[5]['script_failure'],dict(code='script_python_error',exception_type='AssertionError',
                             line=1,metric='width',expected='320',actual='319'))
            self.assertNotIn('assert False',json.dumps(notices))
            self.assertNotIn('stderr',json.dumps(notices))
            self.assertNotIn('script_failure',notices[1])
            self.assertEqual([row['native_call_id'] for row in notices[::2]],['first','second','measurement','third'])
            self.assertEqual([row['operation'] for row in notices[::2]],['execute_python','execute_bash','execute_python','execute_python'])
            self.assertEqual([row['exit_code'] for row in notices[1::2]],[0,7,1,124])
            self.assertEqual([row['outcome'] for row in notices[1::2]],['completed','failed','failed','failed'])
            for start,end in zip(notices[::2],notices[1::2]):self.assertEqual(start['id'],end['id'])
            self.assertNotIn('time.sleep',json.dumps(notices))

    def test_original_numeric_failure_reaches_private_receipt_and_host_only(self):
        from shared import sandbox_agents, sandbox_issues
        from real_edit_acceptance import script_diagnostics
        stderr = ('Traceback (most recent call last):\n  File "<stdin>", line 8, in <module>\n'
                  '    private_source\nAssertionError: box_bounds_outside_not_white: expected=<60 actual=255\n')
        issue = fixture.code_tool.failure_issue({'exit_code':1,'stderr':stderr,'stdout':'PRIVATE'})
        event = sandbox_issues.retain(None, issue, 41, 0)
        expected = dict(code='script_python_error',exception_type='AssertionError',line=8,
                        metric='box_bounds_outside_not_white',expected='<60',actual='255')
        self.assertEqual(script_diagnostics(event), [dict(expected,sequence=41,revision=0)])
        self.assertNotIn('actual',sandbox_issues.public(issue))
        tool = dict(kind='tool.end', execution_id='owned', call_id='owned:one',
                    operation='execute_python',outcome='failed',exit_code=1,
                    script_failure=dict(expected,reason='PRIVATE',raw='PRIVATE',call_id='owned:two'))
        logged = sandbox_agents._tool_event(tool,'owned')
        self.assertEqual(logged['script_failure'],expected)
        self.assertEqual(logged['call_id'],'owned:one')
        self.assertEqual(logged['error_code'],'sandbox_tool_failed')
        self.assertNotIn('PRIVATE',json.dumps(logged))
        for outcome in ('completed','unknown','cancelled'):
            self.assertNotIn('script_failure',sandbox_agents._tool_event(dict(tool,outcome=outcome),'owned'))
        with self.assertRaises(ValueError):
            sandbox_agents._tool_event(tool,'other')
        for extra in (dict(actual=True), dict(metric='private_source'), dict(metric=[]),
                      dict(actual='3.0 PRIVATE'), dict(expected='0/0'), dict(actual='1'*2000),
                      dict(stderr_tail='AssertionError: fps: expected=24 actual=12\nAssertionError')):
            self.assertNotIn('metric',sandbox_issues.safe_failure(dict(expected,**extra)))

    def test_native_failure_details_are_bound_to_failed_call(self):
        tail = 'Traceback (most recent call last):\n  File "<stdin>", line 22\nAssertionError: fps: expected=24 actual=25'
        for harness,events in [('codex',[
            {'type':'item.started','item':{'type':'command_execution','id':'original'}},
            {'type':'item.completed','item':{'type':'command_execution','id':'original','exit_code':1,
                                             'aggregated_output':tail}}]),
            ('claude',[
            {'type':'assistant','message':{'content':[{'type':'tool_use','id':'original','name':'Bash'}]}},
            {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'original',
                         'is_error':True,'content':[{'type':'text','text':tail}]}]}}])]:
            with self.subTest(harness=harness):
                records=self.native(harness,events)
                start,end=[r for r in records if r['kind'].startswith('tool.')]
                self.assertEqual(start['call_id'],end['call_id'])
                self.assertEqual(end['outcome'],'failed')
                self.assertEqual(end['script_failure'],dict(code='script_python_error',line=22,
                    exception_type='AssertionError',metric='fps',expected='24',actual='25'))
                self.assertNotIn('Traceback',json.dumps(end))

    def native(self,harness,events):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);control=root/'control';control.mkdir()
            journal=runner.Journal(root/'journal',0,0,execution_id='owned-execution')
            class Process:
                def __init__(self,*args,**kwargs):
                    self.stdin=io.StringIO();self.stdout=io.StringIO(''.join(json.dumps(row)+'\n' for row in events))
                def __enter__(self):return self
                def __exit__(self,*args):pass
                def wait(self):return 0
            with patch.object(runner,'ROOT',root),patch.object(runner,'CONTROL',control),patch.object(runner.subprocess,'Popen',Process):
                runner.native({'harness':harness,'model':'fixture'},'fixture task','http://localhost',journal)
            journal.tool_summary()
            return [json.loads(line) for line in (root/'journal').read_text().splitlines()]

    def test_claude_actual_ids_explicit_outcomes_and_missing_success_is_unknown(self):
        records=self.native('claude',[
            {'type':'stream_event','event':{'type':'content_block_start','content_block':{'type':'tool_use','id':'read-1','name':'Read','input':'PRIVATE'}}},
            {'type':'assistant','message':{'content':[{'type':'tool_use','id':'read-1','name':'Read'}]}},
            {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'read-1','is_error':False,'content':'PRIVATE'}]}},
            {'type':'assistant','message':{'content':[{'type':'tool_use','id':'read-2','name':'Read'}]}},
            {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'read-2','content':'PRIVATE'}]}},
            {'type':'assistant','message':{'content':[{'type':'tool_use','id':'read-3','name':'Read'}]}}])
        calls=[row for row in records if row['kind'].startswith('tool.')]
        self.assertEqual([row['call_id'] for row in calls],['owned-execution:claude:1:read-1','owned-execution:claude:1:read-1','owned-execution:claude:1:read-2','owned-execution:claude:1:read-2','owned-execution:claude:1:read-3'])
        self.assertEqual([row['outcome'] for row in calls],['started','completed','started','completed','started'])
        self.assertEqual(records[-1]['outcome'],'unknown')
        self.assertEqual(records[-1]['used'],0)
        self.assertEqual(records[-1]['total'],1)
        self.assertNotIn('PRIVATE',json.dumps(records))

    def test_claude_empty_success_failed_and_malformed_flags(self):
        cases=[({},'completed'),({'is_error':False},'completed'),({'is_error':True},'failed'),
               ({'is_error':None},'unknown'),({'is_error':0},'unknown'),({'is_error':1},'unknown'),
               ({'is_error':'false'},'unknown'),({'status':[]},'unknown'),({'status':'invalid'},'unknown'),
               ({'status':'completed','is_error':False},'unknown'),({'status':'failed'},'failed')]
        for fields,expected in cases:
            with self.subTest(fields=fields):
                records=self.native('claude',[
                    {'type':'assistant','message':{'content':[{'type':'tool_use','id':'write-1','name':'Write'}]}},
                    {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'write-1',**fields}]}}])
                calls=[row for row in records if row['kind'].startswith('tool.')]
                self.assertEqual([row['outcome'] for row in calls],['started',expected])
                self.assertEqual(calls[-1]['operation'],'Write')
                self.assertEqual(sum(row['kind']=='issue' for row in records),int(expected=='failed'))

    def test_claude_running_result_keeps_original_call_until_terminal(self):
        started={'type':'assistant','message':{'content':[{'type':'tool_use','id':'write-1','name':'Write'}]}}
        running={'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'write-1','status':'running'}]}}
        records=self.native('claude',[started,running])
        self.assertEqual(records[-1]['total'],1)
        self.assertEqual(records[-1]['outcome'],'unknown')
        for terminal in ('completed','failed'):
            with self.subTest(terminal=terminal):
                done={'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'write-1','status':terminal}]}}
                records=self.native('claude',[started,running,done])
                calls=[row for row in records if row['kind'].startswith('tool.')]
                self.assertEqual([row['outcome'] for row in calls],['started',terminal])
                self.assertEqual(calls[-1]['operation'],'Write')
                self.assertEqual(records[-1]['total'],0)

    def test_native_restarted_item_ids_have_distinct_call_namespaces(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal=runner.Journal(Path(temporary)/'journal',0,0,execution_id='execution')
            first=journal.tool_namespace('codex')
            second=journal.tool_namespace('codex')
            self.assertNotEqual(first,second)
            for prefix in (first,second):
                journal.tool(prefix+'item_0','command_execution','started',native_call_id='item_0')
                journal.tool(prefix+'item_0','command_execution','completed',exit_code=0,native_call_id='item_0')
            journal.tool_summary()
            self.assertEqual(journal.tool_counts['started'],2)
            self.assertEqual(journal.tool_counts['completed'],2)

    def test_codex_completed_item_without_result_never_claims_success(self):
        records=self.native('codex',[
            {'type':'item.started','item':{'id':'command-1','type':'command_execution','command':'PRIVATE'}},
            {'type':'item.completed','item':{'id':'command-1','type':'command_execution','exit_code':0}},
            {'type':'item.started','item':{'id':'files-2','type':'file_change'}},
            {'type':'item.completed','item':{'id':'files-2','type':'file_change'}},
            {'type':'item.started','item':{'id':'open-3','type':'mcp_tool_call'}}])
        self.assertEqual(records[-1]['submit_count'],3)
        self.assertEqual(records[-1]['result_count'],1)
        self.assertEqual(records[-1]['used'],1)
        self.assertEqual(records[-1]['total'],1)
        self.assertEqual(records[-1]['outcome'],'unknown')
        self.assertNotIn('PRIVATE',json.dumps(records))

    def test_journal_retains_all_tool_events_and_late_end_after_checking(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'journal';journal=runner.Journal(path,2,7,execution_id='execution')
            for index in range(8):
                journal.tool(str(index),'Read','started')
                if index==7:journal.stage('agent_checking')
                journal.tool(str(index),'Read','completed')
            journal.tool_summary();journal.tool_summary()
            records=[json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len([row for row in records if row['kind'].startswith('tool.')]),16)
            self.assertEqual(records[-1]['result_count'],8)
            self.assertEqual(records[-1]['outcome'],'completed')
            self.assertEqual([row['sequence'] for row in records],list(range(8,8+len(records))))

    def test_journal_budget_marks_missing_without_new_operation_or_unbounded_log(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'journal';journal=runner.Journal(path,0,0,byte_limit=12288,execution_id='execution')
            for index in range(100):
                journal.tool(str(index),'Read','started');journal.tool(str(index),'Read','completed')
            journal.tool_summary()
            summary=json.loads(path.read_text().splitlines()[-1])
            self.assertLess(path.stat().st_size,12288)
            self.assertGreater(summary['requested'],0)
            self.assertEqual(summary['outcome'],'unknown')


    def test_malformed_activity_cannot_certify_complete_execution(self):
        for raw, reason in [(b'PRIVATE\n','invalid'), (b'[]\n','invalid'), (b'{','truncated'),
                            (b'X'*4096+b'{}\n','oversized'), (b'{"audit_gap":true}\n','writer_gap')]:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/'activity'
                path.write_bytes(raw)
                journal=runner.Journal(Path(tmp)/'journal',0,0,execution_id='execution')
                runner.read_events(journal,'activity',path,0,True)
                journal.tool_summary()
                self.assertEqual(journal.event_gaps,{'activity':reason})
                self.assertEqual(json.loads(journal.path.read_text())['outcome'],'unknown')
                self.assertNotIn('PRIVATE',journal.path.read_text())

    def test_incomplete_line_waits_for_writer_and_does_not_hide_next_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'report'
            journal=runner.Journal(Path(tmp)/'journal',0,0,execution_id='execution')
            path.write_bytes(b'{"text":')
            self.assertEqual(runner.read_events(journal,'report',path,0,False),0)
            self.assertFalse(journal.event_gaps)
            path.write_bytes(b'{"text":"hello"}\n')
            self.assertEqual(runner.read_events(journal,'report',path,0,True),path.stat().st_size)
            self.assertFalse(journal.event_gaps)


if __name__=='__main__':unittest.main(verbosity=2)
