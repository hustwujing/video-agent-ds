"""Bounded independent BOSS handoff; resumable SQL intent and immutable identity."""
import hashlib
from .error_diagnostics import boundary_error, boundary_detail, report
import json
import logging
import os
from pathlib import Path
import signal
import sys
from threading import Event, Thread
import time

from botocore.exceptions import ClientError

from . import db, material_export_delivery as delivery
from .objects import ObjectStore, storage_access
from .runtime_config import allocation, value

log=logging.getLogger(__name__)
wake=Event()
PART_BYTES=64*1024**2


def missing(error):
    return isinstance(error,ClientError) and str(error.response.get('Error',{}).get('Code')) in {'NoSuchKey','404','NotFound'}


def reconcile_multipart(store, ref):
    # No bucket-wide listing: exact owned key prefix, at most two outstanding
    # uploads. Unknown creation receipts are reconciled here, never blind replayed.
    key=store.key(ref)
    result=store.client.list_multipart_uploads(Bucket=store.bucket,Prefix=key,MaxUploads=2)
    rows=result.get('Uploads',[])
    if result.get('IsTruncated') or len(rows)>2 or any(row['Key']!=key for row in rows):
        raise RuntimeError('Export multipart reconciliation exceeds bound')
    for row in rows:
        try:
            store.client.abort_multipart_upload(Bucket=store.bucket,Key=key,UploadId=row['UploadId'])
        except ClientError as error:
            if error.response.get('Error',{}).get('Code')!='NoSuchUpload':
                raise


def verify_remote(store, ref):
    try:
        head=store.client.head_object(Bucket=store.bucket,Key=store.key(ref))
    except ClientError as error:
        if missing(error):
            return False
        raise
    if head['ContentLength']!=ref['size']:
        raise RuntimeError('BOSS export size mismatch; keep local copy')
    sha=hashlib.sha256();count=0
    if ref['size']:
        for block in store.iter_bytes(ref,0,ref['size']-1):
            count+=len(block);sha.update(block)
    if count!=ref['size'] or sha.hexdigest()!=ref['sha256']:
        raise RuntimeError('BOSS export digest mismatch; keep local copy')
    return True


def upload(job):
    # Multipart creation has no caller-supplied idempotency token. Disable SDK
    # automatic retries; the persisted scheduler reconciles unknown outcomes.
    local=db.decode(job['local_ref']);store=ObjectStore('bos',retry_attempts=0)
    remote=db.decode(job['boss_ref']) if job['boss_ref'] else {
        'sha256':local['sha256'],'size':local['size'],'storage':'bos',
        'prefix':(store.prefix+'/' if store.prefix else '')+'material-exports/'+job['job_key']}
    delivery.target(job,remote)
    key=store.key(remote)
    # All transfers are immutable, per-export, same-byte retries. Before any new
    # PUT, reconcile unknown completed object and any unfinished multipart IDs.
    with storage_access('storage_write'):
        reconcile_multipart(store,remote)
        if verify_remote(store,remote):
            return remote
        result=store.client.create_multipart_upload(Bucket=store.bucket,Key=key,ContentType='application/zip',Metadata={'sha256':remote['sha256']})
        upload_id=result['UploadId']
        delivery.multipart(job,upload_id)
        # <= 10,000 parts even at the configured 1 TiB maximum, <= 112 MiB per
        # part. One serial request per slot; no SDK thread or buffer multiplier.
        part_size=max(PART_BYTES,((local['size']+9999)//10000+1024**2-1)//1024**2*1024**2)
        parts=[];pending=bytearray();sha=hashlib.sha256();count=0
        def send_part():
            number=len(parts)+1
            result=store.client.upload_part(Bucket=store.bucket,Key=key,UploadId=upload_id,PartNumber=number,Body=bytes(pending))
            parts.append({'PartNumber':number,'ETag':result['ETag']})
            pending.clear()
        for block in ObjectStore().iter_bytes(local,0,local['size']-1):
            sha.update(block);count+=len(block)
            offset=0
            while offset<len(block):
                amount=min(part_size-len(pending),len(block)-offset)
                pending.extend(block[offset:offset+amount]);offset+=amount
                if len(pending)==part_size:
                    send_part()
        if pending:
            send_part()
        if count!=local['size'] or sha.hexdigest()!=local['sha256']:
            raise RuntimeError('Local export changed during upload')
        if not delivery.heartbeat(job):
            raise RuntimeError('Export upload lease lost before multipart completion')
        store.client.complete_multipart_upload(Bucket=store.bucket,Key=key,UploadId=upload_id,MultipartUpload={'Parts':parts})
        if not verify_remote(store,remote):
            raise RuntimeError('Completed BOSS export unavailable')
    return remote


def child(folder,parent):
    signal.signal(signal.SIGALRM,lambda *_:os._exit(124))
    signal.alarm(value('LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS'))
    def watch():
        while os.getppid()==parent:time.sleep(.5)
        os._exit(125)
    Thread(target=watch,daemon=True).start()
    job=json.loads((folder/'job.json').read_text())
    try:
        if job['verified'] or job['discard']:
            delivery.remove_local(job);outcome={'cleaned':True}
        else:
            outcome={'ref':upload(job)}
    except Exception as error:
        # Never serialize SDK exception text or signed URLs to user records/logs.
        log.warning('Export delivery child failed: %s',type(error).__name__)
        outcome={'error':'export_delivery_failed','boundary':boundary_error(error)}
    (folder/'result.json').write_text(json.dumps(outcome))


def execute(job,stopping):
    from .material_export_worker import observe_stage, workspace
    from .process import run
    next_heartbeat=0.
    def check():
        nonlocal next_heartbeat
        if stopping.is_set():
            raise RuntimeError('Export delivery stopping')
        if time.monotonic()>=next_heartbeat:
            if not delivery.heartbeat(job):
                raise RuntimeError('Export delivery lease lost')
            next_heartbeat=time.monotonic()+5
    phase = 'cleanup' if job['verified'] or job['discard'] else 'transfer'
    evidence = {}
    observed = 'failed'
    observe_stage(job, phase, 'started')
    try:
        check()
        with workspace(reservation=1024**2) as (folder,lease_fd):
            payload={key:job[key] for key in ('id','job_key','lease','local_ref','local_upload_id','local_pending','boss_ref','verified','discard','attempts','upload_id')}
            (folder/'job.json').write_text(json.dumps(payload))
            result=run([sys.executable,'-m','shared.material_export_delivery_worker',str(folder),str(os.getpid())],
                       timeout=value('LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS'),check=check,pass_fds=(lease_fd,),
                       on_stderr=lambda _:None,output_limit=128*1024)
            check()
            if result.returncode:
                evidence = boundary_detail({'returncode':result.returncode})
            path=folder/'result.json'
            if result.returncode or not path.is_file() or path.stat().st_size>16384:
                raise RuntimeError('Export delivery subprocess interrupted')
            outcome=json.loads(path.read_text())
        if outcome.get('cleaned'):
            if delivery.finished(job):
                observed = 'committed'
        elif outcome.get('ref'):
            if delivery.verified(job,outcome['ref']):
                observed = 'committed'
        else:
            evidence = boundary_detail(outcome.get('boundary'))
            delivery.failed(job,outcome.get('error','export_delivery_failed'))
    except Exception as error:
        evidence = {**boundary_error(error), **evidence}
        log.warning('Export delivery execution failed: %s',type(error).__name__)
        delivery.failed(job,'export_delivery_interrupted')
    finally:
        observe_stage(job, phase, observed, evidence)


def loop(stopping):
    while not stopping.is_set():
        try:
            job=delivery.claim()
            if job:
                execute(job,stopping)
                continue
        except Exception as error:
            report("material.export.scheduler.failed",level=logging.ERROR,phase="delivery",
                   boundary=boundary_error(error))
            log.warning('Export delivery scheduler failed')
        wake.wait(5);wake.clear()


def start(stopping):
    threads=[]
    for _ in range(allocation('CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS','MEDIA_WORKER_COUNT')):
        thread=Thread(target=loop,args=(stopping,),name='export-delivery',daemon=True)
        thread.start();threads.append(thread)
    return threads


if __name__=='__main__':child(Path(sys.argv[1]),int(sys.argv[2]))
