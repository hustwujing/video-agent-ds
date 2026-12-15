"""Owned MySQL paired scheduler/capacity benchmark; no server setting changes.

Claims roll back on persistent sessions to compare identical queue state. This
isolates SQL cost, not task throughput; use the separate 100k HTTP arrival lab
for connection lifecycle and completed-task admission turnover.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import importlib.util
import json
import os
from pathlib import Path
from threading import Barrier, local
import time
from unittest.mock import patch
import shared
from shared import db, turns, media, director_queue, media_queue, provider_capacity
from check_sql_scheduling import SchedulingSQL
from benchmark_sql_roundtrips import summary, thread_metrics, status


def baseline(root,name):
    spec=importlib.util.spec_from_file_location('shared._baseline_'+name,root/'shared'/f'{name}.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def trial(modules,path,workers,iterations):
    state=local();barrier=Barrier(workers)
    @contextmanager
    def transaction():
        cur=state.cur
        for name in ('ready_turns','ready_media','changed_conversations','priority_cleanup'):setattr(cur,name,set())
        for name in ('priority_users','priority_activity'):setattr(cur,name,{})
        try:yield cur
        finally:state.connection.rollback()
    def work(_):
        with db.connect() as connection, db.connect(autocommit=True) as observer, connection.cursor() as cur:
            state.cur=cur;state.connection=connection
            with observer.cursor() as watch:
                watch.execute('SELECT THREAD_ID FROM performance_schema.threads WHERE PROCESSLIST_ID=%s',(connection.thread_id(),))
                ident=watch.fetchone()['THREAD_ID']
            before=status(cur);connection.rollback();metrics=thread_metrics(observer,ident)
            elapsed=[];queries=0;rows=0;execute=cur.execute
            def measured(sql,args=None):
                nonlocal queries,rows
                result=execute(sql,args);queries+=1
                if sql.lstrip().startswith(('SELECT','(SELECT')):rows+=max(0,cur.rowcount)
                return result
            cur.execute=measured;barrier.wait(timeout=30);start=time.perf_counter()
            for _ in range(iterations):
                begin=time.perf_counter()
                if path=='director':modules['turns'].claim()
                elif path=='media':modules['media'].claim('editing',admission=True)
                elif path=='media_all':modules['media'].claim()
                else:
                    with transaction() as cursor:modules['provider_capacity'].blocked(cursor,'image')
                elapsed.append((time.perf_counter()-begin)*1000)
            end=time.perf_counter();cur.execute=execute
            after=thread_metrics(observer,ident);reads=status(cur)
            return dict(elapsed=elapsed,queries=queries,rows=rows,start=start,end=end,
                reads={k:reads[k]-v for k,v in before.items()},
                database={event:{k:after[event][k]-v for k,v in values.items()} for event,values in metrics.items()})
    with ExitStack() as stack:
        stack.enter_context(patch.object(db,'tx',transaction))
        stack.enter_context(patch.object(modules['turns'],'tx',transaction))
        stack.enter_context(patch.object(shared,'director_queue',modules['director_queue']))
        stack.enter_context(patch.object(modules['media'],'media_queue',modules['media_queue']))
        with ThreadPoolExecutor(workers) as pool:results=list(pool.map(work,range(workers)))
    count=iterations*workers
    return dict(workers=workers,checks=count,latency=summary([v for r in results for v in r['elapsed']]),
        business_statements=sum(r['queries'] for r in results)/count,returned_rows=sum(r['rows'] for r in results)/count,
        checks_per_second=count/(max(r['end'] for r in results)-min(r['start'] for r in results)),
        handler_reads={k:sum(r['reads'][k] for r in results)/count for k in results[0]['reads']},
        database_select_ms=sum(r['database']['statement/sql/select']['SUM_TIMER_WAIT'] for r in results)/1e9/count,
        database_rows_examined=sum(v['SUM_ROWS_EXAMINED'] for r in results for v in r['database'].values())/count)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    names=('turns','media','director_queue','media_queue','provider_capacity')
    variants={'baseline':{n:baseline(args.baseline,n) for n in names},'candidate':{n:globals()[n] for n in names}}
    report={'scope':'owned MySQL, identical rollback fixtures, three alternating rounds; SQL timing includes lock waits; no global resets/settings','scenarios':[]}
    SchedulingSQL.setUpClass()
    fixture=SchedulingSQL()
    try:
        for scenario in ('empty','history','busy','provider_30_empty','provider_30_near','provider_30_full','provider_10000_near','provider_10000_full'):
            fixture.setUp()
            try:
                if scenario=='history':
                    for _ in range(200):
                        keys=[db.ident() for _ in range(500)]
                        with db.tx() as cur:
                            cur.executemany("INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,state,is_deleted) VALUES(%s,%s,%s,1,'ready',1)",[(k,k,k) for k in keys])
                            cur.executemany("INSERT INTO media_job_queue(job_id,category,owner_id,state,next_at,is_deleted) VALUES(%s,'editing',%s,'done',NOW(6),1)",[(k,k) for k in keys])
                if scenario=='busy':
                    cid=fixture.director_conversation();fixture.turn(cid);fixture.job()
                # Persist the admission mutex: rollback trials must not repeatedly
                # race to create a deliberately absent unique lock row.
                with db.tx() as cur:cur.execute("INSERT IGNORE INTO media_admission(resource) VALUES('provider')")
                paths=('director','media','media_all')
                if scenario.startswith('provider'):
                    paths=('provider',);limit=int(scenario.split('_')[1]);count=0 if scenario.endswith('empty') else limit-1 if scenario.endswith('near') else limit
                    os.environ.update({f'XIAOBAI_PROVIDER_{suffix}':str(limit) for suffix in ('INFLIGHT_LIMIT','IMAGE_INFLIGHT_LIMIT','REQUESTS_PER_MINUTE','IMAGE_REQUESTS_PER_MINUTE')})
                    for first in range(0,count,500):
                        keys=[db.ident() for _ in range(min(500,count-first))]
                        with db.tx() as cur:
                            cur.executemany("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,is_deleted,created_at) VALUES(%s,%s,'image',%s,%s,'unknown',1,NOW(6)-INTERVAL 2 MINUTE)",[(k,k,k,k) for k in keys])
                for path in paths:
                    item={'scenario':scenario,'path':path,'trials':[]};report['scenarios'].append(item)
                    for variant in variants.values():trial(variant,path,1,10)
                    for workers in (1,8,32):
                        for repeat in range(3):
                            for name in (('baseline','candidate') if repeat%2==0 else ('candidate','baseline')):
                                item['trials'].append(dict(variant=name,repeat=repeat,**trial(variants[name],path,workers,max(4,96//workers))))
                        args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,indent=2)+'\n')
                    print(json.dumps({'scenario':scenario,'path':path,'status':'paired_complete'}),flush=True)
            finally:fixture.doCleanups()
    finally:SchedulingSQL.tearDownClass()


if __name__=='__main__':main()
