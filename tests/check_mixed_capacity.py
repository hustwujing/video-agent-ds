"""Exclusive local API/SSE churn, with controlled director completion and real leases."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import time
from urllib.request import Request, build_opener, ProxyHandler

import run_ultimate_100k as lab
from scripts.real_machine_hooks import DirectToolEvidence
from scripts import ultimate_session
from shared import db, turns


def open_stream(stack, endpoint, cid, cookie, after=0):
    # The real gate has one initial handshake and no extra SSE burst.
    from shared.runtime_config import allocation
    time.sleep(1/allocation('CLUSTER_SSE_CONNECT_RPS','API_INSTANCE_COUNT')+.05)
    url = endpoint+'/api/conversations/'+cid+'/events'
    request = Request(url,headers={'Cookie':'xiaobai_session='+cookie,'Last-Event-ID':str(after)})
    stream = stack.enter_context(build_opener(ProxyHandler({})).open(request,timeout=8))
    assert stream.status==200 and stream.readline(256).startswith(b'retry: ')
    return stream


def read_until(stream, turn, *, kind=None, after=0):
    deadline = time.monotonic()+12
    last = after
    for _ in range(96):
        assert time.monotonic()<deadline
        line = stream.readline(65537)
        assert line and len(line)<=65536
        if not line.startswith(b'data: '):
            continue
        row = json.loads(line[6:])
        if 'seq' not in row:
            continue
        assert row['seq']>last
        last = row['seq']
        if row.get('turn_id')==turn and (not kind or row['kind']==kind):
            return last
    raise AssertionError('No matching original event before frame limit')


def quota_released():
    with db.tx() as cur:
        for sql in ('SELECT 1 FROM sse_connections LIMIT 1',
                    'SELECT 1 FROM sse_quota_usage WHERE active_count<>0 LIMIT 1',
                    'SELECT 1 FROM conversations WHERE lease IS NOT NULL LIMIT 1',
                    "SELECT 1 FROM turns WHERE status IN ('queued','running') LIMIT 1"):
            cur.execute(sql)
            if cur.fetchone():
                return False
    return True


def memory(apis):
    result = dict(fds=0,threads=0,rss=0,pss=0,children=0)
    for api in apis:
        assert api.poll() is None
        path = Path('/proc')/str(api.pid)
        result['pss'] += lab.pss_bytes(api.pid)
        result['rss'] += int((path/'statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')
        result['threads'] += len(list((path/'task').iterdir()))
        result['fds'] += len(list((path/'fd').iterdir()))
        result['children'] += len((path/'task'/str(api.pid)/'children').read_text().split())
    return result


class Mixed:
    case_id = 'RM-TODOS-MIXED-CAPACITY-001'
    selector = 'mixed_activity_stream_cancel_exit_turnover'
    waves = 6
    users = 3*waves

    def __init__(self,trace,nonce):
        self.trace, self.nonce = trace, nonce
        self.started, self.final, self.samples = set(), {}, []
        self.collection = self.report = None

    def observe(self,name,invoke):
        return self.trace.call(name,invoke,lambda result:dict(result_category='observed',result_count=len(result)))

    def exercise(self,base,ports,env,processes,logs,ready,report):
        apis = [p for p in processes if '--api' in p.args]
        urls = ['http://127.0.0.1:'+str(port) for port in ports]
        assert len(apis)==2 and report['users']==self.users
        report['samples'] = self.samples
        for wave in range(self.waves):
            batch = [lab.identity(self.nonce,wave*3+j) for j in range(3)]
            with ExitStack() as stack:
                def connect():
                    return [open_stream(stack,endpoint,cid,cookie) for endpoint,(_,cid,_,cookie)
                            in zip([urls[0],urls[1],base],[batch[0],batch[1],batch[1]],strict=True)]
                def submit():
                    return [json.loads(lab.request(base,'/api/conversations/'+cid+'/messages',cookie=cookie,
                            body={'text':'隔离资源回收 '+cid,'request_id':rid}))['turn_id']
                            for _,cid,rid,cookie in batch]
                tids = self.observe('api.messages',submit)
                assert len(set(tids))==3 and not self.started.intersection(tids)
                self.started.update(tids)
                jobs = self.observe('turns.claim',lambda:[
                    lab.until(turns.claim,8,'turn not claimed') for _ in range(2)])
                by_cid = {row[1]: (row,tid) for row,tid in zip(batch,tids,strict=True)}
                running = [conversation['id'] for conversation,_ in jobs]
                queued, = by_cid.keys()-set(running)
                batch,tids = zip(*(by_cid[cid] for cid in [*running,queued]),strict=True)
                assert [turn['id'] for _,turn in jobs]==list(tids[:2])
                streams = self.observe('api.events',connect)
                with db.tx() as cur:
                    cur.execute('SELECT 1 AS active FROM sse_connections LIMIT 4')
                    assert len(cur.fetchall())==3
                after = read_until(streams[0],tids[0])
                streams[0].close()
                streams[2].close()
                def cancel(index):
                    _,cid,_,cookie = batch[index]
                    path = '/api/conversations/'+cid+'/turns/'+tids[index]+'/cancel'
                    return json.loads(lab.request(base,path,cookie=cookie,body={}))['status']
                def execute():
                    assert cancel(2)=='cancelled'
                    assert cancel(1)=='cancelling'
                    return {turn['id']:turns.finish(conversation,turn) for conversation,turn in jobs}
                ends = self.observe('turns.cancel_finish',execute)
                assert ends=={tids[0]:'completed',tids[1]:'cancelled'}
                ends[tids[2]] = 'cancelled'
                self.final.update(ends)
                def replay():
                    _,cid,_,cookie = batch[0]
                    resumed = open_stream(stack,urls[1],cid,cookie,after)
                    return [read_until(resumed,tids[0],kind='turn.completed',after=after),
                            read_until(streams[1],tids[1],kind='turn.cancelled')]
                self.observe('api.resume',replay)
                self.samples.append(dict(wave=wave,busy=memory(apis)))
            lab.until(quota_released,10,'SSE quota or turn not released')
            time.sleep(.5)
            self.samples[-1]['idle'] = memory(apis)
            if wave==2:
                def replace():
                    old = apis[0]
                    old.terminate()
                    old.wait(timeout=10)
                    new = lab.server_process(old.args,{**env,'XIAOBAI_SERVICE':'api'},logs[0])
                    processes.append(new)
                    apis[0] = new
                    lab.until(lambda:ready(ports[0]),20,'replacement API failed')
                    assert old.pid!=new.pid and quota_released()
                    return [new.pid]
                self.observe('api.replace',replace)
        with db.tx() as cur:
            cur.execute("SELECT turn_id,kind FROM conversation_events WHERE kind IN "
                        "('turn.completed','turn.cancelled','turn.failed') LIMIT %s",(self.users+1,))
            self.events = cur.fetchall()
            # Dialogue cancellation/restart waves must not open a direct order.
            for table in ('provider_attempts','credit_order_items','credit_transactions'):
                cur.execute('SELECT 1 FROM '+table+' LIMIT 1')
                assert cur.fetchone() is None
        report.update(terminal_events=len(self.events),turn_count=len(self.started))

    def verify(self):
        def route():
            names = ['api.messages','turns.claim','api.events','turns.cancel_finish','api.resume']
            expected = names*3+['api.replace']+names*3
            assert [c['name'] for c in self.trace.calls]==expected
            assert self.collection and not self.collection['missing']
            assert all(s['complete'] and s['bytes'] for s in self.collection['sources'][:2])
            signals = [r for r in self.collection['observations'] if r['signals']]
            assert not signals,[(s['event'],s.get('error_code')) for s in signals[:5]]
            return dict(matched_count=len(self.trace.calls),expected_count=len(expected))
        def effects():
            assert self.report['status']=='workload_completed'
            assert self.report['provider_requests']==0
            telemetry = self.report['telemetry']
            assert telemetry['samples'] and not telemetry['errors']
            assert len(self.samples)==self.waves and len(self.events)==self.users
            assert all(not sample['idle']['children'] for sample in self.samples)
            assert sum(status=='completed' for status in self.final.values())==self.waves
            return dict(result_count=len(self.events),expected_count=self.users)
        def identity():
            observed = {row['turn_id']:row['kind'].split('.')[-1] for row in self.events}
            assert observed==self.final and self.started==set(observed)
            return dict(matched_count=len(observed),expected_count=self.users)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',effects)
        self.trace.assertion('original_identity_preserved',identity)


if __name__=='__main__':
    if not __debug__ or os.getenv('XIAOBAI_RUN_MIXED_CAPACITY')!='1':
        raise RuntimeError('Requires exclusive mixed capacity test window and assertions')
    directory,_ = ultimate_session.prepare(os.environ)
    os.environ[ultimate_session.SESSION] = directory.name
    with DirectToolEvidence(Mixed.selector,{'execution_id':directory.name}) as trace:
        workload = Mixed(trace,directory.name)
        lab.run(mixed=workload)
        workload.verify()
