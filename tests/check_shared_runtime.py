"""Real shared runtime lifecycle and native tool routing, using a local model stub."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from director_model_fixture import protocol_only_ledger

from check_dsh_multiplex import Stub
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from shared_runtime import Pool, Group
from runtime import Runtime
from mcp import Bridge, Handler
import tools


class Store:
    def __init__(self): self.data={}
    def put(self,path):
        data=path.read_bytes(); digest=hashlib.sha256(data).hexdigest(); self.data[digest]=data
        return {'digest':digest}
    def hydrate(self,manifest,root):
        for name,ref in manifest.items():
            path=root/name; path.parent.mkdir(parents=True,exist_ok=True); path.write_bytes(self.data[ref['digest']])


class Tools:
    def __init__(self,sid,directory,handoff=False,lease=None):
        self.conversation={'session_id':sid}; self.cid=sid; self.turn='test'; self.trace_id='test'
        self.root_turn_id='test';self.root_queued_at=None
        self.directory=directory; self.activity=threading.Lock()
        self.handoff=handoff; self.submitted=False
        self.lease=lease
    def call(self,name,args):
        assert name=='probe'
        self.submitted=self.handoff
        return {'session':self.cid,'cwd':str(self.directory)}


def main():
    with tempfile.TemporaryDirectory(prefix='shared-native-') as temp:
        root=Path(temp)
        Stub.workspace=root; Stub.tool_name='mcp__xiaobai__probe'
        model=ThreadingHTTPServer(('127.0.0.1',0),Stub)
        threading.Thread(target=model.serve_forever,daemon=True).start()
        pool=None
        try:
            with protocol_only_ledger(), patch.dict(os.environ,{'DEEPSEEK_API_KEY':'local-stub-only','DEEPSEEK_BASE_URL':f'http://127.0.0.1:{model.server_port}',
                                      'XIAOBAI_DSH_SUPERVISOR_SECONDS':'1','XIAOBAI_CLUSTER_DSH_HARNESS_COUNT':'1'}), \
                 patch.object(tools,'SCHEMAS',[{'name':'probe','description':'Return this session identity and workspace',
                    'inputSchema':{'type':'object','properties':{'command':{'type':'string'}}}}]), \
                 Bridge(str(root/'mcp.sock'),Handler) as bridge:
                pool=Pool(root,str(root/'mcp.sock')); pool.start_supervisor()
                assert pool.ready.wait(10)
                pool.harness.client._notifications.put('unmatched-lifecycle-fixture')
                deadline=time.monotonic()+3
                while pool.harness.client._notifications.qsize() and time.monotonic()<deadline: time.sleep(.02)
                assert pool.harness.client._notifications.qsize()==0
                pid=pool.harness.client._proc.pid
                store=Store(); manifests={}
                def turn(i,first=False,handoff=False):
                    sid='shared-session-'+str(i); runtime=pool.turn({'session_id':sid})
                    Stub.expected_workspaces['lane'+str(i)]=runtime.workspace
                    try:
                        task=Tools(sid,runtime.workspace,handoff,runtime.route_token)
                        with bridge.use(task):
                            session=runtime.session(sid,manifests.get(i),store,should_yield=lambda:task.submitted,
                                context_memory=lambda input_id=None, **kwargs:f'MEMORY-owned-session-{i}')
                            if first:
                                result=session.run('MUX:lane'+str(i)+' FIRST-ROUND')
                                assert 'reply-lane'+str(i) in result.final_response
                            result=session.run('TOOL-ROUND')
                            expected = {False:'-tool-ok','job':'任务已提交','interaction':'请在上方卡片中确认或选择'}
                            assert expected[handoff] in result.final_response,result.final_response
                            assert ('任务卡' in result.final_response) == (handoff == 'job')
                            runtime.stop()
                            manifests[i]=runtime.checkpoint(sid,store)
                            assert all(b'MEMORY-owned-session-' not in data for data in store.data.values()), 'ephemeral memory entered checkpoint'
                    finally: runtime.close()
                with ThreadPoolExecutor(max_workers=4) as executor:
                    list(executor.map(lambda i:turn(i,True),range(4)))
                    assert Stub.peak==4
                    assert pool.harness.client._proc.pid==pid
                    assert pool.harness.client._request_raw('xiaobai/capabilities')['sessions']==[]
                    assert pool.memories=={}, 'released turns retain context callbacks'
                    for request in Stub.requests:
                        lane = request['lane'][-1]
                        assert f'MEMORY-owned-session-{lane}' in request['latest']
                        assert all(f'MEMORY-owned-session-{other}' not in request['latest']
                                   for other in '0123' if other != lane), 'memory crossed session routes'
                    legacy_dir=root/'legacy'; legacy_dir.mkdir()
                    legacy=Runtime(legacy_dir,str(root/'mcp.sock'))
                    try:
                        with bridge.use(Tools('legacy-session',legacy_dir)):
                            session=legacy.session('legacy-session',None,store)
                            assert 'reply-lane0' in session.run('MUX:lane0 LEGACY-ROUND').final_response
                            legacy.stop()
                            old_manifest=legacy.checkpoint('legacy-session',store)
                    finally: legacy.close()
                    restored=pool.turn({'session_id':'legacy-session'})
                    try:
                        with bridge.use(Tools(restored.sid,restored.workspace,lease=restored.route_token)):
                            session=restored.session(restored.sid,old_manifest,store)
                            assert 'reply-lane0' in session.run('LEGACY-RESTORE').final_response
                    finally: restored.close()
                    list(executor.map(turn,range(4)))
                    handed=executor.submit(turn,0,False,'job')
                    sibling=executor.submit(turn,1)
                    waiting=executor.submit(turn,2,False,'interaction')
                    handed.result(); sibling.result(); waiting.result()
                    assert pool.harness.client._proc.pid==pid
                    assert pool.harness.client._request_raw('xiaobai/capabilities')['sessions']==[]
                    with ExitStack() as stack:
                        runtimes=[pool.turn({'session_id':'shared-session-'+str(i)}) for i in range(2)]
                        sessions=[]
                        for i,runtime in enumerate(runtimes):
                            stack.enter_context(bridge.use(Tools(runtime.sid,runtime.workspace,lease=runtime.route_token)))
                            sessions.append(runtime.session(runtime.sid,manifests[i],store))
                        Stub.blocked.clear(); Stub.release.clear()
                        futures=[executor.submit(s.run,'BLOCK-ROUND') for s in sessions]
                        deadline=time.monotonic()+5
                        while len(Stub.blocked)<2 and time.monotonic()<deadline: time.sleep(.02)
                        assert len(Stub.blocked)==2
                        cancelling=executor.submit(runtimes[0].interrupt)
                        closing=executor.submit(runtimes[0].stop)
                        cancelling.result(); closing.result()
                        assert runtimes[0].sid not in pool.harness.client._request_raw('xiaobai/capabilities')['sessions']
                        result=futures[0].result(timeout=5)
                        assert result.finish_reason not in ('completed','success','end_turn'),result.finish_reason
                        assert not futures[1].done(),'closing one session stopped the other'
                        assert pool.harness.client._proc.pid==pid
                        Stub.release.set(); futures[1].result(timeout=5)
                        for runtime in runtimes: runtime.close()
                    # Simulate a native crash during an unfinished turn, without
                    # allowing the supervisor to replay that prompt or its tools.
                    lost=pool.turn({'session_id':'shared-session-0'})
                    with bridge.use(Tools(lost.sid,lost.workspace,lease=lost.route_token)):
                        session=lost.session(lost.sid,manifests[0],store)
                        Stub.blocked.clear(); Stub.release.clear()
                        pending=executor.submit(session.run,'BLOCK-ROUND')
                        deadline=time.monotonic()+5
                        while not Stub.blocked and time.monotonic()<deadline: time.sleep(.02)
                        assert Stub.blocked
                        request_count=len(Stub.requests)
                        native=pool.harness
                        native.client._proc.kill(); native.client._proc.wait(timeout=5)
                        try: pending.result(timeout=5)
                        except Exception as error: assert type(error).__name__=='TransportClosedError'
                        else: raise AssertionError('Crashed turn falsely succeeded')
                        lost.close()
                    deadline=time.monotonic()+8
                    while time.monotonic()<deadline:
                        native=pool.harness
                        if pool.ready.is_set() and native and native.client._proc and native.client._proc.pid!=pid: break
                        time.sleep(.05)
                    else: raise AssertionError('Supervisor did not restart the native process')
                    assert len(Stub.requests)==request_count,'Supervisor replayed interrupted work'
                    Stub.release.set()
                    list(executor.map(turn,range(4)))
                    assert pool.harness.client._request_raw('xiaobai/capabilities')['sessions']==[]
                grouped_dir=root/'grouped'; grouped_dir.mkdir()
                with patch.dict(os.environ,{'XIAOBAI_CLUSTER_DSH_HARNESS_COUNT':'6','XIAOBAI_DSH_WORKER_COUNT':'3',
                                            'XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'12'}):
                    grouped=Group(grouped_dir,str(root/'mcp.sock'))
                    try:
                        grouped.start_supervisor()
                        assert all(p.ready.wait(10) for p in grouped.pools)
                        assert len({p.harness.client._proc.pid for p in grouped.pools})==2
                        assigned=[grouped.turn({'session_id':'grouped-session-'+str(i)}) for i in range(4)]
                        assert grouped.active==[2,2]
                        def run_assigned(i):
                            task=assigned[i]
                            try:
                                with bridge.use(Tools(task.sid,task.workspace,lease=task.route_token)):
                                    session=task.session(task.sid,None,store)
                                    assert 'reply-lane'+str(i) in session.run('MUX:lane'+str(i)+' GROUP-ROUND').final_response
                            finally: task.close()
                        with ThreadPoolExecutor(max_workers=4) as executor:
                            list(executor.map(run_assigned,range(4)))
                        assert grouped.active==[0,0]
                        assert all(p.harness.client._request_raw('xiaobai/capabilities')['sessions']==[] for p in grouped.pools)
                        failed=grouped.pools[0].harness.client._proc
                        sibling_pid=grouped.pools[1].harness.client._proc.pid
                        failed.kill(); failed.wait(timeout=5)
                        deadline=time.monotonic()+8
                        while time.monotonic()<deadline:
                            replacement=grouped.pools[0].harness
                            if grouped.pools[0].ready.is_set() and replacement and replacement.client._proc and replacement.client._proc.pid!=failed.pid: break
                            time.sleep(.05)
                        else: raise AssertionError('Group member did not restart')
                        assert grouped.pools[1].harness.client._proc.pid==sibling_pid
                    finally: grouped.close()
                print('PASS: four sessions share one native PID and isolated tool routes; session handoff/cancel preserve sibling; release/restoration; legacy checkpoint; supervisor restart')
        finally:
            Stub.release.set()
            if pool: pool.close()
            model.shutdown(); model.server_close()


if __name__=='__main__': main()
