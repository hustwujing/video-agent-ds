"""100k disposable-MySQL benchmark for final scheduler, event, SSE and material paths."""

from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
from isolated_cache import isolated_cache
from threading import Barrier
import time

import pymysql

from shared import db,media,sse_limit,turns
from scripts.real_machine_hooks import DirectToolEvidence


ROOT=Path(__file__).resolve().parents[1]
OUTPUT=Path(os.getenv('XIAOBAI_AUDIT_OUTPUT',str(ROOT/'.data/audit/final-100k')))
OUTPUT.mkdir(parents=True,exist_ok=True)
N=100000
BATCH=1000


def percentile(values,fraction):
    return round(sorted(values)[min(len(values)-1,math.ceil(len(values)*fraction)-1)],3)


def timing(function,samples=30):
    values=[]
    for _ in range(samples):
        started=time.perf_counter();function();values.append((time.perf_counter()-started)*1000)
    return {'samples':samples,'p50_ms':percentile(values,.5),'p95_ms':percentile(values,.95),'max_ms':round(max(values),3)}


name='xiaobai_claim_check_100k_'+db.ident()[:10]
with DirectToolEvidence('five_authority_and_projection_sets', {'run_id':name}) as evidence, isolated_cache(OUTPUT) as client:
    admin=pymysql.connect(connect_timeout=5,read_timeout=60,write_timeout=60,host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                          user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
    created=False
    report={'scale':N,'load_seconds':{},'timings':{},'plans':{},'parallel':{}}
    try:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created=True
        os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
                          XIAOBAI_SERVICE='real-100k-test',
                          XIAOBAI_LIBRARY_SYNC_ENABLED='0',XIAOBAI_DSH_WORKER_COUNT='1',XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY='16',
                          XIAOBAI_DIRECTOR_OWNER_CONCURRENCY='2',XIAOBAI_MEDIA_OWNER_CONCURRENCY='1',XIAOBAI_MEDIA_CLAIM_SCAN_LIMIT='8',
                          XIAOBAI_SSE_QUOTA_SHARDS='8',XIAOBAI_CLUSTER_SSE_CONNECTION_LIMIT='200000')
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                for statement in (ROOT/file).read_text().split(';'):
                    if statement.strip():cur.execute(statement)

        started=time.perf_counter()
        for first in range(0,N,BATCH):
            accounts=[];conversations=[];messages=[];queues=[];jobs=[];job_queues=[]
            for index in range(first,min(N,first+BATCH)):
                uid=f'{index//10+1:032x}';cid=f'{index+1000000:032x}';tid=f'{index+2000000:032x}';jid=f'{index+3000000:032x}'
                if index%10==0:accounts.append((uid,'bench-'+uid))
                conversations.append((cid,uid,cid));messages.append((tid,cid,uid,tid,tid,1700000000000+index,int(index%10==0)))
                queues.append((cid,uid,tid,index+1,int(index%10==0)));kind='run_generation' if index%2 else 'video_read';category='generation' if index%2 else 'editing'
                jobs.append((jid,cid,uid,tid,kind,jid));job_queues.append((jid,category,uid))
            with db.tx() as cur:
                if accounts:cur.executemany("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",accounts)
                cur.executemany("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'bench',%s)",conversations)
                cur.executemany("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,root_turn_id,root_queued_at,queue_class) VALUES(%s,%s,%s,%s,'user','{}',%s,%s,%s)",messages)
                cur.executemany("INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,is_priority,deadline) VALUES(%s,%s,%s,%s,%s,NOW(6)+INTERVAL 1 DAY)",queues)
                if accounts:cur.executemany('INSERT INTO director_owner_queue(owner_id,ready_count,eligible,normal_eligible,priority_ready_count,priority_eligible) VALUES(%s,10,1,1,1,1)',[(row[0],) for row in accounts])
                cur.executemany("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,created_at,queue_deadline) "
                                "VALUES(%s,%s,%s,%s,'',%s,%s,'{}','queued','queued',NOW(6),NOW(6)+INTERVAL 1 DAY)",jobs)
                cur.executemany("INSERT INTO media_job_queue(job_id,category,owner_id,state,phase_class,next_at,deadline) VALUES(%s,%s,%s,'ready','admission',NOW(6),NOW(6)+INTERVAL 1 DAY)",job_queues)
        with db.tx() as cur:
            cur.execute("INSERT INTO media_owner_usage(owner_id,running_count) SELECT id,0 FROM accounts WHERE is_deleted=0")
            cur.execute("INSERT INTO media_owner_queue(category,owner_id,ready_count,admission_ready_count,eligible_admission,admission_head_job_id,admission_head_next_at) "
                        "SELECT category,owner_id,COUNT(*),COUNT(*),1,MIN(job_id),MIN(next_at) FROM media_job_queue WHERE is_deleted=0 GROUP BY category,owner_id")
        report['load_seconds']['tasks']=round(time.perf_counter()-started,3);print('loaded tasks',report['load_seconds']['tasks'],flush=True)

        started=time.perf_counter()
        for first in range(0,N,BATCH):
            items=[];versions=[];documents=[]
            for index in range(first,min(N,first+BATCH)):
                item_key=f'{index+4000000:032x}';slug='char-'+str(index);title='素材 '+str(index)
                items.append((item_key,slug,slug,title,index+1))
                descriptor=db.encode({'kind':'character','slug':slug,'entity_id':slug,'title':title,'description':'','tags':[],
                                      'readiness':'ready','metadata':{},'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,
                                      'file_index':[],'file_count':0,'size_bytes':0})
                versions.append((index+1,descriptor,index+1));documents.append(('character:'+slug,index+1,'character',slug,f'{index:016x}'))
            with db.tx() as cur:
                cur.executemany("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) "
                                "VALUES(%s,'character',%s,%s,%s,'','[]','ready','{}','{}','[]',0,0,%s)",items)
                cur.executemany("INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,%s,%s,'0')",[(row[0],row[2],row[1]) for row in versions])
                cur.executemany("INSERT INTO material_version_usage(item_id,item_version) VALUES(%s,1)",[(row[0],) for row in versions])
                cur.executemany("INSERT INTO material_search_documents(doc_key,item_id,item_version,entity_type,entity_id,doc_hash) VALUES(%s,%s,1,%s,%s,%s)",documents)
        report['load_seconds']['materials']=round(time.perf_counter()-started,3);print('loaded materials',report['load_seconds']['materials'],flush=True)

        started=time.perf_counter();event_cid=f'{1000000:032x}'
        for first in range(0,N,BATCH):
            with db.tx() as cur:
                cur.executemany("INSERT INTO conversation_events(conversation_id,seq,kind,payload) VALUES(%s,%s,'job.progress','{}')",
                                [(event_cid,index+1) for index in range(first,min(N,first+BATCH))])
        with db.tx() as cur:cur.execute('UPDATE conversations SET next_seq=%s WHERE id=%s',(N+1,event_cid))
        report['load_seconds']['events']=round(time.perf_counter()-started,3);print('loaded events',report['load_seconds']['events'],flush=True)

        started=time.perf_counter()
        for first in range(0,N,BATCH):
            rows=[]
            for index in range(first,min(N,first+BATCH)):
                token=f'{index+5000000:032x}';rows.append((token,'bench:',f'{index+6000000:032x}',f'{index+7000000:032x}',index%8))
            with db.tx() as cur:cur.executemany("INSERT INTO sse_connections(token,namespace,owner_id,conversation_id,quota_shard,expires_at) VALUES(%s,%s,%s,%s,%s,NOW(6)+INTERVAL 1 HOUR)",rows)
        with db.tx() as cur:
            cur.execute("INSERT INTO sse_quota_usage(namespace,scope_type,scope_key,active_count) SELECT namespace,'shard',CAST(quota_shard AS CHAR),COUNT(*) FROM sse_connections GROUP BY namespace,quota_shard")
            cur.execute("INSERT INTO sse_quota_usage(namespace,scope_type,scope_key,active_count) SELECT namespace,'owner',owner_id,COUNT(*) FROM sse_connections GROUP BY namespace,owner_id")
            cur.execute("INSERT INTO sse_quota_usage(namespace,scope_type,scope_key,active_count) SELECT namespace,'conversation',conversation_id,COUNT(*) FROM sse_connections GROUP BY namespace,conversation_id")
        report['load_seconds']['sse']=round(time.perf_counter()-started,3);print('loaded sse',report['load_seconds']['sse'],flush=True)

        with db.tx() as cur:
            cur.execute('SELECT mtime FROM material_items WHERE id=99000');material_anchor=cur.fetchone()['mtime']
        queries={
          'director_priority_owner':("SELECT * FROM director_owner_queue FORCE INDEX(idx_director_priority_owner) WHERE priority_eligible=1 AND is_deleted=0 AND running_count<2 ORDER BY last_started,id LIMIT 1",()),
          'director_priority_head':("SELECT * FROM director_conversation_queue FORCE INDEX(idx_director_priority_head) WHERE owner_id=%s AND state='ready' AND is_deleted=0 AND is_priority=1 ORDER BY head_sequence_id,id LIMIT 1",(f'{1:032x}',)),
          'director_owner_ready':("SELECT * FROM director_owner_queue FORCE INDEX(idx_director_owner_ready) WHERE eligible=1 AND ready_count>0 AND running_count<2 AND is_deleted=0 ORDER BY last_started,id LIMIT 1",()),
          'director_owner_head':("SELECT * FROM director_conversation_queue FORCE INDEX(idx_director_owner_head) WHERE owner_id=%s AND state='ready' AND is_deleted=0 ORDER BY head_sequence_id,id LIMIT 1",(f'{1:032x}',)),
          'media_owner_head':("SELECT admission_head_job_id FROM media_owner_queue FORCE INDEX(idx_media_owner_admission) WHERE category='editing' AND eligible_admission=1 AND admission_head_next_at<=NOW(6) AND is_deleted=0 ORDER BY admission_head_next_at,last_started,id LIMIT 8",()),
          'media_owner_lock':("SELECT * FROM media_owner_queue FORCE INDEX(idx_media_owner_lock) WHERE owner_id=%s AND is_deleted=0 ORDER BY id FOR UPDATE",(f'{1:032x}',)),
          'media_job_point':("SELECT * FROM media_job_queue WHERE job_id=%s AND state='ready' AND is_deleted=0",(f'{3000000:032x}',)),
          'event_deep_cursor':("SELECT seq,kind,payload FROM conversation_events WHERE conversation_id=%s AND is_deleted=0 AND seq>%s ORDER BY seq LIMIT 200",(event_cid,99000)),
          'material_deep_cursor':("SELECT id,item_key,title FROM material_items FORCE INDEX(idx_material_kind_list) WHERE kind='character' AND is_deleted=0 AND (mtime<%s OR (mtime=%s AND id<%s)) ORDER BY mtime DESC,id DESC LIMIT 25",(material_anchor,material_anchor,99000)),
          'material_search_projection':("SELECT id,doc_key,item_id,item_version FROM material_search_documents FORCE INDEX(idx_material_search_entity_page) WHERE entity_type='character' AND is_deleted=0 AND id>%s ORDER BY id LIMIT 25",(99000,)),
          'sse_shard_scope':("SELECT id,active_count FROM sse_quota_usage WHERE namespace='bench:' AND scope_type='shard' AND scope_key='0' AND is_deleted=0 FOR UPDATE",()),
        }
        with db.connect() as connection,connection.cursor() as cur:
            for label,(sql,args) in queries.items():
                cur.execute('EXPLAIN FORMAT=JSON '+sql,args);report['plans'][label]=json.loads(next(iter(cur.fetchone().values())))
                def run(sql=sql,args=args):cur.execute(sql,args);cur.fetchall()
                report['timings'][label]=timing(run)
                connection.rollback()

        director_samples=[]
        for _ in range(30):
            started=time.perf_counter();claimed=turns.claim();director_samples.append((time.perf_counter()-started)*1000)
            if not claimed:raise RuntimeError('Director claim unexpectedly empty')
            turns.finish(*claimed)
        report['timings']['director_claim']={'samples':len(director_samples),'p50_ms':percentile(director_samples,.5),'p95_ms':percentile(director_samples,.95),'max_ms':round(max(director_samples),3)}

        media_samples=[]
        for _ in range(30):
            started=time.perf_counter();job=media.claim('editing',admission=True);media_samples.append((time.perf_counter()-started)*1000)
            if not job:raise RuntimeError('Media claim unexpectedly empty')
            with db.tx() as cur:
                cur.execute('SELECT * FROM media_jobs WHERE id=%s FOR UPDATE',(job['id'],));row=cur.fetchone()
                from shared import media_queue
                media_queue.finish(cur,row)
                cur.execute("UPDATE media_jobs SET status='completed',phase='done',lease=NULL,lease_until=NULL WHERE id=%s",(job['id'],))
        report['timings']['media_claim']={'samples':len(media_samples),'p50_ms':percentile(media_samples,.5),'p95_ms':percentile(media_samples,.95),'max_ms':round(max(media_samples),3)}

        barrier=Barrier(16)
        def compete(_):barrier.wait(timeout=10);return turns.claim()
        def concurrent_claim():
            with ThreadPoolExecutor(max_workers=16) as pool:
                return [entry for entry in pool.map(compete,range(16)) if entry]
        claimed=evidence.call('director.concurrent_claim',concurrent_claim,
                              lambda rows:dict(result_category='claimed',result_count=len(rows)))
        report['parallel']['director']={'competitors':16,'claimed':len(claimed),'limit':16,'unique':len({entry[0]['id'] for entry in claimed})}
        for conversation,turn in claimed:turns.finish(conversation,turn)

        limiter=sse_limit.Limiter(cluster=200000,owner=10,conversation=10,local=10,ttl=30)
        def reserve():
            reservation=limiter.acquire('f'*32,'e'*32)
            reservation.close()
        report['timings']['sse_acquire']=evidence.call('sse.acquire_release',lambda:timing(reserve,10),
            lambda result:dict(result_category='measured',result_count=result['samples']))
        report['row_counts']={}
        with db.tx() as cur:
            for table in ('turns','media_jobs','media_job_queue','conversation_events','material_items','material_search_documents','sse_connections'):
                cur.execute('SELECT COUNT(*) AS n FROM '+table);report['row_counts'][table]=cur.fetchone()['n']
        def route():
            names = [call['name'] for call in evidence.calls]
            assert names == ['director.concurrent_claim','sse.acquire_release']
            assert set(queries) == set(report['plans'])
            assert all(t['samples']==(10 if label=='sse_acquire' else 30) for label,t in report['timings'].items())
            assert len(report['timings']) == len(queries) + 3
            return dict(matched_count=len(names), expected_count=2)

        def unique():
            actual = report['parallel']['director']
            assert 1 <= actual['claimed'] == actual['unique'] <= actual['limit']
            assert report['row_counts']['sse_connections'] == N
            return dict(matched_count=actual['unique'],expected_count=actual['claimed'])

        def original():
            assert all(report['row_counts'][table] == N for table in
                       ('turns','media_jobs','material_items','material_search_documents'))
            assert report['row_counts']['conversation_events'] == N+2*(30+report['parallel']['director']['claimed'])
            assert not any(row.get('event') == 'priority.cache_update_failed' for row in evidence.collector.observations)
            assert client.ping()
            ids = [turn['id'] for _,turn in claimed]
            with db.connect() as connection,connection.cursor() as cur:
                cur.execute('SELECT DATABASE() AS db')
                assert cur.fetchone()['db'] == name
                cur.execute("SELECT id FROM turns WHERE id IN %s AND status='completed' AND is_deleted=0 LIMIT 16",(ids,))
                assert {row['id'] for row in cur.fetchall()} == set(ids)
            return dict(matched_count=len(ids),expected_count=len(ids))

        evidence.assertion('dedicated_tools_first',route)
        evidence.assertion('no_duplicate_side_effects',unique)
        evidence.assertion('original_identity_preserved',original)
        (OUTPUT/'FINAL_PERFORMANCE.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps({'row_counts':report['row_counts'],'timings':report['timings'],'parallel':report['parallel']},ensure_ascii=False),flush=True)
    finally:
        if created:
            with admin.cursor() as cur:cur.execute('DROP DATABASE IF EXISTS `'+name+'`')
        admin.close()
