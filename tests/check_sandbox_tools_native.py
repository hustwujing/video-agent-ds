"""Installed native Harness, real MCP/scripts, local model fault injection."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import uuid

from scripts.real_machine_hooks import DirectToolEvidence

from deepseek_harness import DeepSeekHarness
from deepseek_harness_runtime import resolve_bundled_launch_args
from shared.settings import DATA, ROOT


class SandboxToolsNative(unittest.TestCase):
    def test_native_tools_recover_invalid_input_and_execute_each_interpreter_once(self):
        requests = []
        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                size = int(self.headers.get('Content-Length', '0'))
                if size > 1024**2 or len(requests) >= 4:
                    self.send_error(413); return
                body = json.loads(self.rfile.read(size)); requests.append(body)
                step = len(requests)
                self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
                def event(kind, **fields):
                    self.wfile.write(('event: '+kind+'\ndata: '+json.dumps({'type':kind, **fields})+'\n\n').encode())
                    self.wfile.flush()
                event('message_start', message={'id':'fixture-'+str(step), 'type':'message', 'role':'assistant',
                    'model':body['model'], 'content':[], 'stop_reason':None, 'usage':{'input_tokens':10,'output_tokens':0}})
                calls = [ ('execute_python', {'code':None}),
                    ('execute_python', {'code':"from pathlib import Path;Path('executions').write_text('P')"}),
                    ('execute_bash', {'code':"printf B >> executions"}) ]
                if step <= len(calls):
                    tool, args = calls[step-1]
                    event('content_block_start', index=0, content_block={'type':'tool_use','id':'call-'+str(step),
                        'name':'mcp__xiaobai_code__'+tool,'input':{}})
                    event('content_block_delta', index=0, delta={'type':'input_json_delta','partial_json':json.dumps(args)})
                else:
                    event('content_block_start', index=0, content_block={'type':'text','text':''})
                    event('content_block_delta', index=0, delta={'type':'text_delta','text':'tools-complete'})
                event('content_block_stop', index=0)
                event('message_delta', delta={'stop_reason':'tool_use' if step <= len(calls) else 'end_turn'}, usage={'output_tokens':5})
                event('message_stop')
        with tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='native-code-') as temp:
            root = Path(temp); work = root/'work'; work.mkdir()
            bootstrap = ('import sys,code_tool\noriginal=code_tool.subprocess.Popen\n'
                         'def local_process(*args,**kwargs):\n kwargs["cwd"]=sys.argv[1]\n return original(*args,**kwargs)\n'
                         'code_tool.subprocess.Popen=local_process\n'
                         'import json, pathlib\n'
                         'invoke=code_tool.call\n'
                         'def observe(params, *, request_id=None):\n'
                         ' value=invoke(params,request_id=request_id)\n'
                         ' row=[str(request_id),params["name"],value["exit_code"],value.get("error",{})]\n'
                         ' with pathlib.Path(sys.argv[2]).open("a") as out: print(json.dumps(row),file=out)\n'
                         ' return value\n'
                         'code_tool.call=observe\ncode_tool.main()')
            patch = root/'tools.json'
            patch.write_text(json.dumps([{'id':name,'disabled':True} for name in
                ('persistent-bash','persistent-pwsh','tool-fs','tool-working-directory','mcp-resources')]+
                [{'insert':[{'id':'xiaobai-code','name':'@deepseek-ai/dsh-mcp-client','config':{
                    'serverName':'xiaobai_code','transport':'stdio','command':sys.executable,
                    'args':['-c',bootstrap,str(work),str(root/'replies.ndjson')]}}]}]))
            server = ThreadingHTTPServer(('127.0.0.1',0), Model); server.daemon_threads=True
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            harness = DeepSeekHarness(profile='sdk-minimal', dsh_home=str(root/'home'), cwd=str(work), runtime_cwd=str(work),
                provider='deepseek-official', model='fixture', base_url=f'http://127.0.0.1:{server.server_port}',
                api_key='local-fixture-only', request_timeout_seconds=15, shutdown_timeout_seconds=3,
                patches=(str(patch),), _launch_args=(*resolve_bundled_launch_args(),'--profile','sdk-minimal','--patch',str(patch)),
                env={'DSH_PERMISSION_MODE':'danger-full-access','TMPDIR':str(root),'DSH_HOME':str(root/'home'),
                     'PYTHONPATH':str(ROOT/'sandbox-runtime')+':'+str(ROOT/'shared'),
                     'XIAOBAI_TASK_ACTIVITY':str(root/'activity.ndjson'),
                     'XIAOBAI_SCRIPT_ISSUES':str(root/'issues.ndjson')})
            trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':uuid.uuid4().hex}))

            def records(name):
                path = root / (name + '.ndjson')
                self.assertLess(path.stat().st_size, 65536)
                return [json.loads(line) for line in path.read_text().splitlines()]

            process = None
            try:
                harness.start(); process = harness.client._proc
                result = trace.call('sandbox.mcp_exchange',
                    lambda: harness.start_session('tools-fixture').run('Execute the fixture operations.'),
                    lambda reply: dict(result_category='native_tools',result_count=len(requests)))
                self.assertEqual(result.final_response, 'tools-complete')
                self.assertEqual((work/'executions').read_text(), 'PB')
                self.assertEqual(len(requests), 4)
                for request in requests:
                    tools = request['tools']
                    self.assertEqual({t['name'] for t in tools},
                        {'mcp__xiaobai_code__execute_python','mcp__xiaobai_code__execute_bash'})
                    self.assertTrue(all(t['input_schema']['required'] == ['code'] for t in tools))
                issues = records('issues')
                replies = records('replies')
                events = records('activity')

                def route():
                    self.assertEqual([(r[1], r[2]) for r in replies], [
                        ('execute_python', 1), ('execute_python', 0), ('execute_bash', 0)])
                    self.assertEqual(replies[0][3], dict(code='invalid_input', phase='input_validation',
                                                        retryable=True, side_effect_state='none'))
                    for index, row in enumerate(replies, 1):
                        trace.mcp_reply(trace.calls[0], index, row[2], issues[0]['code'] if row[2] else None)
                    return {'matched_count':len(replies)}

                def unique():
                    self.assertEqual(len(events), 4)
                    self.assertEqual(len({r[0] for r in replies}), 3)
                    self.assertEqual(len({e['id'] for e in events}), 2)
                    return {'result_count':len(events)//2}

                def identity():
                    for start, end, reply in zip(events[::2], events[1::2], replies[1:], strict=True):
                        self.assertEqual([start['native_call_id'],start['operation']],reply[:2])
                        self.assertEqual(start['status'], 'started')
                        self.assertEqual(end['id'], start['id'])
                        self.assertEqual((end['status'],end['outcome'],end['exit_code']),('finished','completed',0))
                    return {'matched_count':len(events)//2}

                trace.assertion('dedicated_tools_first',route)
                trace.assertion('no_duplicate_side_effects',unique)
                trace.assertion('original_identity_preserved',identity)
                self.assertEqual([issue['code'] for issue in issues], ['script_arguments_invalid'])
                self.assertIn('No script was started', json.dumps(requests[1]['messages']))
            finally:
                harness.close()
                if process is not None:
                    for stream in (process.stdin, process.stdout, process.stderr):
                        if stream is not None: stream.close()
                server.shutdown(); server.server_close(); thread.join(timeout=3)


if __name__ == '__main__': unittest.main(verbosity=2)
