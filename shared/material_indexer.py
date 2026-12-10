"""Lease-fenced MySQL-to-Milvus projection with periodic verified baselines."""

from __future__ import annotations

import logging
import os
import secrets
import socket
from threading import Event

from . import db,material_search,materials,telemetry as obs
from .runtime_config import value

log=logging.getLogger(__name__)


def chunks(values,size):
    for index in range(0,len(values),size):yield values[index:index+size]


class LeaseLost(RuntimeError):pass


class Indexer:
    def __init__(self,stop=None):
        self.stop=stop or Event();self.token=secrets.token_hex(16)
        self.node=f'{socket.gethostname()}:material-indexer:{os.getpid()}:{secrets.token_hex(6)}'

    def report(self,state,error=None,index=None):
        index=index or self.index_state()
        with db.tx() as cur:
            cur.execute('INSERT INTO material_indexer_process_status(node,pid,state,active_collection,applied_revision,lease_until,error,heartbeat_at) '
                        'VALUES(%s,%s,%s,%s,%s,%s,%s,NOW(6)) ON DUPLICATE KEY UPDATE pid=VALUES(pid),state=VALUES(state),'
                        'active_collection=VALUES(active_collection),applied_revision=VALUES(applied_revision),lease_until=VALUES(lease_until),'
                        'error=VALUES(error),heartbeat_at=NOW(6),is_deleted=0,mtime=NOW(6)',
                        (self.node,os.getpid(),state,index.get('active_collection'),index.get('applied_revision',0),index.get('lease_until'),error))

    def close(self):
        try:
            with db.tx() as cur:
                cur.execute('UPDATE material_indexer_process_status SET state=\'stopped\',is_deleted=1,heartbeat_at=NOW(6),mtime=NOW(6) WHERE node=%s',(self.node,))
                cur.execute("UPDATE material_search_index_state SET lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",(self.token,))
        except Exception:pass
        material_search.reset_client()

    def index_state(self,lock=False):
        with db.tx() as cur:
            cur.execute("SELECT * FROM material_search_index_state WHERE scope_key='global' AND is_deleted=0"+(' FOR UPDATE' if lock else ''))
            return cur.fetchone() or {}

    def acquire(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET lease_token=%s,lease_until=NOW(6)+INTERVAL %s SECOND,mtime=NOW(6) "
                        "WHERE scope_key='global' AND is_deleted=0 AND (lease_token=%s OR lease_until IS NULL OR lease_until<=NOW(6))",
                        (self.token,value('LIBRARY_INDEX_LEASE_SECONDS'),self.token))
            if not cur.rowcount:return False
            cur.execute("SELECT * FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s",(self.token,));self.current=cur.fetchone()
            if self.current and self.current['alias_name']!=material_search.alias_name():
                cur.execute("UPDATE material_search_index_state SET alias_name=%s,rebuild_requested=1,mtime=NOW(6) WHERE id=%s",
                            (material_search.alias_name(),self.current['id']));self.current['alias_name']=material_search.alias_name();self.current['rebuild_requested']=1
            return bool(self.current)

    def renew(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)+INTERVAL %s SECOND,mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6)",(value('LIBRARY_INDEX_LEASE_SECONDS'),self.token))
            if not cur.rowcount:raise LeaseLost()
            cur.execute("SELECT * FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s",(self.token,));self.current=cur.fetchone()
        return self.current

    def target(self):
        connection=db.connect()
        try:
            with connection.cursor() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                cur.execute('START TRANSACTION READ ONLY')
                cur.execute("SELECT current_revision,search_document_count,search_checksum FROM material_release_state WHERE scope_key='global' AND is_deleted=0");release=cur.fetchone()
                cur.execute('SELECT COALESCE(MAX(id),0) AS change_id FROM material_release_changes WHERE is_deleted=0');release['change_id']=cur.fetchone()['change_id']
            connection.commit()
            return release
        except BaseException:
            connection.rollback();raise
        finally:connection.close()

    def due(self,column,seconds):
        if column not in {'last_reconcile_at','last_usage_reconcile_at','last_full_rebuild_at'}:raise ValueError('Invalid index schedule column')
        with db.tx() as cur:
            cur.execute('SELECT ('+column+' IS NULL OR '+column+'<=NOW(6)-INTERVAL %s SECOND) AS due FROM material_search_index_state WHERE scope_key=\'global\' AND is_deleted=0',(seconds,))
            row=cur.fetchone();return bool(row and row['due'])

    def snapshot(self):
        """Capture only keys under one repeatable-read DB snapshot; no remote call holds the connection."""
        connection=db.connect()
        try:
            with connection.cursor() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ');cur.execute('START TRANSACTION READ ONLY')
                cur.execute("SELECT current_revision,search_document_count,search_checksum FROM material_release_state WHERE scope_key='global' AND is_deleted=0")
                release=cur.fetchone();cur.execute('SELECT COALESCE(MAX(id),0) AS change_id FROM material_release_changes WHERE is_deleted=0');release['change_id']=cur.fetchone()['change_id']
                rows=[];cursor=0;page=value('LIBRARY_INDEX_BUILD_PAGE_SIZE')
                while True:
                    cur.execute('SELECT id,doc_key,item_id,item_version,doc_hash FROM material_search_documents WHERE is_deleted=0 AND id>%s ORDER BY id LIMIT %s',(cursor,page))
                    batch=cur.fetchall()
                    if not batch:break
                    rows.extend(batch);cursor=batch[-1]['id']
                connection.commit()
        except BaseException:
            connection.rollback();raise
        finally:connection.close()
        if len(rows)!=release['search_document_count'] or materials.xor_checksum(row['doc_hash'] for row in rows)!=release['search_checksum']:
            raise RuntimeError('MySQL material search projection checksum mismatch')
        return release,rows

    def documents_for_projection(self,projection):
        result=[];batch_size=value('LIBRARY_INDEX_BUILD_PAGE_SIZE')
        for batch in chunks(projection,batch_size):
            pairs=list(dict.fromkeys((row['item_id'],row['item_version']) for row in batch));marks=','.join(['(%s,%s)']*len(pairs))
            args=[entry for pair in pairs for entry in pair]
            with db.tx() as cur:
                cur.execute('SELECT item_id,item_version,release_revision,descriptor FROM material_item_versions WHERE (item_id,item_version) IN ('+marks+') AND is_deleted=0',args)
                versions={(row['item_id'],row['item_version']):row for row in cur.fetchall()}
            by_pair={}
            for row in batch:by_pair.setdefault((row['item_id'],row['item_version']),[]).append(row)
            for pair,projected in by_pair.items():
                version=versions.get(pair)
                if not version:raise RuntimeError('Material projection references missing immutable version')
                keys={row['doc_key'] for row in projected};docs=material_search.index_documents(db.decode(version['descriptor']),pair[0],pair[1],version['release_revision'],keys)
                if {doc['doc_key'] for doc in docs}!=keys:raise RuntimeError('Material search document projection differs from immutable version')
                expected={row['doc_key']:row['doc_hash'] for row in projected}
                if any(expected[doc['doc_key']]!=doc['doc_hash'] for doc in docs):raise RuntimeError('Material search document hash mismatch')
                result.extend(docs)
        return result

    def changed(self,after,before):
        result={};change_count=delete_count=0;cursor=after;page=value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')
        while cursor<before:
            with db.tx() as cur:
                cur.execute('SELECT id,item_id,action FROM material_release_changes WHERE is_deleted=0 AND id>%s AND id<=%s ORDER BY id LIMIT %s',(cursor,before,page));rows=cur.fetchall()
            if not rows:break
            for row in rows:
                result[row['item_id']]=row['action'];change_count+=1;delete_count+=int(row['action']=='delete')
            cursor=rows[-1]['id'];self.renew()
        return result,change_count,delete_count

    def current_projection(self,item_ids):
        projection=[]
        for batch in chunks(list(item_ids),value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')):
            marks=','.join(['%s']*len(batch))
            with db.tx() as cur:
                cur.execute('SELECT doc_key,item_id,item_version,doc_hash FROM material_search_documents WHERE is_deleted=0 AND item_id IN ('+marks+') ORDER BY id',batch)
                projection.extend(cur.fetchall())
        return projection

    def replace_items(self,collection,item_ids):
        for batch in chunks(list(item_ids),value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')):
            material_search.delete_items(collection,batch);projection=self.current_projection(batch)
            documents=self.documents_for_projection(projection) if projection else []
            for document_batch in chunks(documents,value('LIBRARY_INDEX_WRITE_BATCH_SIZE')):material_search.upsert(collection,document_batch)
            self.renew()

    def apply_to(self,collection,after,target):
        changes,count,deletes=self.changed(after,target['change_id'])
        if changes:self.replace_items(collection,changes)
        material_search.flush(collection)
        return count,deletes

    def apply_active(self):
        state=self.renew();collection=state.get('active_collection')
        if not collection:return False
        target=self.target()
        if target['change_id']<=state['applied_change_id']:
            if state['applied_revision']<target['current_revision']:
                with db.tx() as cur:cur.execute("UPDATE material_search_index_state SET applied_revision=%s,document_count=%s,checksum=%s,state='ready',error=NULL,ready_at=NOW(6),mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",
                                                  (target['current_revision'],target['search_document_count'],target['search_checksum'],self.token))
            return False
        count,deletes=self.apply_to(collection,state['applied_change_id'],target)
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET applied_revision=%s,applied_change_id=%s,document_count=%s,checksum=%s,"
                        "changes_since_rebuild=changes_since_rebuild+%s,deletes_since_rebuild=deletes_since_rebuild+%s,state='ready',error=NULL,ready_at=NOW(6),mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6)",
                        (target['current_revision'],target['change_id'],target['search_document_count'],target['search_checksum'],count,deletes,self.token))
            if not cur.rowcount:raise LeaseLost()
        return True

    def should_rebuild(self,state):
        if not state.get('active_collection') or state['schema_version']!=material_search.SCHEMA_VERSION or state['analyzer_version']!=material_search.ANALYZER_VERSION:return True
        if state['rebuild_requested']:return True
        if self.due('last_full_rebuild_at',value('LIBRARY_INDEX_FULL_REBUILD_SECONDS')):return True
        if state['changes_since_rebuild']>=value('LIBRARY_INDEX_REBUILD_CHANGE_LIMIT'):return True
        return bool(state['changes_since_rebuild'] and state['deletes_since_rebuild']/state['changes_since_rebuild']>=value('LIBRARY_INDEX_REBUILD_DELETE_RATIO'))

    def start_build(self,name,base):
        with db.tx() as cur:
            cur.execute('INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,base_revision,applied_revision,document_count,checksum,state) '
                        "VALUES(%s,%s,%s,%s,0,0,'0000000000000000','building') ON DUPLICATE KEY UPDATE schema_version=VALUES(schema_version),analyzer_version=VALUES(analyzer_version),"
                        "base_revision=VALUES(base_revision),applied_revision=0,document_count=0,checksum='0000000000000000',state='building',error=NULL,ready_at=NULL,retired_at=NULL,is_deleted=0,mtime=NOW(6)",
                        (name,material_search.SCHEMA_VERSION,material_search.ANALYZER_VERSION,base['current_revision']))
            cur.execute("UPDATE material_search_index_state SET state='building',error=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",(self.token,))

    def full_rebuild(self):
        base,projection=self.snapshot();name=f'xiaobai_materials_s{material_search.SCHEMA_VERSION}_r{base["current_revision"]}_{base["search_checksum"]}'
        if name==self.current.get('active_collection'):name+='_'+self.token[:8]
        self.start_build(name,base);self.report('building',index={**self.renew(),'active_collection':name})
        if material_search.has_collection(name):
            material_search.drop_collection(name)
        material_search.create_collection(name)
        inserted=0
        for projected_batch in chunks(projection,value('LIBRARY_INDEX_BUILD_PAGE_SIZE')):
            documents=self.documents_for_projection(projected_batch);inserted+=len(documents)
            for batch in chunks(documents,value('LIBRARY_INDEX_WRITE_BATCH_SIZE')):material_search.insert(name,batch)
            # Keep the old alias current while the candidate baseline is built.
            if self.current.get('active_collection'):self.apply_active()
            self.renew()
        material_search.flush(name)
        if inserted!=len(projection) or material_search.collection_count(name)!=inserted:raise RuntimeError('Milvus baseline document count mismatch')
        target=base
        for _ in range(value('LIBRARY_INDEX_CATCHUP_PASSES')):
            latest=self.target()
            if latest['change_id']<=target['change_id']:break
            self.apply_to(name,target['change_id'],latest);target=latest
        else:raise RuntimeError('Milvus baseline could not catch up with continuous writes')
        verified_count,verified_checksum=material_search.collection_checksum(name)
        if (verified_count,verified_checksum)!=(target['search_document_count'],target['search_checksum']):raise RuntimeError('Milvus caught-up count/checksum mismatch')
        sample=[row['doc_key'] for row in projection[:min(len(projection),value('LIBRARY_INDEX_VERIFY_SAMPLES'))]]
        if sample and len(material_search.get_documents(name,sample))!=len(sample):raise RuntimeError('Milvus baseline sample verification failed')
        previous=self.current.get('active_collection');material_search.switch_alias(name)
        with db.tx() as cur:
            if previous and previous!=name:cur.execute("UPDATE material_search_index_builds SET state='retired',retired_at=NOW(6),mtime=NOW(6) WHERE collection_name=%s AND state='ready'",(previous,))
            cur.execute("UPDATE material_search_index_builds SET applied_revision=%s,document_count=%s,checksum=%s,state='ready',error=NULL,ready_at=NOW(6),mtime=NOW(6) WHERE collection_name=%s",
                        (target['current_revision'],target['search_document_count'],target['search_checksum'],name))
            cur.execute("UPDATE material_search_index_state SET active_collection=%s,schema_version=%s,analyzer_version=%s,base_revision=%s,applied_revision=%s,"
                        "base_change_id=%s,applied_change_id=%s,document_count=%s,checksum=%s,changes_since_rebuild=0,deletes_since_rebuild=0,state='ready',"
                        "rebuild_requested=0,error=NULL,last_reconcile_at=NOW(6),last_full_rebuild_at=NOW(6),ready_at=NOW(6),mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6)",
                        (name,material_search.SCHEMA_VERSION,material_search.ANALYZER_VERSION,base['current_revision'],target['current_revision'],
                         base['change_id'],target['change_id'],target['search_document_count'],target['search_checksum'],self.token))
            if not cur.rowcount:raise LeaseLost()
        self.current=self.renew();obs.event('material.index.rebuilt',collection=name,base_revision=base['current_revision'],applied_revision=target['current_revision'],documents=target['search_document_count'])

    def reconcile(self,state):
        if not state.get('active_collection'):return False
        count,checksum=material_search.collection_checksum(state['active_collection'])
        valid=count==state['document_count'] and checksum==state['checksum']
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET last_reconcile_at=NOW(6),rebuild_requested=%s,error=%s,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",
                        (0 if valid else 1,None if valid else 'Milvus count/checksum differs from MySQL projection',self.token))
        obs.event('material.index.reconciled',collection=state['active_collection'],documents=count,valid=valid)
        return valid

    def cleanup(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_indexer_process_status SET is_deleted=1,mtime=NOW(6) WHERE is_deleted=0 AND heartbeat_at<NOW(6)-INTERVAL %s SECOND ORDER BY heartbeat_at,id LIMIT %s",
                        (value('LIBRARY_INDEX_PROCESS_STALE_SECONDS')*10,value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')))
        with db.tx() as cur:
            cur.execute("SELECT collection_name FROM material_search_index_builds WHERE state='retired' AND is_deleted=0 AND retired_at<NOW(6)-INTERVAL %s SECOND ORDER BY retired_at DESC,id DESC",
                        (value('LIBRARY_INDEX_OLD_COLLECTION_GRACE_SECONDS'),));rows=cur.fetchall()
        keep=value('LIBRARY_INDEX_OLD_COLLECTION_LIMIT')
        for row in rows[keep:]:
            if material_search.has_collection(row['collection_name']):material_search.drop_collection(row['collection_name'])
            with db.tx() as cur:cur.execute("UPDATE material_search_index_builds SET is_deleted=1,mtime=NOW(6) WHERE collection_name=%s AND state='retired'",(row['collection_name'],))

    def reconcile_usage(self):
        active={};retained={};page=value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')
        for table,target,where in (('material_task_refs',active,"active=1 AND is_deleted=0"),
                                   ('conversation_material_refs',retained,'is_deleted=0')):
            cursor=0
            while True:
                with db.tx() as cur:
                    cur.execute('SELECT id,item_id,item_version FROM '+table+' WHERE id>%s AND '+where+' ORDER BY id LIMIT %s',(cursor,page));rows=cur.fetchall()
                if not rows:break
                for row in rows:
                    key=(row['item_id'],row['item_version']);target[key]=target.get(key,0)+1
                cursor=rows[-1]['id']
        cursor=0;repairs=[]
        while True:
            with db.tx() as cur:
                cur.execute('SELECT id,item_id,item_version,active_count,retained_count FROM material_version_usage WHERE id>%s AND is_deleted=0 ORDER BY id LIMIT %s',(cursor,page));rows=cur.fetchall()
            if not rows:break
            for row in rows:
                key=(row['item_id'],row['item_version']);wanted=(active.get(key,0),retained.get(key,0))
                if wanted!=(row['active_count'],row['retained_count']):repairs.append((*wanted,row['id']))
            if repairs:
                # The paged scan only discovers candidates. Recount under the
                # same per-version mutex used by pin/release increments, so a
                # concurrent business write cannot be overwritten by an old scan.
                for _,_,ident in repairs:
                    with db.tx() as cur:
                        cur.execute('SELECT item_id,item_version FROM material_version_usage WHERE id=%s AND is_deleted=0 FOR UPDATE',(ident,))
                        version=cur.fetchone()
                        if not version:continue
                        pair=(version['item_id'],version['item_version'])
                        cur.execute('SELECT COUNT(*) AS n FROM material_task_refs WHERE item_id=%s AND item_version=%s AND active=1 AND is_deleted=0',pair)
                        current_active=cur.fetchone()['n']
                        cur.execute('SELECT COUNT(*) AS n FROM conversation_material_refs WHERE item_id=%s AND item_version=%s AND is_deleted=0',pair)
                        current_retained=cur.fetchone()['n']
                        cur.execute('UPDATE material_version_usage SET active_count=%s,retained_count=%s,mtime=NOW(6) WHERE id=%s',
                                    (current_active,current_retained,ident))
                repairs=[]
            cursor=rows[-1]['id']
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET last_usage_reconcile_at=NOW(6),mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",(self.token,))
        obs.event('material.usage.reconciled',active_refs=sum(active.values()),retained_refs=sum(retained.values()))

    def cycle(self):
        state=self.renew()
        if self.should_rebuild(state):self.full_rebuild();state=self.renew()
        else:self.apply_active();state=self.renew()
        due=self.due('last_reconcile_at',value('LIBRARY_INDEX_RECONCILE_SECONDS'))
        if due and not self.reconcile(state):self.full_rebuild()
        state=self.renew();usage_due=self.due('last_usage_reconcile_at',value('LIBRARY_USAGE_RECONCILE_SECONDS'))
        if usage_due:self.reconcile_usage()
        self.cleanup();self.report('leader',index=self.renew())

    def fail(self,error):
        message=(type(error).__name__+': '+str(error))[:1000]
        try:
            with db.tx() as cur:
                cur.execute("UPDATE material_search_index_state SET state='error',error=%s,lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",(message,self.token))
            self.report('error',message)
        except Exception:pass
        material_search.reset_client();obs.event('material.index.failed',level=logging.WARNING,error_type=type(error).__name__)

    def run(self):
        self.report('starting')
        try:
            while not self.stop.is_set():
                try:
                    if not self.acquire():self.report('standby');self.stop.wait(value('LIBRARY_INDEX_POLL_SECONDS'));continue
                    self.cycle();self.stop.wait(value('LIBRARY_INDEX_POLL_SECONDS'))
                except LeaseLost:self.report('standby');self.stop.wait(value('LIBRARY_INDEX_POLL_SECONDS'))
                except Exception as error:
                    log.exception('Material index cycle failed');self.fail(error);self.stop.wait(value('LIBRARY_INDEX_ERROR_RETRY_SECONDS'))
        finally:self.close()
