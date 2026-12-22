"""Independent bounded export workers hosted by each identical media service."""
from contextlib import contextmanager
import fcntl
import hashlib
from .error_diagnostics import boundary_error, boundary_detail, report
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Thread
import time
from zipfile import ZipFile, ZipInfo, ZIP_STORED

from . import db, material_exports as exports
from .errors import OperationError
from .materials import MaterialError, private_ref, store as material_store
from .objects import ObjectStore, digest
from .runtime_config import allocation, value
from .settings import DATA
from .storage_budget import require_space

log = logging.getLogger(__name__)
ROOT = DATA / 'material-exports'


@contextmanager
def workspace(*, reservation=None):
    """Cross-process disk reservations, with kernel locks as liveness authority.

    This private root contains only our scratch directories. At most 128 entries
    are examined per allocation. Crash leftovers are reclaimed only after taking
    their exclusive file lock; neither another export nor original objects move.
    """
    ROOT.mkdir(parents=True, exist_ok=True)
    # Keep a conservative scratch reservation for ZIP, source metadata and
    # temporary files, including the optional local fixture used by tests.
    needed = reservation if reservation is not None else 3*(value('LIBRARY_EXPORT_MAX_BYTES') + value('LIBRARY_MAX_ITEMS')*2048 + 1024**2)
    with (ROOT / '.gate').open('a') as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        reserved = 0
        seen = 0
        with os.scandir(ROOT) as entries:
            for entry in entries:
                if not entry.name.startswith('export-') or not entry.is_dir(follow_symlinks=False):
                    continue
                seen += 1
                if seen > 128:
                    raise exports.ExportError('导出暂存区需要清理，请稍后重试', 'export_storage_busy', 503)
                folder = Path(entry.path)
                with (folder / '.lease').open('a+') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raw = lock.read(1024)
                        reserved += int(raw) if raw else needed
                    else:
                        shutil.rmtree(folder)
        require_space(ROOT, reserved + needed)
        folder = Path(tempfile.mkdtemp(prefix='export-', dir=ROOT))
        lock = (folder / '.lease').open('w+')
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write(str(needed))
        lock.flush()
    try:
        yield folder, lock.fileno()
    finally:
        # Child inherits the same locked file descriptor, so a parent crash
        # cannot make the scratch directory available while that child lives.
        shutil.rmtree(folder, ignore_errors=True)
        lock.close()


def build(job, folder):
    store = ObjectStore()
    # Reuse one bounded client for the immutable library across every batch.
    originals = material_store() if store.bucket else store
    archive = folder / 'materials.zip'
    manifest = folder / 'manifest.jsonl'
    after, count, byte_count = 0, 0, 0
    next_progress = 0.
    with ZipFile(archive, 'w', compression=ZIP_STORED, allowZip64=True) as output, manifest.open('w', encoding='utf-8') as listing:
        listing.write(json.dumps({'format': 'updream.material-export/v1', 'revision': job['revision'], 'scope': job['scope'], 'total': job['total']}, ensure_ascii=False)+'\n')
        while True:
            if after:
                # The previous page transaction and connection have closed.
                # Even tiny packages cannot turn pagination into a hot DB loop.
                time.sleep(value('LIBRARY_EXPORT_BATCH_PAUSE_MS')/1000)
            rows, cursor = exports.source_page(job, after)
            if cursor is None:
                break
            after = cursor
            for row in rows:
                try:
                    ref = private_ref(db.decode(row['package_ref']))
                except MaterialError as error:
                    raise exports.ExportError('素材原包的校验信息不完整，导出未完成', 'export_source_invalid', 409) from error
                if byte_count + ref['size'] > value('LIBRARY_EXPORT_MAX_BYTES'):
                    raise exports.ExportError('素材总大小超过单次导出容量，请分批选择素材', 'export_too_large', 413)
                name = exports.archive_name(row)
                sha = hashlib.sha256()
                read = 0
                info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = ZIP_STORED
                with output.open(info, 'w', force_zip64=True) as target:
                    for block in originals.iter_bytes(ref, 0, ref['size']-1):
                        read += len(block)
                        if read > ref['size']:
                            raise exports.ExportError('素材原包大小不匹配', 'export_source_corrupt', 409)
                        sha.update(block)
                        target.write(block)
                        if time.monotonic() >= next_progress:
                            exports.progress(job, count, byte_count+read)
                            next_progress = time.monotonic()+5
                if read != ref['size'] or sha.hexdigest() != ref['sha256']:
                    raise exports.ExportError('素材原包校验失败，未生成可下载导出包', 'export_source_corrupt', 409)
                count += 1
                byte_count += read
                if count > job['total'] or count > value('LIBRARY_MAX_ITEMS'):
                    raise exports.ExportError('素材版本快照数量不一致，导出未完成', 'export_snapshot_mismatch', 409)
                listing.write(json.dumps({'path': name, 'id': row['item_key'], 'kind': row['kind'], 'title': row['title'],
                                          'version': row['item_version'], 'size': read, 'sha256': sha.hexdigest()}, ensure_ascii=False)+'\n')
            if time.monotonic() >= next_progress:
                exports.progress(job, count, byte_count)
                next_progress = time.monotonic()+5
        if count != job['total']:
            raise exports.ExportError('素材版本快照不完整，未生成部分成功的导出包', 'export_snapshot_mismatch', 409)
        listing.flush()
        # Fixed timestamp makes repeated packaging of an unchanged snapshot
        # byte-identical, including the manifest, for content-addressed storage.
        info = ZipInfo('manifest.jsonl', date_time=(1980, 1, 1, 0, 0, 0))
        with output.open(info, 'w', force_zip64=True) as target, manifest.open('rb') as source:
            shutil.copyfileobj(source, target, 1024*1024)
    exports.progress(job, count, byte_count, 'publishing')
    with db.tx() as cur:
        exports.check_revocations(cur, job)
    from .material_export_delivery import local_prefix, stage_local
    ref = {**digest(archive), 'prefix':local_prefix(job['job_key'])}
    stage_local(job,ref)
    publish_local(job,archive,ref)
    # The private object is the only delivered copy. A successful PUT and
    # matching HEAD alone cannot prove those bytes survived publication.
    store.verify_size(ref)
    sha = hashlib.sha256()
    received = 0
    for block in store.iter_bytes(ref, 0, ref['size'] - 1):
        received += len(block)
        sha.update(block)
    if received != ref['size'] or sha.hexdigest() != ref['sha256']:
        raise exports.ExportError('导出包校验失败，未发布下载', 'export_result_corrupt', 409)
    exports.progress(job, count, byte_count, 'publishing')
    (folder / 'result.json').write_text(json.dumps({'ref': ref}), encoding='utf-8')


def publish_local(job,archive,ref):
    """Persist the multipart identity before sending any part of the archive."""
    from .material_export_delivery import local_upload
    from .objects import storage_access
    store=ObjectStore(retry_attempts=0)
    if not store.bucket:
        store.prefix=ref['prefix']
        if store.put(archive)!=ref:raise RuntimeError('Export staging digest changed')
        return
    key=store.key(ref);local_upload(job,pending=True)
    with storage_access('storage_write'),archive.open('rb') as source:
        if ref['size']<64*1024**2:
            store.client.put_object(Bucket=store.bucket,Key=key,Body=source,ContentLength=ref['size'],ContentType='application/zip')
        else:
            result=store.client.create_multipart_upload(Bucket=store.bucket,Key=key,ContentType='application/zip')
            upload_id=result['UploadId'];local_upload(job,pending=True,upload_id=upload_id)
            parts=[]
            part_size=max(64*1024**2,((ref['size']+9999)//10000+1024**2-1)//1024**2*1024**2)
            while block:=source.read(part_size):
                part=store.client.upload_part(Bucket=store.bucket,Key=key,UploadId=upload_id,PartNumber=len(parts)+1,Body=block)
                parts.append({'PartNumber':len(parts)+1,'ETag':part['ETag']})
            store.client.complete_multipart_upload(Bucket=store.bucket,Key=key,UploadId=upload_id,MultipartUpload={'Parts':parts})
    local_upload(job,pending=False)


def child(folder, parent):
    # A crashed supervisor must not leave a remote transfer or scratch writer
    # alive. Both a hard wall clock and parent-death monitoring apply even when
    # the storage SDK is stuck inside a blocking read.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
    signal.alarm(value('LIBRARY_EXPORT_TIMEOUT_SECONDS'))
    def watch_parent():
        while os.getppid() == parent:
            time.sleep(.5)
        os._exit(125)
    Thread(target=watch_parent, daemon=True).start()
    job = json.loads((folder / 'job.json').read_text())
    try:
        build(job, folder)
    except Exception as error:
        failure = error.public() if isinstance(error, exports.ExportError) else exports.failure('export_storage_failed', '读取或保存素材包失败，请稍后重新创建导出任务')
        (folder / 'result.json').write_text(json.dumps({'error': failure, 'boundary':boundary_error(error)}), encoding='utf-8')
        log.warning('Export child failed: %s', type(error).__name__)


def observe_stage(job, phase, outcome, evidence=None):
    """Observe the original attempt. A committed write still needs SQL status verification."""
    try:
        from . import telemetry
        attempt = hashlib.sha256(job['lease'].encode()).hexdigest()[:32]
        telemetry.event('material.export.stage', job_id=job['job_key'], call_id=attempt,
                        phase=phase, outcome=outcome,
                        **({'boundary':boundary_detail(evidence)} if outcome == 'failed' and evidence else {}))
    except Exception:
        # Observability must never trigger a second finish or another transfer.
        return


def execute(job, stopping):
    from .process import run
    next_heartbeat = 0.
    def check():
        nonlocal next_heartbeat
        if stopping.is_set():
            raise exports.ExportError('服务维护中，导出已停止，请重新创建任务', 'export_interrupted', 409)
        if time.monotonic() >= next_heartbeat:
            if not exports.heartbeat(job):
                raise exports.ExportError('导出已取消或执行已过期', 'export_stopped', 409)
            next_heartbeat = time.monotonic()+5
    evidence = {}
    observed = 'failed'
    observe_stage(job, 'pack', 'started')
    try:
        check()
        with workspace() as (folder, lease_fd):
            # Only fields used by the child, no credentials or owner information.
            payload = {key: job[key] for key in ('id', 'job_key', 'lease', 'scope', 'selection', 'revision', 'upper_item_id', 'revocation_id', 'total')}
            (folder / 'job.json').write_text(json.dumps(payload), encoding='utf-8')
            check()
            result = run([sys.executable, '-m', 'shared.material_export_worker', str(folder), str(os.getpid())],
                         timeout=value('LIBRARY_EXPORT_TIMEOUT_SECONDS'), check=check, pass_fds=(lease_fd,),
                         on_stderr=lambda _: None, output_limit=256*1024)
            check()
            if result.returncode:
                evidence = boundary_detail({'returncode':result.returncode})
            if result.returncode or not (folder / 'result.json').is_file():
                raise exports.ExportError('导出进程中断，请重新创建任务', 'export_interrupted', 409)
            if (folder / 'result.json').stat().st_size > 16384:
                raise RuntimeError('Export result exceeds bound')
            outcome = json.loads((folder / 'result.json').read_text())
        if outcome.get('error'):
            evidence = boundary_detail(outcome.get('boundary'))
        accepted = exports.finish(job, outcome.get('ref'), outcome.get('error'))
        if accepted and outcome.get('ref') and not outcome.get('error'):
            observed = 'committed'
        from .material_export_delivery_worker import wake
        wake.set()
    except Exception as error:
        evidence = {**boundary_error(error), **evidence}
        if isinstance(error, subprocess.TimeoutExpired):
            failure = exports.failure('export_timeout', '导出超时，请缩小范围后重新创建任务')
        elif isinstance(error, exports.ExportError):
            failure = error.public()
        elif isinstance(error, OperationError):
            failure = error.failure.public()
            failure['retryable'] = False
        else:
            failure = exports.failure('export_unavailable', '导出暂不可用，请稍后重新创建任务；素材原件不受影响')
        log.warning('Export execution failed: %s', type(error).__name__)
        exports.finish(job, error=failure)
    finally:
        observe_stage(job, 'pack', observed, evidence)


def loop(stopping):
    while not stopping.is_set():
        try:
            job = exports.claim()
            if job:
                execute(job, stopping)
                continue
        except Exception as error:
            report("material.export.scheduler.failed",level=logging.ERROR,phase="pack",
                   boundary=boundary_error(error))
            log.warning('Export scheduler failed')
        stopping.wait(5)


def start(stopping):
    threads = []
    count = allocation('CLUSTER_LIBRARY_EXPORT_SLOTS', 'MEDIA_WORKER_COUNT')
    for _ in range(count):
        thread = Thread(target=loop, args=(stopping,), name='material-export', daemon=True)
        thread.start()
        threads.append(thread)
    from .material_export_delivery_worker import start as start_delivery
    threads.extend(start_delivery(stopping))
    return threads


if __name__ == '__main__':
    child(Path(sys.argv[1]), int(sys.argv[2]))
