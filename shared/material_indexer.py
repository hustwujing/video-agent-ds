"""Lease-fenced MySQL-to-Milvus projection with periodic verified baselines."""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import tempfile
import time
import sys
from pathlib import Path
from threading import Event

from . import db,material_search,materials,telemetry as obs
from .runtime_config import value
from .settings import DATA
from .error_diagnostics import boundary_detail, boundary_error, exception_details, report as diagnostic_event

# Only fixed local invariant failures may contribute text to the status row.
INDEX_CHECKS = frozenset({
    'Active collection marked retired',
    'Active collection marked unloaded',
    'Invalid index schedule column',
    'Material change references missing item identity',
    'Material descriptor exceeds index memory budget',
    'Material encoder build deadline exceeded',
    'Material encoder training process failed',
    'Material projection references missing immutable version',
    'Material search document exceeds write byte budget',
    'Material search document hash mismatch',
    'Material search document projection differs from immutable version',
    'Milvus baseline document count mismatch',
    'Milvus baseline sample verification failed',
    'Milvus caught-up count/checksum mismatch',
    'MySQL material search projection checksum mismatch',
})


def training_failure(raw):
    if not isinstance(raw,bytes) or len(raw)>2048:
        return {}
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return boundary_detail(result.get('boundary')) if isinstance(result,dict) else {}


def index_failure(error):
    fields = boundary_error(error)
    if type(error) in (RuntimeError, TimeoutError, ValueError) and error.args:
        reason = error.args[0]
        if type(reason) is str and len(reason) <= 120 and reason in INDEX_CHECKS:
            fields['reason'] = reason
    return fields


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
        self.release_cursor=None
        self.obsolete_cursor=0
        self.obsolete_after=0.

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
        # Always check the live token and deadline, including on both sides of
        # remote calls. Avoid rewriting an already fresh lease every few ms.
        seconds = value('LIBRARY_INDEX_LEASE_SECONDS')
        with db.tx() as cur:
            cur.execute("SELECT *,lease_until<=NOW(6)+INTERVAL %s MICROSECOND AS needs_renewal "
                        "FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s "
                        "AND lease_until>NOW(6) AND is_deleted=0", (max(seconds * 900000, (value('LIBRARY_INDEX_OPERATION_SECONDS') + 1) * 1000000), self.token))
            state = cur.fetchone()
            if not state:
                raise LeaseLost()
            if state.pop('needs_renewal'):
                cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)+INTERVAL %s SECOND,mtime=NOW(6) "
                            "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",
                            (seconds, self.token))
                if not cur.rowcount:
                    raise LeaseLost()
                cur.execute("SELECT * FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s "
                            "AND lease_until>NOW(6) AND is_deleted=0", (self.token,))
                state = cur.fetchone()
                if not state:
                    raise LeaseLost()
            self.current = state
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

    def snapshot(self,after_change_id=None, *, applied_until=None):
        """Capture only keys under one repeatable-read DB snapshot; no remote call holds the connection."""
        connection=db.connect()
        try:
            with connection.cursor() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ');cur.execute('START TRANSACTION READ ONLY')
                cur.execute("SELECT current_revision,search_document_count,search_checksum FROM material_release_state WHERE scope_key='global' AND is_deleted=0")
                release=cur.fetchone();cur.execute('SELECT COALESCE(MAX(id),0) AS change_id FROM material_release_changes WHERE is_deleted=0');release['change_id']=cur.fetchone()['change_id']
                if applied_until is not None and release['change_id'] > applied_until:
                    connection.rollback()
                    return release, None
                items=None
                if after_change_id is not None:
                    cur.execute('SELECT id,revision,item_id,item_version,action FROM material_release_changes FORCE INDEX(idx_material_change_cursor) WHERE is_deleted=0 AND id>%s ORDER BY id LIMIT %s',
                                (after_change_id,value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')))
                    changes=cur.fetchall();ids=list(dict.fromkeys(row['item_id'] for row in changes))
                    release['delta_cursor']=changes[-1]['id'] if changes else after_change_id
                    release['delta_count']=len(changes)
                    if ids:
                        cur.execute('SELECT id,current_version,is_deleted FROM material_items WHERE id IN ('+','.join(['%s']*len(ids))+') LIMIT %s',(*ids,len(ids)))
                        items=list(cur.fetchall())
                        if len(items)!=len(ids):raise RuntimeError('Material change references missing item identity')
                    else:items=[]
                    release['delta_items']=items
                handle=tempfile.NamedTemporaryFile(prefix='material-index-',suffix='.sqlite',dir=DATA/'tmp',delete=False);path=handle.name;handle.close()
                staging=sqlite3.connect(path);staging.execute('CREATE TABLE documents(id INTEGER PRIMARY KEY,doc_key TEXT NOT NULL UNIQUE,item_id INTEGER NOT NULL,item_version INTEGER NOT NULL,doc_hash TEXT NOT NULL)')
                cursor=0;item_cursor=0;page=value('LIBRARY_INDEX_BUILD_PAGE_SIZE');count=0;checksum=0
                while items is None or items:
                    if items is None:
                        cur.execute('SELECT id,doc_key,item_id,item_version,doc_hash FROM material_search_documents FORCE INDEX(idx_material_search_active_page) WHERE is_deleted=0 AND id>%s ORDER BY id LIMIT %s',(cursor,page))
                    else:
                        cur.execute('SELECT id,doc_key,item_id,item_version,doc_hash FROM material_search_documents FORCE INDEX(idx_material_search_item) '
                            'WHERE item_id IN ('+','.join(['%s']*len(items))+') AND is_deleted=0 AND (item_id>%s OR (item_id=%s AND id>%s)) ORDER BY item_id,id LIMIT %s',
                            (*[row['id'] for row in items],item_cursor,item_cursor,cursor,page))
                    batch=cur.fetchall()
                    if not batch:break
                    staging.executemany('INSERT INTO documents(id,doc_key,item_id,item_version,doc_hash) VALUES(?,?,?,?,?)',[(row['id'],row['doc_key'],row['item_id'],row['item_version'],row['doc_hash']) for row in batch])
                    for row in batch:checksum^=int(row['doc_hash'][:16],16)
                    count+=len(batch);cursor=batch[-1]['id'];item_cursor=batch[-1]['item_id']
                staging.commit();staging.close()
                connection.commit()
        except BaseException:
            connection.rollback()
            if 'staging' in locals():staging.close()
            if 'path' in locals():
                try:os.unlink(path)
                except FileNotFoundError:pass
            raise
        finally:connection.close()
        if after_change_id is None and (count!=release['search_document_count'] or f'{checksum:016x}'!=release['search_checksum']):
            os.unlink(path)
            raise RuntimeError('MySQL material search projection checksum mismatch')
        return release,Projection(path,count)

    def documents_for_projection(self,projection):
        """Plan byte-bounded immutable descriptor batches before fetching JSON."""
        by_pair={}
        for row in projection:
            by_pair.setdefault((row['item_id'],row['item_version']),[]).append(row)
        if not by_pair:return
        pairs=list(by_pair)
        marks=','.join(['(%s,%s)']*len(pairs))
        args=[entry for pair in pairs for entry in pair]
        with db.tx() as cur:
            cur.execute('SELECT item_id,item_version,OCTET_LENGTH(descriptor) AS size FROM material_item_versions WHERE (item_id,item_version) IN ('+marks+') AND is_deleted=0 LIMIT %s',(*args,len(pairs)))
            lengths=cur.fetchall()
        if {(row['item_id'],row['item_version']) for row in lengths}!=set(pairs):
            raise RuntimeError('Material projection references missing immutable version')
        budget=value('LIBRARY_INDEX_DESCRIPTOR_BYTES')
        groups=[];group=[];used=0
        for row in lengths:
            if row['size']>budget:raise RuntimeError('Material descriptor exceeds index memory budget')
            if group and used+row['size']>budget:
                groups.append(group);group=[];used=0
            group.append((row['item_id'],row['item_version']));used+=row['size']
        if group:groups.append(group)
        for pairs in groups:
            marks=','.join(['(%s,%s)']*len(pairs))
            args=[entry for pair in pairs for entry in pair]
            with db.tx() as cur:
                cur.execute('SELECT item_id,item_version,release_revision,descriptor FROM material_item_versions WHERE (item_id,item_version) IN ('+marks+') AND is_deleted=0 LIMIT %s',(*args,len(pairs)))
                versions=cur.fetchall()
            if len(versions)!=len(pairs):raise RuntimeError('Material projection references missing immutable version')
            for version in versions:
                pair=(version['item_id'],version['item_version']);projected=by_pair[pair]
                keys={row['doc_key'] for row in projected}
                docs=material_search.index_documents(db.decode(version['descriptor']),pair[0],pair[1],version['release_revision'],keys)
                if {doc['doc_key'] for doc in docs}!=keys:raise RuntimeError('Material search document projection differs from immutable version')
                expected={row['doc_key']:row['doc_hash'] for row in projected}
                if any(expected[doc['doc_key']]!=doc['doc_hash'] for doc in docs):raise RuntimeError('Material search document hash mismatch')
                yield docs
            del versions

    def retire_unpublished(self):
        # Lock the authority first. A former leader cannot publish after this
        # transaction; its delayed RPCs only address its original candidate.
        with db.tx() as cur:
            cur.execute("SELECT active_collection FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE",(self.token,))
            state=cur.fetchone()
            if not state:raise LeaseLost()
            cur.execute("UPDATE material_search_index_builds SET state='abandoned',retired_at=NOW(6),mtime=NOW(6) WHERE state='building' AND is_deleted=0 AND NOT(collection_name<=>%s) ORDER BY id LIMIT 16",(state['active_collection'],))

    def release_retired(self):
        """Drain old resident baselines before admitting another build."""
        self.retire_unpublished()
        pending=False
        for status,grace in (('retired',2*value('LIBRARY_SEARCH_STATE_CACHE_SECONDS')+value('LIBRARY_SEARCH_TIMEOUT_SECONDS')+5),
                             ('abandoned',2*value('LIBRARY_INDEX_OPERATION_SECONDS'))):
            with db.tx() as cur:
                cur.execute("SELECT collection_name,retired_at<=NOW(6)-INTERVAL %s SECOND AS eligible FROM material_search_index_builds FORCE INDEX(idx_material_build_retired) WHERE state=%s AND is_deleted=0 ORDER BY retired_at,id LIMIT 16",(grace,status))
                rows=cur.fetchall()
            pending=pending or bool(rows)
            for row in rows:
                if not row['eligible']:continue
                state=self.renew();name=row['collection_name']
                if name==state.get('active_collection'):raise RuntimeError('Active collection marked retired')
                if material_search.has_collection(name):material_search.release_collection(name)
                self.renew()
                with db.tx() as cur:
                    cur.execute("UPDATE material_search_index_builds SET state='unloaded',mtime=NOW(6) WHERE collection_name=%s AND state=%s AND is_deleted=0",(name,status))
                obs.event('material.index.unloaded',collection=name,previous_state=status)
        # Recheck on the next cycle, keeping the number of remote calls bounded.
        return not pending

    def write_projection(self,name,projection,*,incremental=False):
        from .catalog_encoder_store import get
        encoder = get(name, deadline=time.monotonic()+value('LIBRARY_INDEX_OPERATION_SECONDS'))
        dense = material_search.dense_profile(encoder, writing=True)
        maximum = value('LIBRARY_INDEX_WRITE_BATCH_SIZE')
        if dense:
            maximum = min(maximum,64)
        written=0
        operation = material_search.upsert if incremental else material_search.insert

        def write(collection, rows):
            if dense:
                if self.stop.is_set():
                    raise LeaseLost()
                self.renew()
            operation(collection,rows)

        for projected_batch in projection.batches(value('LIBRARY_INDEX_BUILD_PAGE_SIZE')):
            batch=[];used=0;budget=value('LIBRARY_INDEX_DESCRIPTOR_BYTES')
            for documents in self.documents_for_projection(projected_batch):
                for document in documents:
                    document = material_search.encode_document(encoder, document)
                    size=len(db.encode(document).encode('utf-8'))
                    if dense:
                        size += 32*dense.dimensions + 32
                    if size>budget:raise RuntimeError('Material search document exceeds write byte budget')
                    if batch and (len(batch)>=maximum or used+size>budget):
                        write(name,batch);written+=len(batch);self.renew();batch=[];used=0
                    batch.append(document);used+=size
            if batch:write(name,batch);written+=len(batch);self.renew()
        return written

    def build_encoder(self, name, projection):
        from .catalog_training import Spool
        from .catalog_encoder import Encoder
        from .objects import ObjectStore
        from .storyboard_storage import run as transfer
        from . import process
        from .settings import ROOT

        deadline = time.monotonic()+value('LIBRARY_SEMANTIC_TRAIN_SECONDS')
        next_renew = 0.
        def check():
            nonlocal next_renew
            if self.stop.is_set():
                raise LeaseLost()
            if time.monotonic() >= deadline:
                raise TimeoutError('Material encoder build deadline exceeded')
            if time.monotonic() >= next_renew:
                self.renew()
                next_renew = time.monotonic()+min(10., value('LIBRARY_INDEX_LEASE_SECONDS')/4)

        spool = Spool(projection.path)
        try:
            for batch in projection.batches(value('LIBRARY_INDEX_BUILD_PAGE_SIZE')):
                for documents in self.documents_for_projection(batch):
                    for document in documents:
                        check()
                        spool.add(document['payload'])
                    spool.commit()
                    check()
        finally:
            spool.close()
        with tempfile.TemporaryDirectory(prefix='catalog-train-', dir=DATA/'tmp') as folder:
            output = Path(folder) / 'encoder.json'
            check()
            result = process.run([sys.executable, '-m', 'shared.catalog_training', str(os.getpid()),
                                  str(projection.path), str(output)], cwd=ROOT,
                env={**os.environ, 'PYTHONPATH':str(ROOT), 'TMPDIR':str(DATA/'tmp'),
                     'SQLITE_TMPDIR':str(DATA/'tmp'), 'OPENBLAS_NUM_THREADS':'1',
                     'OMP_NUM_THREADS':'1', 'MKL_NUM_THREADS':'1'},
                timeout=max(.001,deadline-time.monotonic()), check=check,
                on_stderr=lambda _:None, output_limit=65536)
            if result.returncode or not output.is_file():
                diagnostic_event('material.encoder.failed',level=logging.WARNING,error_phase='index_training',
                                 error_code='encoder_process_failed',returncode=result.returncode,
                                 response_present=output.is_file(),
                                 boundary=training_failure(getattr(result,'stdout',None)))
                raise RuntimeError('Material encoder training process failed')
            with output.open('rb') as stream:
                Encoder.from_bytes(stream.read(value('LIBRARY_SEMANTIC_MODEL_BYTES')+1))
            ref = transfer(ObjectStore(), 'put', output, check=check, purpose='catalog_encoder',
                           deadline=deadline)
        from .catalog_embeddings import profile
        dense = profile()
        if dense:
            ref = {**ref,'dense_profile':dense.identity}
        with db.tx() as cur:
            cur.execute("SELECT id FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s "
                        "AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE", (self.token,))
            if not cur.fetchone():
                raise LeaseLost()
            cur.execute("UPDATE material_search_index_builds SET encoder_ref=%s WHERE collection_name=%s "
                        "AND state='building' AND encoder_ref IS NULL AND is_deleted=0", (db.encode(ref), name))
            if not cur.rowcount:
                raise LeaseLost()

    def apply_active(self):
        state=self.renew();name=state.get('active_collection')
        if not name or state['schema_version']!=material_search.SCHEMA_VERSION:return False
        latest=self.target()
        if latest['change_id']<=state['applied_change_id'] and latest['current_revision']<=state['applied_revision']:return False
        target,projection=self.snapshot(state['applied_change_id'])
        try:
            after=target['delta_cursor']
            if after==state['applied_change_id']:return False
            written=self.write_projection(name,projection,incremental=True)
            material_search.delete_obsolete(name,target['delta_items'])
            self.renew()
            caught_up=after==target['change_id']
            with db.tx() as cur:
                cur.execute("UPDATE material_search_index_state SET applied_change_id=%s,applied_revision=IF(%s,%s,applied_revision),"
                    "document_count=IF(%s,%s,document_count),checksum=IF(%s,%s,checksum),changes_since_rebuild=changes_since_rebuild+%s,"
                    "state='ready',error=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) "
                    "AND active_collection=%s AND applied_change_id=%s AND is_deleted=0",
                    (after,caught_up,target['current_revision'],caught_up,target['search_document_count'],caught_up,target['search_checksum'],
                     target['delta_count'],self.token,name,state['applied_change_id']))
                if not cur.rowcount:raise LeaseLost()
                if caught_up:
                    cur.execute("UPDATE material_search_index_builds SET applied_revision=%s,document_count=%s,checksum=%s,mtime=NOW(6) WHERE collection_name=%s AND state='ready' AND is_deleted=0",
                        (target['current_revision'],target['search_document_count'],target['search_checksum'],name))
            obs.event('material.index.incremental',collection=name,from_change_id=state['applied_change_id'],
                      applied_change_id=after,changes=target['delta_count'],documents=written,caught_up=caught_up)
            return True
        finally:projection.close()

    def should_rebuild(self,state):
        if not state.get('active_collection') or state['schema_version']!=material_search.SCHEMA_VERSION or state['analyzer_version']!=material_search.analyzer_version():return True
        if state['rebuild_requested']:return True
        if self.due('last_full_rebuild_at',value('LIBRARY_INDEX_FULL_REBUILD_SECONDS')):return True
        return False

    def start_build(self,name,base):
        self.renew()
        with db.tx() as cur:
            cur.execute('INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,base_revision,applied_revision,document_count,checksum,state) '
                        "VALUES(%s,%s,%s,%s,0,0,'0000000000000000','building') ON DUPLICATE KEY UPDATE schema_version=VALUES(schema_version),analyzer_version=VALUES(analyzer_version),"
                        "base_revision=VALUES(base_revision),applied_revision=0,document_count=0,checksum='0000000000000000',state='building',error=NULL,ready_at=NULL,retired_at=NULL,is_deleted=0,mtime=NOW(6)",
                        (name,material_search.SCHEMA_VERSION,material_search.analyzer_version(),base['current_revision']))
            cur.execute("UPDATE material_search_index_state SET state='building',error=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(self.token,))
            if not cur.rowcount:raise LeaseLost()

    def full_rebuild(self):
        if not self.release_retired():return False
        base,projection=self.snapshot();name=f'xiaobai_materials_s{material_search.SCHEMA_VERSION}_r{base["current_revision"]}_{secrets.token_hex(12)}'
        try:
            self.start_build(name,base);self.report('building',index={**self.renew(),'active_collection':name})
            self.build_encoder(name,projection)
            material_search.create_collection(name)
            inserted=self.write_projection(name,projection)
            material_search.flush(name);self.renew()
            if inserted!=len(projection) or material_search.collection_count(name)!=inserted:raise RuntimeError('Milvus baseline document count mismatch')
            # Publish the consistent baseline and then resume the persisted
            # change cursor; continuous uploads cannot starve publication.
            target=base
            verified_count,verified_checksum=material_search.collection_checksum(name)
            if (verified_count,verified_checksum)!=(target['search_document_count'],target['search_checksum']):raise RuntimeError('Milvus caught-up count/checksum mismatch')
            sample=projection.sample(min(len(projection),value('LIBRARY_INDEX_VERIFY_SAMPLES')))
            if sample and len(material_search.get_documents(name,sample))!=len(sample):raise RuntimeError('Milvus baseline sample verification failed')
            self.renew();previous=self.current.get('active_collection');material_search.switch_alias(name);self.renew()
            with db.tx() as cur:
                cur.execute("SELECT active_collection FROM material_search_index_state WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE",(self.token,))
                authority=cur.fetchone()
                if not authority:raise LeaseLost()
                previous=authority['active_collection']
                if previous and previous!=name:cur.execute("UPDATE material_search_index_builds SET state='retired',retired_at=NOW(6),mtime=NOW(6) WHERE collection_name=%s AND state='ready' AND is_deleted=0",(previous,))
                cur.execute("UPDATE material_search_index_builds SET applied_revision=%s,document_count=%s,checksum=%s,state='ready',error=NULL,ready_at=NOW(6),mtime=NOW(6) WHERE collection_name=%s AND state='building' AND encoder_ref IS NOT NULL AND is_deleted=0",
                        (target['current_revision'],target['search_document_count'],target['search_checksum'],name))
                if not cur.rowcount:raise LeaseLost()
                cur.execute("UPDATE material_search_index_state SET active_collection=%s,schema_version=%s,analyzer_version=%s,base_revision=%s,applied_revision=%s,"
                        "base_change_id=%s,applied_change_id=%s,document_count=%s,checksum=%s,changes_since_rebuild=0,deletes_since_rebuild=0,state='ready',"
                        "rebuild_requested=0,error=NULL,last_reconcile_at=NOW(6),last_full_rebuild_at=NOW(6),ready_at=NOW(6),mtime=NOW(6) "
                        "WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",
                        (name,material_search.SCHEMA_VERSION,material_search.analyzer_version(),base['current_revision'],target['current_revision'],
                         base['change_id'],target['change_id'],target['search_document_count'],target['search_checksum'],self.token))
                if not cur.rowcount:raise LeaseLost()
            self.current=self.renew();obs.event('material.index.rebuilt',collection=name,base_revision=base['current_revision'],applied_revision=target['current_revision'],documents=target['search_document_count'])
        finally:projection.close()

    def reconcile(self,state):
        if not state.get('active_collection'):return False
        target,projection=self.snapshot(applied_until=state['applied_change_id'])
        if projection is None:return True
        try:
            # A newer committed release is still pending, not evidence that the
            # index is corrupt. Let the ordinary persisted cursor catch it up.
            if target['change_id']>state['applied_change_id']:return True
            count,checksum=material_search.collection_checksum(state['active_collection'],projection.path)
            valid=(count,checksum)==(target['search_document_count'],target['search_checksum'])
        finally:projection.close()
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET state=%s,last_reconcile_at=NOW(6),rebuild_requested=%s,error=%s,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",
                        ('ready' if valid else state['state'],0 if valid else 1,None if valid else 'Milvus count/checksum differs from MySQL projection',self.token))
            if not cur.rowcount:raise LeaseLost()
        obs.event('material.index.reconciled',collection=state['active_collection'],documents=count,valid=valid)
        return valid

    def sweep_obsolete(self):
        if time.monotonic()<self.obsolete_after:return
        state=self.renew()
        if not state.get('active_collection') or state['schema_version']!=material_search.SCHEMA_VERSION:return
        with db.tx() as cur:
            cur.execute('SELECT id,current_version,is_deleted FROM material_items FORCE INDEX(PRIMARY) WHERE id>%s ORDER BY id LIMIT %s',
                        (self.obsolete_cursor,value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')))
            rows=cur.fetchall()
        if rows:
            material_search.delete_obsolete(state['active_collection'],rows)
            self.renew()
        self.obsolete_cursor=rows[-1]['id'] if len(rows)==value('LIBRARY_INDEX_CHANGE_BATCH_SIZE') else 0
        self.obsolete_after=time.monotonic()+value('LIBRARY_INDEX_OBSOLETE_SCAN_SECONDS')

    @staticmethod
    def housekeeping(name,operation):
        """Keep unrelated bounded cleanup failures from poisoning a valid index."""
        try:return operation()
        except Exception as error:
            diagnostic_event('material.housekeeping.failed',level=logging.WARNING,operation=name,
                             error_code='material_housekeeping_failed',error_phase='cleanup',boundary=boundary_error(error))
            return None

    def cleanup(self):
        from .accounts import cleanup_sessions
        self.housekeeping('session_cleanup',cleanup_sessions)
        with db.tx() as cur:
            cur.execute("UPDATE material_indexer_process_status SET is_deleted=1,mtime=NOW(6) WHERE is_deleted=0 AND heartbeat_at<NOW(6)-INTERVAL %s SECOND ORDER BY heartbeat_at,id LIMIT %s",
                        (value('LIBRARY_INDEX_PROCESS_STALE_SECONDS')*10,value('LIBRARY_INDEX_CHANGE_BATCH_SIZE')))
        with db.tx() as cur:
            keep=value('LIBRARY_INDEX_OLD_COLLECTION_LIMIT')
            cur.execute("SELECT collection_name FROM material_search_index_builds FORCE INDEX(idx_material_build_retired) WHERE state='unloaded' AND is_deleted=0 AND retired_at<NOW(6)-INTERVAL %s SECOND "
                        "ORDER BY retired_at DESC,id DESC LIMIT %s",
                        (value('LIBRARY_INDEX_OLD_COLLECTION_GRACE_SECONDS'),keep+min(16,value('LIBRARY_INDEX_CHANGE_BATCH_SIZE'))));rows=cur.fetchall()
        for row in rows[keep:]:
            if self.renew().get('active_collection')==row['collection_name']:raise RuntimeError('Active collection marked unloaded')
            if material_search.has_collection(row['collection_name']):material_search.drop_collection(row['collection_name'])
            with db.tx() as cur:cur.execute("UPDATE material_search_index_builds SET is_deleted=1,mtime=NOW(6) WHERE collection_name=%s AND state='unloaded'",(row['collection_name'],))

    def audit_unloaded(self):
        with db.tx() as cur:
            condition=' AND (retired_at>%s OR (retired_at=%s AND id>%s))' if self.release_cursor else ''
            args=(self.release_cursor[0],self.release_cursor[0],self.release_cursor[1]) if self.release_cursor else ()
            cur.execute("SELECT id,collection_name,retired_at FROM material_search_index_builds FORCE INDEX(idx_material_build_retired) WHERE state='unloaded' AND is_deleted=0"+condition+" ORDER BY retired_at,id LIMIT 1",args)
            row=cur.fetchone()
        if not row:
            self.release_cursor=None
            return
        if self.renew().get('active_collection')==row['collection_name']:
            raise RuntimeError('Active collection marked unloaded')
        if material_search.has_collection(row['collection_name']):material_search.release_collection(row['collection_name'])
        self.release_cursor=(row['retired_at'],row['id'])

    def reconcile_usage(self):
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
                      action='offline_exact_audit_required',error_code='material_usage_audit_required',
                      error_phase='maintenance',reason='usage_counter_drift',result_count=len(issues))

    def cycle(self):
        state=self.renew()
        if self.should_rebuild(state):self.full_rebuild()
        self.apply_active();state=self.renew()
        due=state.get('state')=='error' or self.due('last_reconcile_at',value('LIBRARY_INDEX_RECONCILE_SECONDS'))
        if due and not self.reconcile(state):self.full_rebuild()
        state=self.renew();usage_due=self.due('last_usage_reconcile_at',value('LIBRARY_USAGE_RECONCILE_SECONDS'))
        if usage_due:self.reconcile_usage()
        self.release_retired();self.audit_unloaded();self.sweep_obsolete();self.cleanup();self.report('leader',index=self.renew())

    def fail(self,error):
        detail = index_failure(error)
        message = ' '.join(f'{key}={item}' for key,item in detail.items())
        try:
            with db.tx() as cur:
                cur.execute("UPDATE material_search_index_state SET state='error',error=%s,lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s AND lease_until>NOW(6) AND is_deleted=0",(message,self.token))
            self.report('error',message)
        except Exception as secondary:
            diagnostic_event('material.index.report_failed',level=logging.ERROR,error_phase='index_reporting',
                             error_code='material_index_report_failed',boundary=boundary_error(secondary))
        diagnostic_event('material.index.failed',level=logging.WARNING,error_phase='index_cycle',
                         error_code='material_index_failed',boundary=detail, **exception_details(error))
        material_search.reset_client()

    def run(self):
        self.report('starting')
        try:
            while not self.stop.is_set():
                try:
                    if not self.acquire():self.report('standby');self.stop.wait(value('LIBRARY_INDEX_POLL_SECONDS'));continue
                    self.cycle();self.stop.wait(value('LIBRARY_INDEX_POLL_SECONDS'))
                except LeaseLost:self.report('standby');self.stop.wait(value('LIBRARY_INDEX_POLL_SECONDS'))
                except Exception as error:
                    self.fail(error);self.stop.wait(value('LIBRARY_INDEX_ERROR_RETRY_SECONDS'))
        finally:self.close()
