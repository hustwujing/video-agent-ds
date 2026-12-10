"""Host-local database exclusion for offline maintenance and lossless snapshots.

All application MySQL connections hold a shared flock for their entire lifetime.
Offline scripts require stopped writers and hold the exclusive lock. Independent
SQL clients must also be stopped; this is intentionally a single-host operation.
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
import time

from .settings import DATA

_offline = ContextVar('offline_database', default=False)
WRITER_UNITS = tuple('updream-video-ds-' + role + '.service' for role in (
    'api', 'dsh-worker', 'dsh-worker@2', 'dsh-worker@3', 'edit-worker',
    'edit-worker@2', 'generation-worker', 'generation-worker@2',
    'material-indexer@1', 'material-indexer@2', 'model-gateway'))


def lock_path():
    identity=':'.join(os.getenv(k,d) for k,d in (
        ('XIAOBAI_DB_HOST','127.0.0.1'),('XIAOBAI_DB_PORT','13307'),('XIAOBAI_DB_NAME','xiaobai_ds')))
    folder=DATA/'maintenance';folder.mkdir(parents=True,exist_ok=True)
    return folder/(hashlib.sha256(identity.encode()).hexdigest()+'.lock')


def connection_guard():
    if _offline.get():return lambda:None
    handle=lock_path().open('a')
    try:fcntl.flock(handle,fcntl.LOCK_SH|fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close();raise RuntimeError('Database is stopped for offline maintenance') from None
    return handle.close


def require_offline():
    if not _offline.get():raise RuntimeError('Offline maintenance exclusion required')


def require_stopped():
    for unit in WRITER_UNITS:
        result=subprocess.run(['systemctl','show',unit,'--property=ActiveState','--value'],
                              capture_output=True,text=True,check=True)
        if result.stdout.strip() not in {'inactive','failed'}:
            raise RuntimeError('Stop database writers before migration: '+unit)


@contextmanager
def offline(*, test_database=False):
    if _offline.get():yield;return
    if test_database:
        if not os.getenv('XIAOBAI_DB_NAME','').startswith('xiaobai_claim_check_'):
            raise RuntimeError('Disposable database required')
    else:require_stopped()
    with lock_path().open('a') as handle:
        try:fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('Database connection still active; maintenance refused') from None
        token=_offline.set(True)
        try:
            from . import db
            # Also exclude other migrations using this same MySQL database.
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute("SELECT GET_LOCK(CONCAT('updream-offline:',DATABASE()),0) AS acquired")
                if not cur.fetchone()['acquired']:raise RuntimeError('Another migration holds the database lock')
                try:
                    cur.execute('SELECT COUNT(*) AS n FROM information_schema.PROCESSLIST WHERE DB=DATABASE() AND ID<>CONNECTION_ID()')
                    if cur.fetchone()['n']:raise RuntimeError('Other SQL clients remain connected; maintenance refused')
                    yield
                finally:cur.execute("SELECT RELEASE_LOCK(CONCAT('updream-offline:',DATABASE()))")
        finally:_offline.reset(token)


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
                    literals=["X'"+row[f].hex()+"'" if isinstance(row[f],bytes) else connection.escape(row[f]) for f in fields]
                    sql='INSERT INTO '+quoted+'('+fields_sql+') VALUES('+','.join(literals)+')'
                    emit({'kind':'row','sql':sql});count+=1
            counts[table]=count
        cur.execute('SHOW TRIGGERS');triggers=cur.fetchall()
        for trigger in triggers:
            name=trigger['Trigger'];cur.execute('SHOW CREATE TRIGGER `'+name.replace('`','``')+'`')
            row=cur.fetchone();emit({'kind':'trigger','sql':row['SQL Original Statement']})
    target.chmod(0o600)
    with target.open('rb') as stream:file_sha256=hashlib.file_digest(stream,'sha256').hexdigest()
    manifest={'created_at':int(time.time()),'database':os.getenv('XIAOBAI_DB_NAME','xiaobai_ds'),
              'counts':counts,'logical_sha256':digest.hexdigest(),'file_sha256':file_sha256}
    (directory/'manifest.json').write_text(json.dumps(manifest,indent=2))
    return manifest


def data_fingerprints(*, columns=None):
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
            cur.execute('SHOW INDEX FROM '+quoted+" WHERE Key_name='PRIMARY'")
            primary=[r['Column_name'] for r in sorted(cur.fetchall(),key=lambda r:r['Seq_in_index'])]
            order=' ORDER BY '+','.join('`'+f.replace('`','``')+'`' for f in primary) if primary else ''
            select=','.join('`'+f.replace('`','``')+'`' for f in fields)
            digest=hashlib.sha256();count=0
            with connection.cursor(SSDictCursor) as stream:
                stream.execute('SELECT '+select+' FROM '+quoted+order)
                for row in stream:
                    values=[{'binary_hex':row[f].hex()} if isinstance(row[f],bytes) else row[f] for f in fields]
                    digest.update((json.dumps(values,ensure_ascii=True,default=str,separators=(',',':'))+'\n').encode());count+=1
            result[table]={'columns':fields,'count':count,'sha256':digest.hexdigest()}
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
            for line in stream:cur.execute(json.loads(line)['sql'])
        for table,count in manifest['counts'].items():
            cur.execute('SELECT COUNT(*) AS n FROM `'+table.replace('`','``')+'`')
            if cur.fetchone()['n']!=count:raise RuntimeError('Restored row count differs: '+table)
    return manifest
