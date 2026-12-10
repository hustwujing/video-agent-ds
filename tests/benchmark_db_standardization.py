"""100k disposable-MySQL scheduling benchmark; no model calls or service data writes."""
import os,time,json,math,statistics,threading,pymysql
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from shared import db,turns,admission
ROOT=Path(__file__).resolve().parents[1]
B=Path(os.getenv('XIAOBAI_AUDIT_OUTPUT',str(ROOT/'.data/audit/db-standardization-20261210')));B.mkdir(parents=True,exist_ok=True);N=100000;M=10000
name='xiaobai_claim_check_perf_'+db.ident()[:10]
admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
def pct(values,p):return round(sorted(values)[min(len(values)-1,math.ceil(len(values)*p)-1)],3)
created_database=False
report={'fixture_rows':N,'material_rows':M,'plans':{},'timings':{}}
try:
 with admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
 created_database=True
 os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],XIAOBAI_LIBRARY_SYNC_ENABLED='0',XIAOBAI_REDIS_URL='',XIAOBAI_DSH_WORKER_COUNT='1',XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY='3',XIAOBAI_DIRECTOR_OWNER_CONCURRENCY='2')
 with db.connect(autocommit=True) as conn,conn.cursor() as c:
  for file in ('shared/schema.sql','shared/material_schema.sql'):
   for q in (ROOT/file).read_text().split(';'):
    if q.strip():c.execute(q)
 start=time.perf_counter()
 for first in range(0,N,1000):
  accounts=[];conversations=[];messages=[];queues=[]
  for i in range(first,min(N,first+1000)):
   uid=f'{i//10+1:032x}';cid=f'{i+1000000:032x}';tid=f'{i+2000000:032x}'
   if i%10==0:accounts.append((uid,'bench-'+uid))
   conversations.append((cid,uid,cid));messages.append((tid,cid,uid,tid));queues.append((cid,uid,tid,i+1))
  with db.tx() as c:
   c.executemany("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",accounts)
   c.executemany("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'bench',%s)",conversations)
   c.executemany("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload) VALUES(%s,%s,%s,%s,'user','{}')",messages)
   c.executemany("INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,deadline) VALUES(%s,%s,%s,%s,NOW(6)+INTERVAL 15 MINUTE)",queues)
   c.executemany('INSERT INTO director_owner_queue(owner_id,ready_count,eligible) VALUES(%s,10,1)',[(r[0],) for r in accounts])
 print('loaded director fixture',round(time.perf_counter()-start,2),'seconds',flush=True)
 report['load_seconds']=round(time.perf_counter()-start,3)
 for first in range(0,M,1000):
  values=[(f'{i+3000000:032x}','c'+str(i),'c'+str(i),'Title '+str(i)) for i in range(first,min(M,first+1000))]
  with db.tx() as c:
   c.executemany("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) VALUES(%s,'character',%s,%s,%s,'','[]','ready','{}','{}','[]',0,0,1)",values)
 report['timings']['claim_ms']=[]
 for i in range(120):
  t=time.perf_counter();claimed=turns.claim();report['timings']['claim_ms'].append((time.perf_counter()-t)*1000)
  assert claimed is not None;turns.finish(*claimed)
 print('claim benchmark completed',flush=True)
 barrier=threading.Barrier(16)
 def compete(_):barrier.wait(timeout=10);return turns.claim()
 with ThreadPoolExecutor(max_workers=16) as pool:claimed=[x for x in pool.map(compete,range(16)) if x]
 assert len(claimed)==3 and len({x[0]['id'] for x in claimed})==3
 report['parallel_claims']={'competitors':16,'claimed':3,'limit':3}
 for row,turn in claimed:turns.finish(row,turn)
 uid=f'{1:032x}';cid=f'{1001000:032x}'
 queries={
 'director_owner_ready':("SELECT * FROM director_owner_queue FORCE INDEX(idx_director_owner_ready) WHERE eligible=1 AND ready_count>0 AND running_count<%s AND is_deleted=0 ORDER BY last_started,id LIMIT 1",(2,)),
 'director_owner_head':("SELECT * FROM director_conversation_queue FORCE INDEX(idx_director_owner_head) WHERE owner_id=%s AND state='ready' AND is_deleted=0 ORDER BY head_sequence_id,id LIMIT 1",(uid,)),
 'director_deadline':("SELECT id,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_ready_deadline) WHERE state='ready' AND is_deleted=0 AND deadline IS NOT NULL AND deadline<=NOW(6) ORDER BY deadline,id LIMIT 1",()),
 'director_expired_lease':("SELECT id,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_running_lease) WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1",()),
 'director_active_owner_leases':("SELECT COUNT(*) n FROM conversations FORCE INDEX(ix_conversation_lease_owner) WHERE owner_id=%s AND is_deleted=0 AND lease_until>NOW(6)",(uid,)),
 'dialogue_admission_aggregate':("SELECT COUNT(*) total,COALESCE(SUM(j.owner_id=%s),0) personal,MAX(IF(j.status='queued',TIMESTAMPDIFF(SECOND,j.created_at,NOW(6)),0)) oldest FROM turns j FORCE INDEX(ix_turn_queue) WHERE j.is_deleted=0 AND j.status IN ('queued','running') AND j.source IN ('user','studio','copy','approval')",(uid,)),
 'material_listing':("SELECT id,item_key,title FROM material_items WHERE is_deleted=0 AND kind=%s AND readiness=%s ORDER BY mtime DESC,id DESC LIMIT %s OFFSET %s",('character','ready',25,0)),
 'material_exact_version':("SELECT descriptor FROM material_item_versions WHERE item_id=%s AND item_version=%s AND is_deleted=0",(1,1)),
 'material_files_page':("SELECT path,size_bytes FROM material_item_files WHERE item_id=%s AND item_version=%s AND is_deleted=0 ORDER BY file_seq,id LIMIT %s OFFSET %s",(1,1,25,0)),
 'history_window':("SELECT seq,kind,payload,turn_id FROM conversation_events WHERE conversation_id=%s AND is_deleted=0 AND seq>%s ORDER BY seq LIMIT %s",(cid,0,200)),
 'media_last24_report':("SELECT kind,started_at,finished_at FROM media_jobs WHERE finished_at>NOW(6)-INTERVAL 24 HOUR AND is_deleted=0 AND started_at IS NOT NULL",()),
 }
 with db.connect() as conn,conn.cursor() as c:
  for label,(sql,args) in queries.items():
   c.execute('EXPLAIN FORMAT=JSON '+sql,args);report['plans'][label]=json.loads(next(iter(c.fetchone().values())))
   times=[]
   for _ in range(15):
    t=time.perf_counter();c.execute(sql,args);c.fetchall();times.append((time.perf_counter()-t)*1000)
   report['timings'][label]={'p50_ms':pct(times,.5),'p95_ms':pct(times,.95),'max_ms':round(max(times),3)}
 samples=[]
 with __import__('unittest.mock',fromlist=['patch']).patch.dict(os.environ,{'XIAOBAI_QUEUE_DIALOGUE_LIMIT':'100000','XIAOBAI_QUEUE_OWNER_LIMIT':'100','XIAOBAI_QUEUE_MAX_WAIT_SECONDS':'86400'}):
  for _ in range(30):
   t=time.perf_counter()
   with db.tx() as c:admission.check(c,'dialogue',uid)
   samples.append((time.perf_counter()-t)*1000)
 report['timings']['dialogue_admission_projected']={'samples':len(samples),'p50_ms':pct(samples,.5),'p95_ms':pct(samples,.95),'max_ms':round(max(samples),3)}
 claim=report['timings'].pop('claim_ms');report['timings']['claim']={'samples':len(claim),'p50_ms':pct(claim,.5),'p95_ms':pct(claim,.95),'max_ms':round(max(claim),3)}
 (B/'performance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
 print(json.dumps({'claim':report['timings']['claim'],'admission_before':report['timings']['dialogue_admission_aggregate'],'admission_after':report['timings']['dialogue_admission_projected'],'parallel':report['parallel_claims']},ensure_ascii=False),flush=True)
finally:
 if created_database:
  with admin.cursor() as c:c.execute('DROP DATABASE IF EXISTS `'+name+'`')
 admin.close()
