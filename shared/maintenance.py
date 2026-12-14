"""Cluster-aware database exclusion for offline maintenance and lossless snapshots.

Application connections hold a host-local shared flock and reject a live MySQL
maintenance barrier. Offline scripts require stopped local writers, take the
exclusive flock and database advisory lock, publish the leased cluster barrier,
then wait for existing SQL clients to drain. Independent clients that bypass
``shared.db`` must still be stopped explicitly.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
from threading import Event,Thread
import time
import uuid

from .settings import DATA

_offline = ContextVar('offline_database', default=False)
_authority = ContextVar('offline_authority_check',default=None)
WRITER_UNITS = tuple('updream-video-ds-' + role + '.service' for role in (
    'api', 'dsh-worker', 'dsh-worker@2', 'dsh-worker@3',
    'media-worker', 'media-worker@2',
    'material-indexer@1', 'material-indexer@2', 'model-gateway'))
# Migration must also reject an accidentally active retired writer. These units
# are never started by the new deployment or included in healthy service counts.
RETIRED_WRITER_UNITS = tuple('updream-video-ds-' + role + '.service' for role in (
    'edit-worker', 'edit-worker@2', 'generation-worker', 'generation-worker@2',
    'discovery-worker', 'discovery-worker@2'))


def lock_path():
    identity=':'.join(os.getenv(k,d) for k,d in (
        ('XIAOBAI_DB_HOST','127.0.0.1'),('XIAOBAI_DB_PORT','13307'),('XIAOBAI_DB_NAME','xiaobai_ds')))
    folder=DATA/'maintenance';folder.mkdir(parents=True,exist_ok=True)
    return folder/(hashlib.sha256(identity.encode()).hexdigest()+'.lock')


def connection_guard():
    if _offline.get():
        check_authority();return lambda:None
    handle=lock_path().open('a')
    try:fcntl.flock(handle,fcntl.LOCK_SH|fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close();raise RuntimeError('Database is stopped for offline maintenance') from None
    return handle.close


def reject_if_blocked(connection):
    """Reject new application connections while any host owns the DB barrier."""
    if _offline.get():
        check_authority();return
    from pymysql.err import ProgrammingError
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT state='blocked' AND expires_at>NOW(6) AS blocked FROM database_maintenance WHERE scope_key='global' AND is_deleted=0")
            row=cur.fetchone()
    except ProgrammingError as error:
        if error.args[0]==1146:return  # First installation predates the barrier table.
        raise
    if row and row['blocked']:raise RuntimeError('Database is stopped for cluster maintenance')


def require_offline():
    if not _offline.get():raise RuntimeError('Offline maintenance exclusion required')
    check_authority()


def check_authority():
    """A live context is not authority after its maintenance lease is lost."""
    check=_authority.get()
    if check is not None:check()


def require_stopped():
    for unit in WRITER_UNITS + RETIRED_WRITER_UNITS:
        result=subprocess.run(['systemctl','show',unit,'--property=ActiveState','--value'],
                              capture_output=True,text=True,check=True,timeout=10)
        if result.stdout.strip() not in {'inactive','failed'}:
            raise RuntimeError('Stop database writers before migration: '+unit)


@contextmanager
def offline(*, test_database=False):
    if _offline.get():
        check_authority();yield;return
    if test_database:
        if not os.getenv('XIAOBAI_DB_NAME','').startswith('xiaobai_claim_check_'):
            raise RuntimeError('Disposable database required')
    else:require_stopped()
    with lock_path().open('a') as handle:
        try:fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('Database connection still active; maintenance refused') from None
        context_token=_offline.set(True)
        try:
            from . import db
            # Also exclude other migrations using this same MySQL database.
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute("SELECT GET_LOCK(CONCAT('updream-offline:',DATABASE()),0) AS acquired")
                if not cur.fetchone()['acquired']:raise RuntimeError('Another migration holds the database lock')
                barrier_token=uuid.uuid4().hex;barrier=False;stop=Event();lost=Event();thread=None;authority_context=None
                try:
                    cur.execute("SELECT COUNT(*) AS n FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='database_maintenance'")
                    barrier=bool(cur.fetchone()['n'])
                    if barrier:
                        from .runtime_config import value
                        authority_until=[time.monotonic()+value('DB_MAINTENANCE_LEASE_SECONDS')]
                        cur.execute("UPDATE database_maintenance SET state='blocked',lease_token=%s,expires_at=NOW(6)+INTERVAL %s SECOND,mtime=NOW(6) WHERE scope_key='global' AND is_deleted=0",
                                    (barrier_token,value('DB_MAINTENANCE_LEASE_SECONDS')))
                        if not cur.rowcount:raise RuntimeError('Database maintenance barrier row is missing')
                        deadline=time.monotonic()+value('DB_MAINTENANCE_DRAIN_SECONDS');stable=0
                        while stable<2:
                            cur.execute('SELECT COUNT(*) AS n FROM information_schema.PROCESSLIST WHERE DB=DATABASE() AND ID<>CONNECTION_ID()')
                            stable=stable+1 if not cur.fetchone()['n'] else 0
                            if stable<2:
                                if time.monotonic()>=deadline:raise RuntimeError('Other SQL clients remain connected; maintenance drain timed out')
                                time.sleep(.1)
                        def renew():
                            context=_offline.set(True)
                            try:
                                while not stop.wait(value('DB_MAINTENANCE_HEARTBEAT_SECONDS')):
                                    try:
                                        renewed_at=time.monotonic()
                                        with db.connect(autocommit=True) as heartbeat,heartbeat.cursor() as renewal:
                                            renewal.execute("UPDATE database_maintenance SET expires_at=NOW(6)+INTERVAL %s SECOND,mtime=NOW(6) WHERE scope_key='global' AND state='blocked' AND lease_token=%s AND expires_at>NOW(6) AND is_deleted=0",
                                                            (value('DB_MAINTENANCE_LEASE_SECONDS'),barrier_token))
                                            if not renewal.rowcount:lost.set();return
                                            authority_until[0]=renewed_at+value('DB_MAINTENANCE_LEASE_SECONDS')
                                    except Exception:lost.set();return
                            finally:_offline.reset(context)
                        thread=Thread(target=renew,name='database-maintenance-heartbeat',daemon=True);thread.start()
                        def authority_check():
                            if lost.is_set() or time.monotonic()>=authority_until[0]:
                                raise RuntimeError('Database maintenance authority was lost')
                        authority_context=_authority.set(authority_check)
                        check_authority()
                    else:
                        cur.execute('SELECT COUNT(*) AS n FROM information_schema.PROCESSLIST WHERE DB=DATABASE() AND ID<>CONNECTION_ID()')
                        if cur.fetchone()['n']:raise RuntimeError('Other SQL clients remain connected; maintenance refused')
                    yield
                    if lost.is_set():raise RuntimeError('Database maintenance barrier lease was lost')
                finally:
                    if authority_context is not None:_authority.reset(authority_context)
                    stop.set()
                    if thread:thread.join(timeout=2)
                    if barrier:
                        cur.execute("UPDATE database_maintenance SET state='open',lease_token=NULL,expires_at=NULL,mtime=NOW(6) WHERE scope_key='global' AND lease_token=%s",(barrier_token,))
                    cur.execute("SELECT RELEASE_LOCK(CONCAT('updream-offline:',DATABASE()))")
        finally:_offline.reset(context_token)


def snapshot(directory):
    """Write a replayable schema/data/trigger dump; never delete source tables."""
    if not _offline.get():raise RuntimeError('Snapshot requires offline exclusion')
    from . import db
    directory=Path(directory)
    from .storage_budget import require_data_path,require_space
    require_data_path(directory)
    with db.tx() as cur:
        cur.execute('SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) AS bytes FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')
        estimated=int(cur.fetchone()['bytes'])
    directory.parent.mkdir(parents=True,exist_ok=True);require_space(directory.parent,estimated)
    directory.mkdir(parents=True,exist_ok=False)
    target=directory/'database.jsonl.gz';counts={};digest=hashlib.sha256()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur,gzip.open(target,'wt') as out:
        def emit(record):
            line=json.dumps(record,ensure_ascii=True)+'\n';digest.update(line.encode());out.write(line)
        cur.execute("SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA=DATABASE() LIMIT 65")
        if cur.fetchone():
            raise RuntimeError('Snapshot does not support views; preserve source and review restore semantics')
        cur.execute("SELECT ROUTINE_NAME,ROUTINE_TYPE FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE() LIMIT 65")
        routines=cur.fetchall()
        from .v4_schema import TRIGGER_READER
        if any(row['ROUTINE_NAME']!=TRIGGER_READER or row['ROUTINE_TYPE']!='PROCEDURE' for row in routines):
            raise RuntimeError('Snapshot does not support unknown routines; preserve source and review restore semantics')
        cur.execute('SHOW FULL TABLES WHERE Table_type=%s',('BASE TABLE',));tables=[next(iter(r.values())) for r in cur.fetchall()]
        for table in tables:
            quoted='`'+table.replace('`','``')+'`'
            cur.execute('SHOW CREATE TABLE '+quoted);emit({'kind':'schema','sql':cur.fetchone()['Create Table']})
            cur.execute('SHOW COLUMNS FROM '+quoted);fields=[r['Field'] for r in cur.fetchall() if not any(kind in r['Extra'] for kind in ('VIRTUAL GENERATED','STORED GENERATED'))]
            fields_sql=','.join('`'+f.replace('`','``')+'`' for f in fields)
            # Separate streaming cursor keeps peak memory independent of history.
            from pymysql.cursors import SSDictCursor
            count=0
            with connection.cursor(SSDictCursor) as stream:
                stream.execute('SELECT '+fields_sql+' FROM '+quoted)
                for row in stream:
                    if table=='database_maintenance':
                        row={**row,'state':'open','lease_token':None,'expires_at':None}
                    literals=["X'"+row[f].hex()+"'" if isinstance(row[f],bytes) else connection.escape(row[f]) for f in fields]
                    sql='INSERT INTO '+quoted+'('+fields_sql+') VALUES('+','.join(literals)+')'
                    emit({'kind':'row','sql':sql});count+=1
            counts[table]=count
        cur.execute('SHOW TRIGGERS');triggers=cur.fetchall()
        for trigger in triggers:
            name=trigger['Trigger'];cur.execute('SHOW CREATE TRIGGER `'+name.replace('`','``')+'`')
            row=cur.fetchone();emit({'kind':'trigger','sql':row['SQL Original Statement']})
        for routine in routines:
            name=routine['ROUTINE_NAME']
            cur.execute('SHOW CREATE PROCEDURE `'+name+'`')
            emit({'kind':'protocol_routine','name':name,'sql':cur.fetchone()['Create Procedure']})
    target.chmod(0o600)
    with target.open('rb') as stream:file_sha256=hashlib.file_digest(stream,'sha256').hexdigest()
    manifest={'created_at':int(time.time()),'database':os.getenv('XIAOBAI_DB_NAME','xiaobai_ds'),
              'counts':counts,'logical_sha256':digest.hexdigest(),'file_sha256':file_sha256}
    (directory/'manifest.json').write_text(json.dumps(manifest,indent=2))
    return manifest


def data_fingerprints(*, columns=None, order_by=None):
    """Hash original business columns in PK order, with bounded row buffering.

    Expired conversation control leases are deliberately excluded: clearing them
    does not change messages, workspaces, checkpoints, outputs or ownership.
    """
    require_offline()
    from . import db
    from pymysql.cursors import SSDictCursor
    result={}
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SHOW FULL TABLES WHERE Table_type=%s',('BASE TABLE',))
        tables=[next(iter(row.values())) for row in cur.fetchall()]
        if columns is not None:tables=[table for table in tables if table in columns]
        for table in tables:
            quoted='`'+table.replace('`','``')+'`'
            cur.execute('SHOW COLUMNS FROM '+quoted)
            fields=[r['Field'] for r in cur.fetchall() if not any(kind in r['Extra'] for kind in ('VIRTUAL GENERATED','STORED GENERATED'))]
            if columns is not None:fields=columns[table]
            elif table=='conversations':fields=[f for f in fields if f not in {'lease','lease_until','director_turn_id','director_cancel_requested'}]
            cur.execute('SHOW INDEX FROM '+quoted)
            indexes={}
            for index_row in cur.fetchall():indexes.setdefault(index_row['Key_name'],[]).append(index_row)
            indexes={name:[row['Column_name'] for row in sorted(rows,key=lambda row:row['Seq_in_index'])]
                     for name,rows in indexes.items()}
            if order_by is not None:primary=order_by[table]
            else:primary=indexes.get('PRIMARY',[])
            order=' ORDER BY '+','.join('`'+f.replace('`','``')+'`' for f in primary) if primary else ''
            ordered_index=next((name for name,index_fields in indexes.items()
                                if index_fields[:len(primary)]==primary),None) if primary else None
            if primary and ordered_index is None:
                raise RuntimeError('No index preserves fingerprint order for '+table+': '+repr(primary))
            hint=' FORCE INDEX (`'+ordered_index.replace('`','``')+'`)' if ordered_index else ''
            select=','.join('`'+f.replace('`','``')+'`' for f in fields)
            digest=hashlib.sha256();count=0
            with connection.cursor(SSDictCursor) as stream:
                try:stream.execute('SELECT '+select+' FROM '+quoted+hint+order)
                except Exception as error:raise RuntimeError('Fingerprint query failed for '+table) from error
                for row in stream:
                    if table=='database_maintenance':
                        row={**row,'state':'open','lease_token':None,'expires_at':None}
                    values=[{'binary_hex':row[f].hex()} if isinstance(row[f],bytes) else row[f] for f in fields]
                    digest.update((json.dumps(values,ensure_ascii=True,default=str,separators=(',',':'))+'\n').encode());count+=1
            result[table]={'columns':fields,'order':primary,'count':count,'sha256':digest.hexdigest()}
    return result


def restore_into_empty(directory):
    """Replay a verified backup into an empty target database; never overwrite."""
    if not _offline.get():raise RuntimeError('Restore requires offline exclusion')
    from . import db
    directory=Path(directory);manifest=json.loads((directory/'manifest.json').read_text());target=directory/'database.jsonl.gz'
    with target.open('rb') as stream:file_sha256=hashlib.file_digest(stream,'sha256').hexdigest()
    if file_sha256!=manifest['file_sha256']:raise RuntimeError('Backup checksum mismatch')
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SHOW TABLES')
        if cur.fetchone():raise RuntimeError('Restore target must be empty')
        with gzip.open(target,'rt') as stream:
            for line in stream:
                record=json.loads(line)
                if record.get('kind')=='protocol_routine':
                    from .v4_schema import TRIGGER_READER
                    if record.get('name')!=TRIGGER_READER:
                        raise RuntimeError('Unknown protocol routine in backup')
                    # SHOW CREATE PROCEDURE uses an unqualified routine name.
                    # Its DATABASE() resolves the restored routine's own schema.
                    cur.execute(record['sql'])
                else:
                    cur.execute(record['sql'])
        for table,count in manifest['counts'].items():
            cur.execute('SELECT COUNT(*) AS n FROM `'+table.replace('`','``')+'`')
            if cur.fetchone()['n']!=count:raise RuntimeError('Restored row count differs: '+table)
    return manifest
