"""Lease-fenced MySQL-to-Milvus projection with periodic verified baselines."""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
import tempfile
from threading import Event

from . import db,material_search,materials,telemetry as obs
from .runtime_config import value
from .settings import DATA

log=logging.getLogger(__name__)


def chunks(values,size):
    for index in range(0,len(values),size):yield values[index:index+size]


class LeaseLost(RuntimeError):pass


class Projection:
    def __init__(self,path,count):self.path,self.count=path,count
    def __len__(self):return self.count
    def batches(self,size):
        connection=sqlite3.connect(self.path);connection.row_factory=sqlite3.Row;after=0
        try:
            while True:
                rows=connection.execute('SELECT id,doc_key,item_id,item_version,doc_hash FROM documents WHERE id>? ORDER BY id LIMIT ?',(after,size)).fetchall()
                if not rows:break
                batch=[dict(row) for row in rows];after=batch[-1]['id'];yield batch
        finally:connection.close()
    def sample(self,size):
        connection=sqlite3.connect(self.path);connection.row_factory=sqlite3.Row
        try:return [row['doc_key'] for row in connection.execute('SELECT doc_key FROM documents ORDER BY id LIMIT ?',(size,))]
        finally:connection.close()
    def close(self):
        try:os.unlink(self.path)
        except FileNotFoundError:pass


class Indexer:
    def __init__(self,stop=None):
        self.stop=stop or Event();self.token=secrets.token_hex(16)
        self.node=secrets.token_hex(16)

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
                cur.execute("UPDATE material_search_index_state SET lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND is_deleted=0",(self.token,))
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
            cur.execute("SELECT * FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(self.token,));self.current=cur.fetchone()
            if self.current and self.current['alias_name']!=material_search.alias_name():
                cur.execute("UPDATE material_search_index_state SET alias_name=%s,rebuild_requested=1,mtime=NOW(6) WHERE id=%s",
                            (material_search.alias_name(),self.current['id']));self.current['alias_name']=material_search.alias_name();self.current['rebuild_requested']=1
            return bool(self.current)

    def renew(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)+INTERVAL %s SECOND,mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(value('LIBRARY_INDEX_LEASE_SECONDS'),self.token))
            if not cur.rowcount:raise LeaseLost()
            cur.execute("SELECT * FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(self.token,));self.current=cur.fetchone()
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
                handle=tempfile.NamedTemporaryFile(prefix='material-index-',suffix='.sqlite',dir=DATA/'tmp',delete=False);path=handle.name;handle.close()
                staging=sqlite3.connect(path);staging.execute('CREATE TABLE documents(id INTEGER PRIMARY KEY,doc_key TEXT NOT NULL,item_id INTEGER NOT NULL,item_version INTEGER NOT NULL,doc_hash TEXT NOT NULL)')
                cursor=0;page=value('LIBRARY_INDEX_BUILD_PAGE_SIZE');count=0;checksum=0
                while True:
                    cur.execute('SELECT id,doc_key,item_id,item_version,doc_hash FROM material_search_documents FORCE INDEX(idx_material_search_active_page) WHERE is_deleted=0 AND id>%s ORDER BY id LIMIT %s',(cursor,page))
                    batch=cur.fetchall()
                    if not batch:break
                    staging.executemany('INSERT INTO documents(id,doc_key,item_id,item_version,doc_hash) VALUES(?,?,?,?,?)',[(row['id'],row['doc_key'],row['item_id'],row['item_version'],row['doc_hash']) for row in batch])
                    for row in batch:checksum^=int(row['doc_hash'][:16],16)
                    count+=len(batch);cursor=batch[-1]['id']
                staging.commit();staging.close()
                connection.commit()
        except BaseException:
            connection.rollback()
            if 'path' in locals():
                try:os.unlink(path)
                except FileNotFoundError:pass
            raise
        finally:connection.close()
        if count!=release['search_document_count'] or f'{checksum:016x}'!=release['search_checksum']:
            os.unlink(path)
            raise RuntimeError('MySQL material search projection checksum mismatch')
        return release,Projection(path,count)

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

    def apply_active(self):
        state=self.renew()
        target=self.target()
        if target['change_id']<=state['applied_change_id'] and target['current_revision']<=state['applied_revision']:return False
        # Published collections are immutable. A delayed RPC from a former
        # leader can only touch its unique, unpublished candidate.
        self.full_rebuild()
        return True

    def should_rebuild(self,state):
        if not state.get('active_collection') or state['schema_version']!=material_search.SCHEMA_VERSION or state['analyzer_version']!=material_search.ANALYZER_VERSION:return True
        if state['rebuild_requested']:return True
        if self.due('last_full_rebuild_at',value('LIBRARY_INDEX_FULL_REBUILD_SECONDS')):return True
        return False

    def start_build(self,name,base):
        self.renew()
        with db.tx() as cur:
            cur.execute('INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,base_revision,applied_revision,document_count,checksum,state) '
                        "VALUES(%s,%s,%s,%s,0,0,'0000000000000000','building') ON DUPLICATE KEY UPDATE schema_version=VALUES(schema_version),analyzer_version=VALUES(analyzer_version),"
                        "base_revision=VALUES(base_revision),applied_revision=0,document_count=0,checksum='0000000000000000',state='building',error=NULL,ready_at=NULL,retired_at=NULL,is_deleted=0,mtime=NOW(6)",
                        (name,material_search.SCHEMA_VERSION,material_search.ANALYZER_VERSION,base['current_revision']))
            cur.execute("UPDATE material_search_index_state SET state='building',error=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(self.token,))
            if not cur.rowcount:raise LeaseLost()

    def full_rebuild(self):
        base,projection=self.snapshot();name=f'xiaobai_materials_s{material_search.SCHEMA_VERSION}_r{base["current_revision"]}_{secrets.token_hex(12)}'
        try:
            self.start_build(name,base);self.report('building',index={**self.renew(),'active_collection':name})
            material_search.create_collection(name)
            inserted=0
            for projected_batch in projection.batches(value('LIBRARY_INDEX_BUILD_PAGE_SIZE')):
                documents=self.documents_for_projection(projected_batch);inserted+=len(documents)
                for batch in chunks(documents,value('LIBRARY_INDEX_WRITE_BATCH_SIZE')):material_search.insert(name,batch)
                self.renew()
            material_search.flush(name);self.renew()
            if inserted!=len(projection) or material_search.collection_count(name)!=inserted:raise RuntimeError('Milvus baseline document count mismatch')
        # Publish this consistent SQL snapshot. Later releases build a separate
        # candidate next cycle; continuous uploads cannot starve publication.
            target=base
            verified_count,verified_checksum=material_search.collection_checksum(name)
            if (verified_count,verified_checksum)!=(target['search_document_count'],target['search_checksum']):raise RuntimeError('Milvus caught-up count/checksum mismatch')
            sample=projection.sample(min(len(projection),value('LIBRARY_INDEX_VERIFY_SAMPLES')))
            if sample and len(material_search.get_documents(name,sample))!=len(sample):raise RuntimeError('Milvus baseline sample verification failed')
            self.renew();previous=self.current.get('active_collection');material_search.switch_alias(name);self.renew()
            with db.tx() as cur:
                if previous and previous!=name:cur.execute("UPDATE material_search_index_builds SET state='retired',retired_at=NOW(6),mtime=NOW(6) WHERE collection_name=%s AND state='ready' AND is_deleted=0",(previous,))
                cur.execute("UPDATE material_search_index_builds SET applied_revision=%s,document_count=%s,checksum=%s,state='ready',error=NULL,ready_at=NOW(6),mtime=NOW(6) WHERE collection_name=%s AND is_deleted=0",
                        (target['current_revision'],target['search_document_count'],target['search_checksum'],name))
                cur.execute("UPDATE material_search_index_state SET active_collection=%s,schema_version=%s,analyzer_version=%s,base_revision=%s,applied_revision=%s,"
                        "base_change_id=%s,applied_change_id=%s,document_count=%s,checksum=%s,changes_since_rebuild=0,deletes_since_rebuild=0,state='ready',"
                        "rebuild_requested=0,error=NULL,last_reconcile_at=NOW(6),last_full_rebuild_at=NOW(6),ready_at=NOW(6),mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",
                        (name,material_search.SCHEMA_VERSION,material_search.ANALYZER_VERSION,base['current_revision'],target['current_revision'],
                         base['change_id'],target['change_id'],target['search_document_count'],target['search_checksum'],self.token))
                if not cur.rowcount:raise LeaseLost()
            self.current=self.renew();obs.event('material.index.rebuilt',collection=name,base_revision=base['current_revision'],applied_revision=target['current_revision'],documents=target['search_document_count'])
        finally:projection.close()

    def reconcile(self,state):
        if not state.get('active_collection'):return False
        count,checksum=material_search.collection_checksum(state['active_collection'])
        valid=count==state['document_count'] and checksum==state['checksum']
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET state=%s,last_reconcile_at=NOW(6),rebuild_requested=%s,error=%s,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",
                        ('ready' if valid else state['state'],0 if valid else 1,None if valid else 'Milvus count/checksum differs from MySQL projection',self.token))
        obs.event('material.index.reconciled',collection=state['active_collection'],documents=count,valid=valid)
        return valid

    @staticmethod
    def housekeeping(name,operation):
        """Keep unrelated bounded cleanup failures from poisoning a valid index."""
        try:return operation()
        except Exception as error:
            log.warning('Material housekeeping failed: %s',name,exc_info=True)
            obs.event('material.housekeeping.failed',level=logging.WARNING,operation=name,error_type=type(error).__name__)
            return None

    def cleanup(self):
        from .accounts import cleanup_sessions
        from .conversation_deletion import process_one as process_conversation_deletion
        self.housekeeping('session_cleanup',cleanup_sessions)
        self.housekeeping('conversation_deletion',process_conversation_deletion)
        with db.tx() as cur:
            cur.execute("UPDATE material_indexer_process_status SET is_deleted=1,mtime=NOW(6) WHERE is_deleted=0 AND heartbeat_at<NOW(6)-INTERVAL %s SECOND ORDER BY heartbeat_at,id LIMIT %s",
                        (value('LIBRARY_INDEX_PROCESS_STALE_SECONDS')*10,value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')))
        with db.tx() as cur:
            keep=value('LIBRARY_INDEX_OLD_COLLECTION_LIMIT')
            cur.execute("SELECT collection_name FROM material_search_index_builds FORCE INDEX(idx_material_build_retired) WHERE state='retired' AND is_deleted=0 AND retired_at<NOW(6)-INTERVAL %s SECOND "
                        "ORDER BY retired_at DESC,id DESC LIMIT %s",
                        (value('LIBRARY_INDEX_OLD_COLLECTION_GRACE_SECONDS'),keep+value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')));rows=cur.fetchall()
        for row in rows[keep:]:
            if material_search.has_collection(row['collection_name']):material_search.drop_collection(row['collection_name'])
            with db.tx() as cur:cur.execute("UPDATE material_search_index_builds SET is_deleted=1,mtime=NOW(6) WHERE collection_name=%s AND state='retired'",(row['collection_name'],))

    def reconcile_usage(self):
        from .admission import audit
        audit()
        budget=min(128,value('LIBRARY_USAGE_REPAIR_BATCH_SIZE'))
        state=self.renew();cursor=state.get('usage_reconcile_cursor') or 0
        # Online checks are read-only and bounded. Exact totals and repairs need
        # maintenance exclusion; an old audit must never overwrite new refs.
        with db.tx() as cur:
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            cur.execute('SELECT id,item_id,item_version,active_count,retained_count,is_deleted FROM material_version_usage FORCE INDEX(PRIMARY) WHERE id>%s ORDER BY id LIMIT %s',(cursor,budget))
            rows=cur.fetchall();live=[row for row in rows if not row['is_deleted']]
            active=set();retained=set()
            if live:
                for table,index,condition,target in (
                    ('material_task_refs','idx_material_task_active','active=1 AND is_deleted=0',active),
                    ('conversation_material_refs','idx_conversation_material_item','is_deleted=0',retained),
                ):
                    probe='(SELECT item_id,item_version FROM '+table+' FORCE INDEX('+index+') WHERE item_id=%s AND item_version=%s AND '+condition+' ORDER BY id LIMIT 1)'
                    cur.execute(' UNION ALL '.join([probe]*len(live)),[part for row in live for part in (row['item_id'],row['item_version'])])
                    target.update((ref['item_id'],ref['item_version']) for ref in cur.fetchall())
            issues=[row['id'] for row in live if row['active_count']<0 or row['retained_count']<0 or
                    bool(row['active_count'])!=((row['item_id'],row['item_version']) in active) or
                    bool(row['retained_count'])!=((row['item_id'],row['item_version']) in retained)]
        completed=len(rows)<budget
        next_cursor=0 if completed else rows[-1]['id']
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET usage_reconcile_cursor=%s,last_usage_reconcile_at=IF(%s,NOW(6),last_usage_reconcile_at),mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(next_cursor,completed,self.token))
            if not cur.rowcount:raise LeaseLost()
        obs.event('material.usage.invariants_checked',rows=len(rows),issues=len(issues),sample_ids=issues[:10],
                  exact_counts_verified=False,repaired=0,completed=completed,next_cursor=next_cursor)
        if issues:
            obs.event('material.usage.audit_required',level=logging.ERROR,issues=len(issues),sample_ids=issues[:10],
                      action='offline_exact_audit_required')

    def cycle(self):
        state=self.renew()
        if self.should_rebuild(state):self.full_rebuild();state=self.renew()
        else:self.apply_active();state=self.renew()
        due=state.get('state')=='error' or self.due('last_reconcile_at',value('LIBRARY_INDEX_RECONCILE_SECONDS'))
        if due and not self.reconcile(state):self.full_rebuild()
        state=self.renew();usage_due=self.due('last_usage_reconcile_at',value('LIBRARY_USAGE_RECONCILE_SECONDS'))
        if usage_due:self.reconcile_usage()
        self.cleanup();self.report('leader',index=self.renew())

    def fail(self,error):
        message=(type(error).__name__+': '+str(error))[:1000]
        try:
            with db.tx() as cur:
                cur.execute("UPDATE material_search_index_state SET state='error',error=%s,lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(message,self.token))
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
