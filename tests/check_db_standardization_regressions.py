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
  c.execute("UPDATE conversations SET director_turn_id=%s WHERE id=%s", (tid,cid))
  c.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','running')",(tid,cid,uid,tid))
 materials.publish_item(descriptor(),uid)
 with db.tx() as c:c.execute('SELECT id FROM material_items');item=c.fetchone()['id']
 return uid,cid,tid,lease,item

def save(label,**fields):
 results.append({'case':label,**fields});(B/'regressions-fixed.json').write_text(json.dumps(results,ensure_ascii=False,indent=2));print(label,fields,flush=True)

with fresh():
 from api.main import create,Conversation
 uid=db.ident()
 with db.tx() as c:c.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'fresh-'+uid))
 created=create(Conversation(title='fresh schema'),uid=uid)
 with db.tx() as c:
  c.execute('SELECT library_revision FROM conversations WHERE id=%s',(created['id'],));assert c.fetchone()['library_revision'] is None
 save('DBA-030',fixed=True,fresh_schema_api_create=True)

with fresh():
 uid,cid,tid,lease,item=fixture();original=db.tx;injected=[False];execute=pymysql.cursors.Cursor.execute
 def hooked(cur,sql,args=None):
  if isinstance(sql,str) and sql.startswith('SELECT id,item_id,item_version,active_count,retained_count,is_deleted FROM material_version_usage') and not injected[0]:
   injected[0]=True
   with original() as other:materials.pin_current(other,cid,'turn',tid,item)
  return execute(cur,sql,args)
 indexer=material_indexer.Indexer();assert indexer.acquire()
 try:
  with patch.object(pymysql.cursors.Cursor,'execute',hooked):indexer.reconcile_usage()
 finally:indexer.close()
 with original() as c:
  c.execute('SELECT active_count,retained_count FROM material_version_usage');usage=c.fetchone()
  c.execute('SELECT COUNT(*) n FROM material_task_refs WHERE active=1');actual=c.fetchone()['n']
 assert injected[0] and actual==1 and usage['active_count']==1 and usage['retained_count']==1
 save('DBA-016',fixed=True,actual_active=actual,stored_active=usage['active_count'],stored_retained=usage['retained_count'])

with fresh():
 uid,cid,tid,lease,item=fixture();injected=[False];execute=pymysql.cursors.Cursor.execute
 def hooked(cur,sql,args=None):
  if isinstance(sql,str) and 'MAX(id)' in sql and 'material_release_changes' in sql and not injected[0]:
   injected[0]=True;materials.publish_item(descriptor('Y'),uid)
  return execute(cur,sql,args)
 with patch.object(pymysql.cursors.Cursor,'execute',hooked):target=material_indexer.Indexer().target()
 with db.tx() as c:
  c.execute('SELECT current_revision FROM material_release_state');latest=c.fetchone()['current_revision']
  c.execute('SELECT MAX(id) n FROM material_release_changes WHERE revision<=%s',(target['current_revision'],));boundary=c.fetchone()['n']
 assert injected[0] and latest==2 and target['current_revision']==1 and target['change_id']==boundary
 save('DBA-021',fixed=True,captured_revision=1,concurrent_latest_revision=latest,captured_change_id=target['change_id'],correct_change_boundary=boundary)

with fresh():
 uid,cid,tid,lease,item=fixture()
 with db.tx() as c:materials.pin_current(c,cid,'turn',tid,item)
 materials.publish_item(descriptor('Y'),uid)
 sys.path.insert(0,str(Path('dsh-worker').resolve()));from tools import Tools
 with tempfile.TemporaryDirectory() as folder,patch('shared.library_paths.attach_task_refs'),patch('shared.library_paths.current',return_value=Path(folder)):
  tool=Tools({'id':cid,'lease':lease},{'id':tid},Path(folder))
  result=tool.call('catalog_get',{'type':'character','id':'char_audit'})
 with db.tx() as c:c.execute('SELECT item_version FROM conversation_material_refs WHERE conversation_id=%s',(cid,));version=c.fetchone()['item_version']
 assert version==1 and result['canonical_name']=='X'
 save('DBA-008',fixed=True,bound_version=version,returned_title=result['canonical_name'],expected_title='X')

with fresh():
 uid,cid,tid,lease,item=fixture()
 with tempfile.TemporaryDirectory() as folder:
  root=Path(folder)
  with patch.object(material_cache,'cache_root',return_value=root):
   material_cache.initialize();package=root/'packages'/str(item)/('1-'+'0'*64);package.mkdir(parents=True);(package/'.package.json').write_text('{}')
   with closing(material_cache.connect()) as c:
    with c:c.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(?,1,?,?,1,'ready',0)",(item,'0'*64,str(package)))
   with patch('shared.storage_budget.tree_bytes',side_effect=AssertionError('cache hit must not scan trees')),patch('shared.storage_budget.require_space',side_effect=AssertionError('cache hit needs no new space')):
    result=material_cache.ensure(item,1)
   assert result==package
   save('DBA-018',fixed=True,cached_file_exists=package.is_dir(),scanned_tree=False)

with fresh():
 shared={'kind':'shared','slug':'shared_assets','entity_id':'shared_assets','title':'shared','description':'','tags':[],'readiness':'ready',
  'metadata':{'editing_presets.json':{'presets':[{'preset_id':'CaseKey','name':'A'},{'preset_id':'casekey','name':'B'}]}},
  'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}
 try:materials.publish_item(shared,None,bootstrap=True)
 except materials.MaterialError:pass
 else:raise AssertionError('colliding keys were accepted')
 with db.tx() as c:
  c.execute("SELECT search_document_count FROM material_release_state WHERE scope_key='global'");expected=c.fetchone()['search_document_count']
  c.execute('SELECT COUNT(*) n FROM material_search_documents WHERE is_deleted=0');actual=c.fetchone()['n']
 assert expected==0 and actual==0
 save('DBA-029',fixed=True,expected_documents=expected,actual_documents=actual)
admin.close()
