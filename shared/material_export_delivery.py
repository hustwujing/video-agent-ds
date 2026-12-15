"""SQL-authoritative export handoff. Remote I/O is always outside transactions."""
import re
import time
from urllib.parse import quote
from botocore.exceptions import ClientError

from . import db, material_exports as exports
from .objects import ObjectStore, DOWNLOAD_URL_TTL, storage_access
from .runtime_config import allocation, value

FIELDS = ('id,job_key,state,local_ref,local_upload_id,local_pending,boss_ref,verified,discard,attempts,upload_id,'
          'lease,lease_until,deadline_at,next_at')
FENCE = "id=%s AND lease=%s AND state='running' AND is_deleted=0 AND lease_until>NOW(6) AND deadline_at>NOW(6)"


def local_prefix(key):
    if not re.fullmatch('[a-f0-9]{32}',key):
        raise ValueError('Invalid export identity')
    return 'material-exports/'+key


def reserve(cur, job_key):
    cur.execute('INSERT INTO material_export_transfers(job_key) VALUES(%s)',(job_key,))


def stage_local(job, ref):
    if ref.get('storage') or ref.get('prefix') != local_prefix(job['job_key']):
        raise ValueError('Export staging must use its own local namespace')
    with db.tx() as cur:
        cur.execute("SELECT id FROM material_export_jobs WHERE id=%s AND lease=%s AND status='running' AND is_deleted=0 AND cancel_requested=0 AND lease_until>NOW(6) AND deadline_at>NOW(6) FOR UPDATE",(job['id'],job['lease']))
        if not cur.fetchone():
            raise exports.ExportError('导出执行已停止','export_stopped',409)
        cur.execute("UPDATE material_export_transfers SET local_ref=%s WHERE job_key=%s AND state='packing'",(db.encode(ref),job['job_key']))


def local_upload(job, *, pending, upload_id=None):
    with db.tx() as cur:
        cur.execute("SELECT id FROM material_export_jobs WHERE id=%s AND lease=%s AND status='running' AND lease_until>NOW(6) AND deadline_at>NOW(6) AND cancel_requested=0 FOR UPDATE",(job['id'],job['lease']))
        if not cur.fetchone():raise RuntimeError('Export packing lease lost')
        cur.execute("UPDATE material_export_transfers SET local_pending=%s,local_upload_id=COALESCE(%s,local_upload_id) WHERE job_key=%s AND state='packing'",(int(pending),upload_id,job['job_key']))


def packed(cur, job_key, completed, *, stale=False):
    # Called while holding the original job row. Stale packing children have a
    # fixed wall clock; wait beyond it before deleting their private staging key.
    cur.execute("UPDATE material_export_transfers SET state=IF(local_ref IS NULL,'done','queued'),discard=%s,"
                "next_at=IF(%s OR local_pending=1,NOW(6)+INTERVAL %s SECOND,NOW(6)) WHERE job_key=%s AND state='packing'",
                (int(not completed),int(stale),value('LIBRARY_EXPORT_TIMEOUT_SECONDS')+exports.LEASE_SECONDS,job_key))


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
            # One bounded batch, not one query per expired transfer. Reconcile
            # immutable destination/unfinished multipart before any next PUT.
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


def target(job, ref):
    local=db.decode(job['local_ref'])
    if ref.get('storage')!='bos' or ref['sha256']!=local['sha256'] or ref['size']!=local['size']:
        raise ValueError('Export target content mismatch')
    with db.tx() as cur:
        cur.execute('SELECT boss_ref FROM material_export_transfers WHERE '+FENCE+' FOR UPDATE',(job['id'],job['lease']))
        row=cur.fetchone()
        if not row:
            raise RuntimeError('Export transfer lease lost')
        if row['boss_ref'] and db.decode(row['boss_ref'])!=ref:
            raise RuntimeError('Immutable export destination changed')
        cur.execute('UPDATE material_export_transfers SET boss_ref=%s WHERE id=%s',(db.encode(ref),job['id']))


def multipart(job, upload_id):
    if len(upload_id)>1024:
        raise ValueError('Upload identity exceeds bound')
    with db.tx() as cur:
        cur.execute('UPDATE material_export_transfers SET upload_id=%s WHERE '+FENCE,(upload_id,job['id'],job['lease']))
        if not cur.rowcount:
            raise RuntimeError('Export transfer lease lost')


def verified(job, remote):
    with db.tx() as cur:
        # Fixed ordering: admission guard -> export -> transfer, also used by
        # packing completion. An archive is allowed but does not erase its refs.
        exports.guard(cur)
        cur.execute('SELECT id,status,result_ref FROM material_export_jobs WHERE job_key=%s FOR UPDATE',(job['job_key'],))
        original=cur.fetchone()
        cur.execute('SELECT local_ref,boss_ref FROM material_export_transfers WHERE '+FENCE+' FOR UPDATE',(job['id'],job['lease']))
        row=cur.fetchone()
        if not row or not original or original['status']!='completed':
            return False
        if db.decode(row['boss_ref'])!=remote or db.decode(original['result_ref'])!=db.decode(row['local_ref']):
            raise RuntimeError('Export handoff reference mismatch')
        cur.execute('UPDATE material_export_jobs SET result_ref=%s WHERE id=%s',(db.encode(remote),original['id']))
        cur.execute("UPDATE material_export_transfers SET verified=1,state='queued',attempts=0,next_at=NOW(6),lease=NULL,lease_until=NULL,error=NULL WHERE id=%s",(job['id'],))
        return True


def remove_local(job):
    if not (job['verified'] or job['discard']):
        raise RuntimeError('Unverified export cannot be removed')
    if not heartbeat(job):
        raise RuntimeError('Export cleanup lease lost')
    ref=db.decode(job['local_ref'])
    if not ref or ref.get('storage') or ref.get('prefix')!=local_prefix(job['job_key']):
        raise ValueError('Refusing deletion outside private export namespace')
    store=ObjectStore();key=store.key(ref)
    with storage_access('storage_write'):
        if store.bucket:
            if job['local_pending'] and ref['size']>=64*1024**2 and not job['local_upload_id']:
                # The deployed local S3 does not implement multipart listing.
                # Unknown creation cannot be safely retried or declared cleaned.
                raise RuntimeError('Unknown local multipart creation; retain quota for operator reconciliation')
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
                raise RuntimeError('Local export deletion was not confirmed')
        else:
            (store.local/key).unlink(missing_ok=True)


def finished(job):
    with db.tx() as cur:
        cur.execute("UPDATE material_export_transfers SET state='done',lease=NULL,lease_until=NULL,error=NULL WHERE "+FENCE+' AND (verified=1 OR discard=1)',(job['id'],job['lease']))
        return bool(cur.rowcount)


def error(code):
    return {'code':code,'message':'导出文件仍可下载，后台存储转存暂未完成','phase':'export_delivery',
            'retryable':True,'side_effect_state':'unknown'}


def failed(job, code):
    delay=min(3600,value('LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS')*2**min(job['attempts']-1,7))
    with db.tx() as cur:
        cur.execute("UPDATE material_export_transfers SET state=IF(attempts>=%s,'failed','retry'),next_at=NOW(6)+INTERVAL %s SECOND,error=%s,lease=NULL,lease_until=NULL WHERE "+FENCE,
                    (value('LIBRARY_EXPORT_UPLOAD_ATTEMPTS'),delay,db.encode(error(code)),job['id'],job['lease']))
        return bool(cur.rowcount)


def retry(job_key):
    """Explicit operator retry retains the original local and remote identity."""
    with db.tx() as cur:
        cur.execute("UPDATE material_export_transfers SET state='retry',attempts=0,next_at=NOW(6),error=NULL WHERE job_key=%s AND state='failed' AND is_deleted=0",(job_key,))
        return bool(cur.rowcount)


def signed_download(key, ref, method='GET', store=None):
    store=store or ObjectStore('bos')
    name='素材库导出-'+key[:8]+'.zip'
    url=store.public_client.generate_presigned_url('get_object',Params={
        'Bucket':store.bucket,'Key':store.key(ref),'ResponseContentDisposition':"attachment; filename*=UTF-8''"+quote(name,safe=''),
        'ResponseContentType':'application/zip','ResponseCacheControl':'private, no-store'},ExpiresIn=DOWNLOAD_URL_TTL,HttpMethod=method)
    return url,int(time.time())+DOWNLOAD_URL_TTL
