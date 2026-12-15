"""Compare original/candidate SQL on an owned MySQL database, never global stats.

Persistent worker connections isolate statement/lock cost; the separate 100k
HTTP arrival case covers application connection lifecycle and admission turnover.
Performance Schema reads target only these owned threads; no instrumentation or
server settings are changed. Timers include waits, not CPU-only measurements.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import statistics
from threading import Barrier
import time
from unittest.mock import patch

from check_real_machine_expansion import RealMySQL
from shared import admission, db

SOURCES=('user','studio','copy','approval','interaction')
EVENTS=('statement/sql/select','statement/sql/insert','statement/sql/update','statement/sql/commit')


def percentile(values, fraction):
    return round(sorted(values)[min(len(values)-1,math.ceil(len(values)*fraction)-1)],4)


def summary(values):
    return {'mean_ms':round(statistics.mean(values),4),'p95_ms':percentile(values,.95),'p99_ms':percentile(values,.99)}


def load_baseline(root):
    path=root/'shared/admission.py'
    spec=importlib.util.spec_from_file_location('shared._roundtrip_baseline',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module,hashlib.sha256(path.read_bytes()).hexdigest()


def thread_metrics(observer, ident):
    with observer.cursor() as cur:
        cur.execute('SELECT EVENT_NAME,COUNT_STAR,SUM_TIMER_WAIT,SUM_LOCK_TIME,SUM_ROWS_EXAMINED '
                    'FROM performance_schema.events_statements_summary_by_thread_by_event_name '
                    'WHERE THREAD_ID=%s AND EVENT_NAME IN (%s,%s,%s,%s)',(ident,*EVENTS))
        return {row['EVENT_NAME']:{key:int(row[key]) for key in ('COUNT_STAR','SUM_TIMER_WAIT','SUM_LOCK_TIME','SUM_ROWS_EXAMINED')} for row in cur.fetchall()}


def status(cur):
    cur.execute("SHOW SESSION STATUS WHERE Variable_name LIKE 'Handler_read_%'")
    return {row['Variable_name']:int(row['Value']) for row in cur.fetchall()}


def trial(module, workers, iterations):
    barrier=Barrier(workers)
    def run(index):
        owner=f'bench-{index}'
        with db.connect() as connection, db.connect(autocommit=True) as observer, connection.cursor() as cur:
            with observer.cursor() as monitor:
                monitor.execute('SELECT THREAD_ID FROM performance_schema.threads WHERE PROCESSLIST_ID=%s',(connection.thread_id(),))
                ident=monitor.fetchone()['THREAD_ID']
            before=status(cur);connection.rollback()
            metrics_before=thread_metrics(observer,ident)
            elapsed=[];held=[];waits=[];sql_elapsed=[];calls=0;locked=None
            execute=cur.execute
            def measured(sql,args=None):
                nonlocal calls,locked
                started=time.perf_counter();result=execute(sql,args);end=time.perf_counter()
                calls+=1;sql_elapsed.append((end-started)*1000)
                if sql.startswith('INSERT INTO queue_admission_usage'):
                    waits.append((end-started)*1000);locked=end
                return result
            cur.execute=measured
            barrier.wait(timeout=20);started=time.perf_counter()
            for _ in range(iterations):
                begin=time.perf_counter()
                module.check(cur,'dialogue',owner)
                connection.commit();end=time.perf_counter()
                elapsed.append((end-begin)*1000);held.append((end-locked)*1000)
            ended=time.perf_counter();cur.execute=execute
            metrics_after=thread_metrics(observer,ident)
            after=status(cur)
            return dict(elapsed=elapsed,held=held,waits=waits,sql_elapsed=sql_elapsed,calls=calls,start=started,end=ended,
                        handler={k:after[k]-v for k,v in before.items()},
                        database={event:{key:metrics_after[event][key]-v for key,v in values.items()} for event,values in metrics_before.items()})
    with ThreadPoolExecutor(workers) as pool:results=list(pool.map(run,range(workers)))
    count=workers*iterations;elapsed=max(r['end'] for r in results)-min(r['start'] for r in results)
    database={event:{key:sum(row['database'][event][key] for row in results) for key in ('COUNT_STAR','SUM_TIMER_WAIT','SUM_LOCK_TIME','SUM_ROWS_EXAMINED')} for event in EVENTS}
    return {'workers':workers,'checks':count,'seconds':round(elapsed,4),'checks_per_second':round(count/elapsed,2),
            'admission_statements_per_check':sum(r['calls'] for r in results)/count,
            'latency':summary([n for r in results for n in r['elapsed']]),
            'lock_held_through_commit':summary([n for r in results for n in r['held']]),
            'global_insert_including_lock_wait':summary([n for r in results for n in r['waits']]),
            'handler_reads_per_check':{key:sum(r['handler'][key] for r in results)/count for key in results[0]['handler']},
            'database_statements':database,
            'database_select_ms_per_check':round(database['statement/sql/select']['SUM_TIMER_WAIT']/1e9/count,4),
            'database_rows_examined_per_check':sum(v['SUM_ROWS_EXAMINED'] for v in database.values())/count}


def populate(fixture, *, historical, active):
    uid,cid,_,_=fixture.conversation()
    for status_name,count in (('completed',historical),('queued',active)):
        for first in range(0,count,500):
            with db.tx() as cur:
                rows=[(db.ident(),cid,uid,db.ident(),SOURCES[n%5],status_name) for n in range(first,min(count,first+500))]
                cur.executemany('INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,status,payload) VALUES(%s,%s,%s,%s,%s,%s,%s)',[(*r,'{}') for r in rows])


def plans(module):
    with db.tx() as cur:
        queries=[];execute=cur.execute
        def capture(sql,args=None):
            if 'MIN(created_at)' in sql:queries.append((sql,args))
            return execute(sql,args)
        cur.execute=capture;module.check(cur,'dialogue','plan-owner');cur.execute=execute
        result=[]
        for sql,args in queries:
            cur.execute('EXPLAIN ANALYZE '+sql,args)
            result.append({'sql':sql,'sources':args,'plan':next(iter(cur.fetchone().values()))})
        return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();baseline,digest=load_baseline(args.baseline)
    report={'baseline_admission_sha256':digest,'candidate_admission_sha256':hashlib.sha256(Path(admission.__file__).read_bytes()).hexdigest(),
            'scope':'owned MySQL; persistent per-worker sessions; same global category lock; alternating three paired rounds; no accepted tasks or paid calls',
            'timer_semantics':'Performance Schema own-thread statement elapsed (includes waits, not CPU); observed from another owned connection; no global resets/settings',
            'scenarios':[]}
    class Bench(RealMySQL):pass
    Bench.setUpClass()
    try:
        fixture=Bench()
        with patch.dict(os.environ,{'XIAOBAI_QUEUE_DIALOGUE_LIMIT':'100000','XIAOBAI_QUEUE_OWNER_LIMIT':'100','XIAOBAI_QUEUE_MAX_WAIT_SECONDS':'86400'}):
            for label,historical,active in (('empty',0,0),('historical',100000,10),('large_active',0,49990)):
                populate(fixture,historical=historical,active=active)
                scenario={'name':label,'historical_rows':0 if label=='empty' else 100000,'active_rows':{'empty':0,'historical':10,'large_active':50000}[label],
                          'plans':{'baseline':plans(baseline),'candidate':plans(admission)},'trials':[]}
                report['scenarios'].append(scenario)
                # Warm both paths before each scenario, then alternate order.
                trial(baseline,1,20);trial(admission,1,20)
                for workers in (1,8,32):
                    for repeat in range(3):
                        for name,module in ((('baseline',baseline),('candidate',admission)) if repeat%2==0 else (('candidate',admission),('baseline',baseline))):
                            result=trial(module,workers,max(20,320//workers))
                            scenario['trials'].append({'variant':name,'repeat':repeat,**result})
                            args.output.parent.mkdir(parents=True,exist_ok=True)
                            args.output.write_text(json.dumps(report,indent=2)+'\n')
                    print(json.dumps({'scenario':label,'workers':workers,'status':'paired_complete'}),flush=True)
    finally:Bench.tearDownClass()


if __name__=='__main__':main()
