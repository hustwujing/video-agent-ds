"""Exercise the installed native Harness process with four sessions and a local model stub."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.metadata
import json
from pathlib import Path
import re
import tempfile
import threading
import time

from deepseek_harness import DeepSeekHarness


class Stub(BaseHTTPRequestHandler):
    lock = threading.Lock()
    active = peak = 0
    barrier = threading.Barrier(4)
    requests = []
    blocked = {}
    release = threading.Event()
    workspace = None
    expected_workspaces = {}
    tool_name = 'bash'

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = body.get('messages', [])
        text = json.dumps(messages)
        lanes = set(re.findall(r'MUX:lane[0-3]', text))
        if len(lanes) != 1:
            self.send_error(400, 'session context contamination')
            return
        lane = next(iter(lanes)).split(':')[1]
        latest = json.dumps(messages[-1])
        tool_result = 'tool_result' in latest
        use_tool = 'TOOL-ROUND' in latest and not tool_result
        with self.lock:
            type(self).active += 1
            type(self).peak = max(self.peak, self.active)
            self.requests.append({'lane':lane,'latest':latest,'tools':body.get('tools',[])})
        try:
            if 'FIRST-ROUND' in latest:
                self.barrier.wait(timeout=8)
            if 'BLOCK-ROUND' in latest:
                with self.lock:
                    self.blocked[lane] = True
                self.release.wait(15)
            if tool_result:
                expected = str(self.expected_workspaces.get(lane, self.workspace / lane))
                assert expected in latest, ('tool cwd mismatch',lane,latest)
            self.send_response(200)
            self.send_header('Content-Type','text/event-stream')
            self.end_headers()
            def event(kind, **fields):
                self.wfile.write(('event: '+kind+'\ndata: '+json.dumps({'type':kind,**fields})+'\n\n').encode())
                self.wfile.flush()
            event('message_start',message={'id':'msg-'+lane,'type':'message','role':'assistant',
                  'model':body['model'],'content':[],'stop_reason':None,'usage':{'input_tokens':10,'output_tokens':0}})
            if use_tool:
                names = [tool['name'] for tool in body.get('tools', [])]
                assert self.tool_name in names, names
                event('content_block_start',index=0,content_block={'type':'tool_use','id':'pwd-'+lane,'name':self.tool_name,'input':{}})
                event('content_block_delta',index=0,delta={'type':'input_json_delta','partial_json':json.dumps({'command':'pwd'})})
            else:
                event('content_block_start',index=0,content_block={'type':'text','text':''})
                event('content_block_delta',index=0,delta={'type':'text_delta','text':'reply-'+lane+('-tool-ok' if tool_result else '-ok')})
            event('content_block_stop',index=0)
            event('message_delta',delta={'stop_reason':'tool_use' if use_tool else 'end_turn'},usage={'output_tokens':5})
            event('message_stop')
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with self.lock:
                type(self).active -= 1


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    report={'sdk':importlib.metadata.version('deepseek-harness-sdk'),
            'runtime':importlib.metadata.version('deepseek-harness-runtime-bin')}
    with tempfile.TemporaryDirectory(prefix='dsh-multiplex-') as temp:
        root=Path(temp); workspace=root/'work'; workspace.mkdir()
        Stub.workspace=workspace
        server=ThreadingHTTPServer(('127.0.0.1',0),Stub)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        harness=DeepSeekHarness(profile='sdk-minimal',cwd=str(workspace),dsh_home=str(root/'home'),
             base_url=f'http://127.0.0.1:{server.server_port}',api_key='local-stub-only',
             request_timeout_seconds=15,shutdown_timeout_seconds=3,
             env={'DSH_SYSTEM_PROMPT':'Use the requested tool if asked.','TMPDIR':temp,
                  'DEEPSEEK_API_KEY':'local-stub-only'})
        try:
            harness.start()  # Initialize once before concurrent use.
            report['startup_initialized_once_before_threads']=True
            pid=harness.client._proc.pid
            sessions=[harness.start_session('multiplex-'+str(i)) for i in range(4)]
            def run(index, prompt):
                result=sessions[index].run(prompt)
                assert result.session_id==sessions[index].id
                assert 'reply-lane'+str(index) in result.final_response, result
                for notification in result.notifications:
                    sid=notification.payload.get('sessionId')
                    assert sid is None or sid==sessions[index].id, (index,sid)
                assert harness.client._proc.pid==pid
                return result
            with ThreadPoolExecutor(max_workers=4) as pool:
                started=time.monotonic()
                first=list(pool.map(lambda i:run(i,'MUX:lane'+str(i)+' FIRST-ROUND'), range(4)))
                report['first_round_seconds']=round(time.monotonic()-started,3)
                assert Stub.peak==4, Stub.peak
                report['single_runtime_pid']=pid
                report['peak_simultaneous_model_requests']=Stub.peak
                for i,session in enumerate(sessions):
                    path=workspace/('lane'+str(i)); path.mkdir()
                    assert session.set_working_directory(str(path))==str(path)
                second=list(pool.map(lambda i:run(i,'FOLLOWUP-ROUND'), range(4)))
                report['context_and_notifications_isolated']=True
                assert all(s.get_working_directory()==str(workspace/('lane'+str(i))) for i,s in enumerate(sessions))
                tool=list(pool.map(lambda i:run(i,'TOOL-ROUND use bash pwd'), range(4)))
                assert all('-tool-ok' in result.final_response for result in tool)
                report['session_working_directories_and_bash_isolated']=True
                futures=[pool.submit(run,i,'BLOCK-ROUND') for i in range(2)]
                deadline=time.monotonic()+5
                while len(Stub.blocked)<2 and time.monotonic()<deadline:
                    time.sleep(.02)
                assert len(Stub.blocked)==2
                try:
                    response=harness.client._request_raw('session/cancel',{'sessionId':sessions[0].id},timeout_seconds=3)
                    report['session_cancel_rpc']={'result':response}
                except Exception as error:
                    report['session_cancel_rpc']={'error_type':type(error).__name__,'error':str(error)}
                Stub.release.set()
                for future in futures: future.result(timeout=10)
                report['runtime_survives_cancel_probe']=harness.client._proc.poll() is None
                try:
                    response=harness.client._request_raw('session/close',{'sessionId':sessions[0].id},timeout_seconds=3)
                    report['session_close_rpc']={'result':response}
                except Exception as error:
                    report['session_close_rpc']={'error_type':type(error).__name__,'error':str(error)}
                reopened=harness.start_session(sessions[0].id)
                result=reopened.run('REOPEN-HANDLE-ROUND')
                assert 'reply-lane0' in result.final_response
                report['reopen_python_handle_preserves_live_session']=True
                deadline=time.monotonic()+3
                while time.monotonic()<deadline:
                    logs=list((root/'home'/'sessions').rglob('session.v4.jsonl'))
                    if len(logs)==4 and all([json.loads(line)['type'] for line in log.read_text().splitlines()
                                            if json.loads(line).get('type') in ('turn/start','turn/end')][-1:]==['turn/end']
                                           for log in logs):
                        break
                    time.sleep(.02)
                else:
                    raise AssertionError('No durable completed turns while runtime is alive')
                report['completed_turn_logs_saved_while_runtime_alive']=True
            harness.close()
            logs=list((root/'home'/'sessions').rglob('session.v4.jsonl'))
            assert len(logs)==4,len(logs)
            for log in logs:
                markers=set(re.findall(r'MUX:lane[0-3]',log.read_text()))
                assert len(markers)==1,markers
            report['four_persisted_logs_isolated']=True
            with DeepSeekHarness(profile='sdk-minimal',cwd=str(workspace),dsh_home=str(root/'home'),
                 base_url=f'http://127.0.0.1:{server.server_port}',api_key='local-stub-only',
                 request_timeout_seconds=15,shutdown_timeout_seconds=3,env={'TMPDIR':temp}) as resumed:
                restored=[resumed.resume_session(session.id) for session in sessions]
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results=list(pool.map(lambda s:s.run('RESUME-ROUND'),restored))
                assert all('reply-lane'+str(i) in r.final_response for i,r in enumerate(results))
                assert all(s.get_working_directory()==str(workspace/('lane'+str(i))) for i,s in enumerate(restored))
                report['resume_preserves_context_and_cwd']=True
                # This PID belongs only to this disposable test instance. Simulate
                # an unexpected native exit, never a production worker or Harness.
                process=resumed.client._proc
                process.terminate()
                process.wait(timeout=5)
                try:
                    restored[0].run('AFTER-CRASH-ROUND')
                    report['sdk_automatically_restarts_dead_runtime']=True
                except Exception as error:
                    report['sdk_automatically_restarts_dead_runtime']=False
                    report['after_crash_error_type']=type(error).__name__
                report['simulated_exit_pid']=process.pid
            with DeepSeekHarness(profile='sdk-minimal',cwd=str(workspace),dsh_home=str(root/'home'),
                 base_url=f'http://127.0.0.1:{server.server_port}',api_key='local-stub-only',
                 request_timeout_seconds=15,shutdown_timeout_seconds=3,env={'TMPDIR':temp}) as replacement:
                recovered=[replacement.resume_session(session.id) for session in sessions]
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results=list(pool.map(lambda s:s.run('RECOVER-AFTER-CRASH'),recovered))
                assert all('reply-lane'+str(i) in r.final_response for i,r in enumerate(results))
                assert all(s.get_working_directory()==str(workspace/('lane'+str(i))) for i,s in enumerate(recovered))
                report['replacement_process_recovers_four_saved_sessions_after_crash']=True
        finally:
            Stub.release.set()
            harness.close()
            server.shutdown(); server.server_close()
    print(json.dumps(report,ensure_ascii=False,indent=2))
    if args.output:
        args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':
    main()
