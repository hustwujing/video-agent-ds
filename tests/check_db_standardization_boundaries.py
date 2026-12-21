"""Real SQL race regressions; creates and drops only its own disposable databases.
Requires MYSQL_ROOT_PASSWORD for the local test server. No model or BOSS calls.
"""
import os,json,pymysql,tempfile,types,sys
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch
from shared import db,materials,material_indexer,material_search,material_cache
ROOT=Path(__file__).resolve().parents[1]
B=Path(os.getenv('XIAOBAI_AUDIT_OUTPUT',str(ROOT/'.data/audit/db-standardization-20261210')));B.mkdir(parents=True,exist_ok=True);results=[]
admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
@contextmanager
def fresh():
 name='xiaobai_claim_check_fault_'+db.ident()[:10]
 with admin.cursor() as c:c.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
 os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],XIAOBAI_LIBRARY_SYNC_ENABLED='1',XIAOBAI_REDIS_URL='')
 try:
  with db.connect(autocommit=True) as conn,conn.cursor() as c:
   for file in ('shared/schema.sql','shared/material_schema.sql'):
    for sql in (ROOT/file).read_text().split(';'):
     if sql.strip():c.execute(sql)
  yield
 finally:
  with admin.cursor() as c:c.execute('DROP DATABASE IF EXISTS `'+name+'`')

def descriptor(title='X'):
 return {'kind':'character','slug':'char_audit','entity_id':'char_audit','title':title,'description':'audit','tags':[], 'readiness':'ready',
         'metadata':{'pack_id':'char_audit','canonical_name':title,'entry_type':'单角色','retrieval':{}},
         'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}

def fixture():
 uid,cid,tid,lease=[db.ident() for _ in range(4)]
 with db.tx() as c:
  c.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'audit-'+uid))
  c.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace,lease,lease_until) VALUES(%s,%s,'fixture',%s,'{}',%s,NOW(6)+INTERVAL 1 HOUR)",(cid,uid,cid,lease))
  c.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','running')",(tid,cid,uid,tid))
 materials.publish_item(descriptor(),uid)
 with db.tx() as c:c.execute('SELECT id FROM material_items');item=c.fetchone()['id']
 return uid,cid,tid,lease,item

def save(label,**fields):
 results.append({'case':label,**fields});(B/'boundaries-fixed.json').write_text(json.dumps(results,ensure_ascii=False,indent=2));print(label,fields,flush=True)

with fresh():
 uid,cid,tid,lease,item=fixture();actual_check=materials.has_active_reference;injected=[False]
 with tempfile.TemporaryDirectory() as folder,patch.object(material_cache,'cache_root',return_value=Path(folder)):
  material_cache.initialize();package=Path(folder)/'packages'/str(item)/('1-'+'0'*64);package.mkdir(parents=True);(package/'.lease').touch();(package/'.package.json').write_text('{}')
  with closing(material_cache.connect()) as c:
   with c:c.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(?,1,?,?,1,'ready',0)",(item,'0'*64,str(package)))
  def race(cur,i,v,**kw):
   value=actual_check(cur,i,v,**kw)
   if not injected[0]:
    injected[0]=True
    with db.tx() as other:materials.pin_current(other,cid,'turn',tid,item)
   return value
  with patch.object(materials,'has_active_reference',side_effect=race):material_cache.cleanup()
  with db.tx() as c:active=actual_check(c,item,1)
  assert active and package.exists()
  save('DBA-017',fixed=True,active_reference_committed=True,package_deleted=False)

with fresh():
 indexer=material_indexer.Indexer();indexer.acquire();alias=['initial']
 base={'current_revision':1,'search_checksum':'0'*16,'search_document_count':0,'change_id':0}
 class EmptyProjection:
  def __len__(self):return 0
  def batches(self,size):return iter(())
  def sample(self,size):return []
  def close(self):pass
 def late_switch(name):
  with db.tx() as c:
   c.execute("UPDATE material_search_index_state SET lease_token='new-owner',lease_until=NOW(6)+INTERVAL 60 SECOND,active_collection='new-leader',schema_version=%s,state='ready' WHERE scope_key='global'",(material_search.SCHEMA_VERSION,))
  alias[0]=name
 # This fault targets SQL lease loss during publication. Keep all remote
 # encoder and vector operations inside the simulated search backend.
 encoder=types.SimpleNamespace(query=lambda query: {})
 with patch.object(indexer,'build_encoder'),patch('shared.catalog_encoder_store.get',return_value=encoder), \
      patch.object(indexer,'snapshot',return_value=(base,EmptyProjection())),patch.object(indexer,'target',return_value=base),patch.object(indexer,'report'), \
      patch.object(material_search,'has_collection',return_value=False),patch.object(material_search,'create_collection'), \
      patch.object(material_search,'flush'),patch.object(material_search,'collection_count',return_value=0), \
      patch.object(material_search,'collection_checksum',return_value=(0,'0'*16)),patch.object(material_search,'switch_alias',side_effect=late_switch):
  try:indexer.full_rebuild()
  except material_indexer.LeaseLost:pass
  else:raise AssertionError('stale SQL token was not rejected')
 with db.tx() as c:c.execute("SELECT active_collection FROM material_search_index_state WHERE scope_key='global'");active=c.fetchone()['active_collection']
 assert active=='new-leader' and alias[0]!=active
 fake=types.SimpleNamespace(hybrid_search=lambda **kw:captured.append(kw) or [])
 captured=[]
 with patch.object(material_search,'client',return_value=fake), patch('shared.catalog_encoder_store.get',return_value=encoder) as lookup:
  material_search.candidates('test',['character'])
  assert lookup.call_args.args[0]==active
 assert captured[0]['collection_name']==active
 save('DBA-020',fixed_for_reads=True,sql_pointer=active,external_alias=alias[0],queried_collection=captured[0]['collection_name'],external_backend_simulated=True,stale_sql_write_rejected=True)
with fresh():
 uid,cid,tid,lease,item=fixture()
 with tempfile.TemporaryDirectory() as folder,patch.object(material_cache,'cache_root',return_value=Path(folder)):
  root=Path(folder);material_cache.initialize();package=root/'packages'/str(item)/('1-'+'0'*64);package.mkdir(parents=True);(package/'.lease').touch();(package/'.package.json').write_text('{}')
  with closing(material_cache.connect()) as c:
   with c:c.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(?,1,?,?,1,'ready',0)",(item,'0'*64,str(package)))
  path,fd=material_cache.lease_package(item,1)
  old_value=material_cache.value
  with patch.object(material_cache,'value',side_effect=lambda k:1 if k=='LIBRARY_CACHE_MAX_BYTES' else old_value(k)):
   material_cache.cleanup();assert package.exists()
   os.close(fd);material_cache.cleanup();assert not package.exists()
  save('cache-reader-fd',passed=True,protected_while_borrowed=True,collected_after_release=True)
admin.close()
