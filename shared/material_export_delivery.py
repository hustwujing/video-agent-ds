"""Private export publication and cleanup of failed attempts. Remote I/O is always outside transactions."""
import os
import re
from botocore.exceptions import ClientError

from . import db, material_exports as exports
from .objects import ObjectStore, storage_access
from .runtime_config import allocation, value

FIELDS = ('id,job_key,state,local_ref,local_upload_id,local_pending,verified,discard,attempts,'
          'lease,lease_until,deadline_at,next_at')
FENCE = "id=%s AND lease=%s AND state='running' AND is_deleted=0 AND lease_until>NOW(6) AND deadline_at>NOW(6)"


def local_prefix(key):
    if not re.fullmatch('[a-f0-9]{32}',key):
        raise ValueError('Invalid export identity')
    root = os.getenv('XIAOBAI_BOS_PREFIX', '').strip('/') if os.getenv('XIAOBAI_BOS_BUCKET') else ''
    if root and not re.fullmatch(r'[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*', root):
        raise ValueError('Invalid export namespace')
    return (root+'/' if root else '')+'material-exports/v2/'+key


def private_export(key, ref):
    return (type(ref) is dict and ref.keys() == {'prefix', 'sha256', 'size'}
            and ref['prefix'] == local_prefix(key)
            and type(ref['size']) is int and 0 < ref['size'] < 2**63
            and type(ref['sha256']) is str and bool(re.fullmatch('[a-f0-9]{64}', ref['sha256'])))


def reserve(cur, job_key):
    cur.execute('INSERT INTO material_export_transfers(job_key) VALUES(%s)',(job_key,))


def stage_local(job, ref):
    if not private_export(job['job_key'], ref):
        raise ValueError('Export staging must use its own local namespace')
    with db.tx() as cur:
        cur.execute("SELECT id FROM material_export_jobs WHERE id=%s AND lease=%s AND status='running' AND is_deleted=0 AND cancel_requested=0 AND lease_until>NOW(6) AND deadline_at>NOW(6) FOR UPDATE",(job['id'],job['lease']))
        if not cur.fetchone():
            raise exports.ExportError('导出执行已停止','export_stopped',409)
        cur.execute("UPDATE material_export_transfers SET local_ref=%s WHERE job_key=%s AND state='packing' AND is_deleted=0 AND local_ref IS NULL",(db.encode(ref),job['job_key']))
        if not cur.rowcount:
            raise RuntimeError('Export staging identity unavailable')


def local_upload(job, *, pending, upload_id=None):
    with db.tx() as cur:
        cur.execute("SELECT id FROM material_export_jobs WHERE id=%s AND lease=%s AND status='running' AND lease_until>NOW(6) AND deadline_at>NOW(6) AND cancel_requested=0 FOR UPDATE",(job['id'],job['lease']))
        if not cur.fetchone():raise RuntimeError('Export packing lease lost')
        cur.execute("UPDATE material_export_transfers SET local_pending=%s,local_upload_id=COALESCE(%s,local_upload_id) WHERE job_key=%s AND state='packing' AND is_deleted=0",(int(pending),upload_id,job['job_key']))
        if not cur.rowcount:
            raise RuntimeError('Export staging identity unavailable')


def packed(cur, job_key, ref):
    # Called under the job lock. A failed publication never consumes the
    # successful object's identity and a successful one never becomes cleanup work.
    if ref is not None:
        if not private_export(job_key, ref):
            raise ValueError('Invalid private export identity')
        cur.execute("UPDATE material_export_transfers SET state='done',verified=1 "
                    "WHERE job_key=%s AND state='packing' AND is_deleted=0 AND discard=0 "
                    "AND local_pending=0 AND local_ref=CAST(%s AS JSON)", (job_key,db.encode(ref)))
    else:
        cur.execute("UPDATE material_export_transfers SET state=IF(local_ref IS NULL,'done','queued'),discard=1,"
                    "next_at=IF(local_pending=1,NOW(6)+INTERVAL %s SECOND,NOW(6)) "
                    "WHERE job_key=%s AND state='packing' AND is_deleted=0 AND verified=0",
                    (value('LIBRARY_EXPORT_TIMEOUT_SECONDS')+exports.LEASE_SECONDS,job_key))
    if not cur.rowcount:
        raise RuntimeError('Export staging state changed')


def retained(cur):
    cur.execute('SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_retained) WHERE retained=1 ORDER BY id LIMIT %s',
                (value('LIBRARY_EXPORT_QUEUE_LIMIT')+1,))
    return len(cur.fetchall())


def claim():
    with db.tx() as cur:
        # Retry/cleanup deadlines and expired leases are both durable wakeups.
        # The probe is advisory; never reuse it as a claim or capacity decision.
        cur.execute('(SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_ready) WHERE ready=1 AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1) UNION ALL '
                    "(SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_lease) WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1)")
        if not cur.fetchall():
            return None
        exports.guard(cur)
        cur.execute("SELECT id,attempts FROM material_export_transfers FORCE INDEX(idx_export_transfer_lease) WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 64")
        expired=cur.fetchall()
        if expired:
            # One bounded batch, not one query per expired transfer. Only cleanup
            # of the original failed attempt may be resumed.
            cur.execute("UPDATE material_export_transfers SET state=IF(attempts>=%s,'failed','retry'),lease=NULL,lease_until=NULL,next_at=NOW(6)+INTERVAL %s SECOND,error=%s WHERE id IN ("+
                        ','.join(['%s']*len(expired))+')',
                        (value('LIBRARY_EXPORT_UPLOAD_ATTEMPTS'),value('LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS'),db.encode(error('export_upload_interrupted')),*(row['id'] for row in expired)))
        slots=allocation('CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS','MEDIA_WORKER_COUNT')*value('MEDIA_WORKER_COUNT')
        cur.execute("SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_state) WHERE state='running' AND is_deleted=0 ORDER BY id LIMIT %s",(slots+1,))
        if len(cur.fetchall())>=slots:
            return None
        cur.execute('SELECT '+FIELDS+' FROM material_export_transfers FORCE INDEX(idx_export_transfer_ready) WHERE ready=1 AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1 FOR UPDATE')
        row=cur.fetchone()
        if not row:
            return None
        token=db.ident()
        cur.execute("UPDATE material_export_transfers SET state='running',attempts=attempts+1,lease=%s,lease_until=NOW(6)+INTERVAL %s SECOND,deadline_at=NOW(6)+INTERVAL %s SECOND WHERE id=%s",
                    (token,exports.LEASE_SECONDS,value('LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS'),row['id']))
        cur.execute('SELECT '+FIELDS+' FROM material_export_transfers WHERE id=%s',(row['id'],))
        return cur.fetchone()


def heartbeat(job):
    with db.tx() as cur:
        cur.execute('UPDATE material_export_transfers SET lease_until=NOW(6)+INTERVAL %s SECOND WHERE '+FENCE,
                    (exports.LEASE_SECONDS,job['id'],job['lease']))
        return bool(cur.rowcount)


def remove_local(job):
    if job['verified'] or not job['discard']:
        raise RuntimeError('Only failed export objects can be removed')
    ref=db.decode(job['local_ref'])
    if not private_export(job['job_key'], ref):
        raise ValueError('Refusing deletion outside private export namespace')
    # The child may delete exactly the SQL-authorized attempt, even if its
    # scratch handoff was stale or damaged. No object I/O under this lock.
    with db.tx() as cur:
        cur.execute('SELECT job_key,local_ref,local_pending,local_upload_id FROM material_export_transfers WHERE '
                    +FENCE+' AND verified=0 AND discard=1', (job['id'],job['lease']))
        row=cur.fetchone()
    if (not row or row['job_key'] != job['job_key'] or db.decode(row['local_ref']) != ref
            or row['local_pending'] != job['local_pending'] or row['local_upload_id'] != job['local_upload_id']):
        raise RuntimeError('Export cleanup identity or lease lost')
    store=ObjectStore(retry_attempts=0);key=store.key(ref)
    with storage_access('storage_write'):
        if store.bucket:
            if job['local_pending'] and ref['size']>=64*1024**2 and not job['local_upload_id']:
                # Do not assume permission to list unfinished BOSS uploads.
                # Unknown creation cannot be safely retried or declared cleaned.
                raise RuntimeError('Unknown private multipart creation; retain quota for operator reconciliation')
            if job['local_pending'] and job['local_upload_id']:
                try:
                    store.client.abort_multipart_upload(Bucket=store.bucket,Key=key,UploadId=job['local_upload_id'])
                except ClientError as error:
                    if str(error.response.get('Error',{}).get('Code')) not in {'404','NoSuchUpload','NotFound'}:raise
            store.client.delete_object(Bucket=store.bucket,Key=key)
            try:
                store.client.head_object(Bucket=store.bucket,Key=key)
            except ClientError as error:
                if str(error.response.get('Error',{}).get('Code')) not in {'404','NoSuchKey','NotFound'}:
                    raise
            else:
                raise RuntimeError('Private export deletion was not confirmed')
        else:
            (store.local/key).unlink(missing_ok=True)


def finished(job):
    with db.tx() as cur:
        cur.execute("UPDATE material_export_transfers SET state='done',lease=NULL,lease_until=NULL,error=NULL WHERE "+FENCE+' AND verified=0 AND discard=1',(job['id'],job['lease']))
        return bool(cur.rowcount)


def error(code):
    return {'code':code,'message':'本次导出未交付，临时文件清理尚未完成','phase':'export_delivery',
            'retryable':True,'side_effect_state':'unknown'}


def failed(job, code):
    delay=min(3600,value('LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS')*2**min(job['attempts']-1,7))
    with db.tx() as cur:
        cur.execute("UPDATE material_export_transfers SET state=IF(attempts>=%s,'failed','retry'),next_at=NOW(6)+INTERVAL %s SECOND,error=%s,lease=NULL,lease_until=NULL WHERE "+FENCE,
                    (value('LIBRARY_EXPORT_UPLOAD_ATTEMPTS'),delay,db.encode(error(code)),job['id'],job['lease']))
        return bool(cur.rowcount)


def retry(job_key):
    """Operator retry for the same failed, unpublished export only."""
    with db.tx() as cur:
        cur.execute("UPDATE material_export_transfers SET state='retry',attempts=0,next_at=NOW(6),error=NULL WHERE job_key=%s AND state='failed' AND is_deleted=0 AND discard=1 AND verified=0",(job_key,))
        return bool(cur.rowcount)
