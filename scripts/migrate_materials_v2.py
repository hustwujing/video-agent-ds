"""Direct offline V1-to-versioned-material migration; all writers must be stopped."""

from collections import defaultdict

from shared import db,materials
from shared.settings import ROOT
from shared import maintenance
from shared.settings import DATA
import time
from datetime import datetime,date

ARCHIVE_SUFFIX='_archive_v1'
V1_TABLES=('material_upload_history','material_upload_attempts','material_examples','material_items','material_releases','material_state','material_task_refs','material_sync_status')


def table_exists(cur,name):
    cur.execute('SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s',(name,));return bool(cur.fetchone())


def columns(cur,table):
    cur.execute('SHOW COLUMNS FROM '+table);return {row['Field'] for row in cur.fetchall()}


def install_schema(cur):
    for statement in (ROOT/'shared/material_schema.sql').read_text().split(';'):
        if statement.strip():cur.execute(statement)


def archive_v1(cur):
    if not table_exists(cur,'material_items'):return
    if 'item_key' in columns(cur,'material_items'):return
    pairs=[]
    for table in V1_TABLES:
        if not table_exists(cur,table):continue
        archived=table+ARCHIVE_SUFFIX
        if table_exists(cur,archived):raise RuntimeError('Archive already exists before migration: '+archived)
        pairs.append(table+' TO '+archived)
    if pairs:cur.execute('RENAME TABLE '+','.join(pairs))


def require_quiet(cur):
    for table in ('turns','media_jobs'):
        if not table_exists(cur,table):continue
        cur.execute("SELECT 1 FROM "+table+" WHERE status IN ('queued','running') LIMIT 1")
        if cur.fetchone():raise RuntimeError('Stop and drain queued/running '+table+' before the direct material migration')
    if table_exists(cur,'conversations'):
        cur.execute('SELECT 1 FROM conversations WHERE lease_until>NOW(6) LIMIT 1')
        if cur.fetchone():raise RuntimeError('Active director lease exists; stop workers and wait for release before migration')


def decode_legacy(row):
    result=dict(row)
    for key in materials.JSON_FIELDS:
        if key in result:result[key]=db.decode(result[key])
    for key,val in result.items():
        if isinstance(val,datetime):result[key]=val.isoformat(sep=' ',timespec='microseconds')
        elif isinstance(val,date):result[key]=val.isoformat()
    return result


def legacy_releases(cur):
    releases=[];table='material_releases'+ARCHIVE_SUFFIX
    if table_exists(cur,table):
        cur.execute('SELECT revision,snapshot FROM '+table+' ORDER BY revision')
        releases=[(row['revision'],db.decode(row['snapshot']) or []) for row in cur.fetchall()]
    if releases:return releases
    items='material_items'+ARCHIVE_SUFFIX;state='material_state'+ARCHIVE_SUFFIX
    cur.execute('SELECT * FROM '+items+' WHERE deleted_at IS NULL ORDER BY kind,slug');rows=[decode_legacy(row) for row in cur.fetchall()]
    revision=0
    if table_exists(cur,state):cur.execute('SELECT revision FROM '+state+' WHERE id=1');found=cur.fetchone();revision=found['revision'] if found else 0
    return [(revision,rows)]


def actor_fields(row):
    return row.get('owner_id'),row.get('created_by_name') or '系统迁入',row.get('last_uploaded_by') or row.get('created_by_name') or '系统迁入'


def insert_item(cur,key,descriptor,legacy,current,revision):
    owner,created,last=actor_fields(legacy or {})
    data={**descriptor,'id':key,'owner_id':owner,'revision':revision}
    columns=materials.WRITE_FIELDS.split(',');values=[]
    for column in columns:
        source='id' if column=='item_key' else column;value_=data.get(source)
        values.append(db.encode(value_) if column in materials.JSON_FIELDS and value_ is not None else value_)
    ctime=(legacy or {}).get('created_at') or (legacy or {}).get('ctime')
    mtime=(legacy or {}).get('updated_at') or (legacy or {}).get('mtime') or ctime
    cur.execute('INSERT INTO material_items('+materials.WRITE_FIELDS+',created_by_name,last_uploaded_by,current_version,is_deleted,deleted_at,ctime,mtime) VALUES('
                +','.join(['%s']*len(columns))+',%s,%s,1,%s,%s,COALESCE(%s,NOW(6)),COALESCE(%s,NOW(6)))',
                (*values,created,last,int(not current),(legacy or {}).get('deleted_at') if not current else None,ctime,mtime))
    return cur.lastrowid,data


def insert_version(cur,item_id,item_version,revision,descriptor,owner):
    package=descriptor.get('package_ref') or {}
    cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256,size_bytes,uploader_id) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (item_id,item_version,revision,db.encode(descriptor),package.get('sha256'),descriptor.get('size_bytes',0),owner))
    cur.execute('INSERT INTO material_version_usage(item_id,item_version) VALUES(%s,%s)',(item_id,item_version))
    files=descriptor.get('file_index') or []
    if files:cur.executemany('INSERT INTO material_item_files(item_id,item_version,file_seq,path,size_bytes) VALUES(%s,%s,%s,%s,%s)',
                             [(item_id,item_version,index+1,row['path'],row['size']) for index,row in enumerate(files)])


def migrate_metadata(cur):
    releases=legacy_releases(cur);legacy_table='material_items'+ARCHIVE_SUFFIX
    cur.execute('SELECT * FROM '+legacy_table);legacy={row['id']:decode_legacy(row) for row in cur.fetchall()}
    last={};last_revision={}
    for revision,rows in releases:
        for row in rows:last[row['id']]=row;last_revision[row['id']]=revision
    all_keys=set(last)|set(legacy);current={row['id']:row for row in releases[-1][1]}
    items={}
    for key in sorted(all_keys):
        descriptor=current.get(key) or last.get(key) or legacy[key]
        item_id,_=insert_item(cur,key,descriptor,legacy.get(key),key in current,last_revision.get(key,descriptor.get('revision',releases[-1][0])))
        items[key]=item_id
    previous={};versions=defaultdict(int);descriptors={};originals={};source={}
    for revision,rows in releases:
        now={row['id']:row for row in rows};source[revision]=now;sequence=0
        for key in sorted(set(previous)-set(now)):
            sequence+=1;cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(%s,%s,%s,%s,'delete')",
                                     (revision,sequence,items[key],versions[key]))
        for key,row in sorted(now.items()):
            if key in previous and db.encode(row)==db.encode(previous[key]):continue
            sequence+=1;versions[key]+=1
            owner=(legacy.get(key) or {}).get('owner_id');descriptor={**row,'id':key,'owner_id':owner,'revision':revision}
            insert_version(cur,items[key],versions[key],revision,descriptor,owner);descriptors[(items[key],versions[key])]=descriptor;originals[(items[key],versions[key])]=row
            cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(%s,%s,%s,%s,'upsert')",
                        (revision,sequence,items[key],versions[key]))
        previous=now
    state={};by_revision=defaultdict(list)
    cur.execute('SELECT revision,change_seq,item_id,item_version,action FROM material_release_changes ORDER BY revision,change_seq')
    for change in cur.fetchall():by_revision[change['revision']].append(change)
    reverse={item_id:key for key,item_id in items.items()}
    for revision,_ in releases:
        for change in by_revision[revision]:
            key=reverse[change['item_id']]
            if change['action']=='delete':state.pop(key,None)
            else:state[key]=originals[(change['item_id'],change['item_version'])]
        if db.encode(state)!=db.encode(source[revision]):raise RuntimeError('Historical material release replay mismatch at '+str(revision))
    release=materials.locked_state(cur)
    for key,item_id in items.items():
        version=versions[key]
        cur.execute('UPDATE material_items SET current_version=%s,is_deleted=%s,deleted_at=IF(%s,NOW(6),NULL),mtime=mtime WHERE id=%s',
                    (version,int(key not in current),int(key not in current),item_id))
        if key in current:
            descriptor=descriptors[(item_id,version)];materials.update_search_projection(cur,release,item_id,version,descriptor);materials.update_item_count(cur,release,descriptor['kind'],1)
            metadata=descriptor.get('metadata') or {};values=[('kind',descriptor.get('kind')),('readiness',descriptor.get('readiness')),('entity_id',descriptor.get('entity_id')),('slug',descriptor.get('slug'))]
            values.extend(('tag',tag) for tag in descriptor.get('tags',[]));values.extend(('member_pack_id',ref) for ref in metadata.get('member_pack_ids',[]));values.extend(('referenced_character_id',ref) for ref in metadata.get('referenced_character_ids',[]))
            cur.executemany('INSERT INTO material_field_values(item_id,item_version,field_id,value_text) VALUES(%s,%s,%s,%s)',[(item_id,version,field,str(value_)) for field,value_ in values if value_ is not None])
    materials.record_release(cur,releases[-1][0])
    return items,versions,releases


def migrate_auxiliary(cur,items):
    table='material_upload_history'+ARCHIVE_SUFFIX
    if table_exists(cur,table):
        cur.execute('SELECT * FROM '+table)
        for row in cur.fetchall():
            cur.execute('INSERT INTO material_upload_history(history_key,item_key,actor_id,actor_name,revision,action,package_ref,ctime,mtime) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (row['id'],row['item_id'],row['actor_id'],row['actor_name'],row['revision'],row['action'],row['package_ref'],row['created_at'],row['created_at']))
    table='material_upload_attempts'+ARCHIVE_SUFFIX
    if table_exists(cur,table):
        cur.execute('SELECT * FROM '+table)
        for row in cur.fetchall():
            cur.execute('INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,size_bytes,status,item_key,error,ctime,mtime) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (row['id'],row['actor_id'],row['actor_name'],row['filename'],row['size_bytes'],row['status'],row['item_id'],row['error'],row['created_at'],row['updated_at']))
    table='material_examples'+ARCHIVE_SUFFIX
    if table_exists(cur,table):
        cur.execute('SELECT * FROM '+table)
        for row in cur.fetchall():
            cur.execute('INSERT INTO material_examples(kind,title,description,filename,object_ref,ctime,mtime) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                        (row['kind'],row['title'],row['description'],row['filename'],row['object_ref'],row['updated_at'],row['updated_at']))
    table='material_task_refs'+ARCHIVE_SUFFIX
    if table_exists(cur,table):
        cur.execute('SELECT * FROM '+table)
        for row in cur.fetchall():
            cur.execute('INSERT INTO material_task_ref_history(legacy_ref_type,legacy_task_id,catalog_revision,legacy_created_at) VALUES(%s,%s,%s,%s)',
                        (row['ref_type'],row['task_id'],row['revision'],row.get('created_at')))
    table='material_sync_status'+ARCHIVE_SUFFIX
    if table_exists(cur,table):
        cur.execute('SELECT * FROM '+table)
        for row in cur.fetchall():
            cur.execute("INSERT INTO material_sync_status(node,revision,service,pid,state,error,checked_at,synced_at,is_deleted) VALUES(%s,%s,%s,%s,'stopped',%s,%s,%s,1)",
                        (row['node'],row.get('revision',0),row.get('service') or 'legacy',row.get('pid') or 0,row.get('error'),row.get('checked_at') or row.get('updated_at'),row.get('synced_at')))


def verify(cur,items,versions,releases):
    cur.execute('SELECT COUNT(*) AS n FROM material_items');assert cur.fetchone()['n']==len(items)
    cur.execute('SELECT COUNT(*) AS n FROM material_item_versions');assert cur.fetchone()['n']==sum(versions.values())
    cur.execute('SELECT current_revision,item_count,search_document_count,search_checksum FROM material_release_state WHERE scope_key=\'global\' AND is_deleted=0');state=cur.fetchone()
    assert state['current_revision']==releases[-1][0]
    cur.execute('SELECT COUNT(*) AS n FROM material_items WHERE is_deleted=0');assert state['item_count']==cur.fetchone()['n']
    cur.execute('SELECT doc_hash FROM material_search_documents WHERE is_deleted=0');docs=cur.fetchall()
    assert state['search_document_count']==len(docs) and state['search_checksum']==materials.xor_checksum(row['doc_hash'] for row in docs)


def migrate():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5');require_quiet(cur);archive_v1(cur);install_schema(cur)
    with db.tx() as cur:
        cur.execute('SELECT COUNT(*) AS n FROM material_item_versions')
        if cur.fetchone()['n']:
            # A populated destination is not proof of a complete migration.
            cur.execute("SELECT item_count,search_document_count,search_checksum FROM material_release_state WHERE scope_key='global' AND is_deleted=0")
            state=cur.fetchone()
            cur.execute('SELECT COUNT(*) AS n FROM material_items WHERE is_deleted=0');assert state and state['item_count']==cur.fetchone()['n']
            cur.execute('SELECT doc_hash FROM material_search_documents WHERE is_deleted=0');docs=cur.fetchall()
            assert state['search_document_count']==len(docs) and state['search_checksum']==materials.xor_checksum(r['doc_hash'] for r in docs)
            cur.execute('SELECT 1 FROM material_items i WHERE i.is_deleted=0 AND NOT EXISTS(SELECT 1 FROM material_item_versions v WHERE v.item_id=i.id AND v.item_version=i.current_version AND v.is_deleted=0) LIMIT 1')
            assert cur.fetchone() is None,'Current material version missing'
            print('Existing Material V2 verified; no legacy migration applied');return
        if not table_exists(cur,'material_items'+ARCHIVE_SUFFIX):raise RuntimeError('No V1 archive available for direct migration')
        items,versions,releases=migrate_metadata(cur);migrate_auxiliary(cur,items);verify(cur,items,versions,releases)
    print('Material V2 migrated:',len(items),'items,',sum(versions.values()),'immutable versions,',len(releases),'releases')


def main():
    with maintenance.offline():
        backup=DATA/'maintenance'/('materials-'+str(time.time_ns()))
        maintenance.snapshot(backup)
        try:migrate()
        except BaseException:
            print('Migration failed. Keep writers stopped. V1 archive and full backup retained:',backup)
            raise


if __name__=='__main__':main()
