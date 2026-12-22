"""One admitted attachment, a bounded spool and one asynchronous BOSS PUT."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from functools import partial
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from time import monotonic

from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from shared import direct_storage
from shared.error_diagnostics import exception_details, report
from shared.errors import Failure, OperationError
from shared.objects import CHUNK, ObjectStore
from shared.runtime_config import allocation, api_capacity, value
from shared.storage_budget import require_space


# Additional admission within the existing ordinary request and SQL limits.
# One local operation per upload. Neither HTTP leg holds a thread while waiting.
_LIMIT = min(api_capacity() - allocation('CLUSTER_API_RESERVED_REQUESTS','API_INSTANCE_COUNT'),
             allocation('CLUSTER_API_DB_CONNECTION_LIMIT','API_INSTANCE_COUNT')
             - allocation('CLUSTER_API_DB_CONTROL_RESERVED','API_INSTANCE_COUNT'))
_SLOTS = BoundedSemaphore(_LIMIT)
_POOL = ThreadPoolExecutor(max_workers=_LIMIT, thread_name_prefix='api-attachment')


async def run_local(func, /, *args, **kwargs):
    """Drain a running file operation or transaction before resource cleanup, even on shutdown."""
    work = _POOL.submit(copy_context().run, partial(func, *args, **kwargs))
    future = asyncio.wrap_future(work)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not future.cancelled() and (error := future.exception()) is not None:
            report('attachment.local_failed_during_cancel', **exception_details(error))
        raise


def _declared(request, maximum):
    raw = [v for k,v in request.scope.get('headers', ()) if k.lower() == b'content-length']
    if not raw:
        return None
    if len(raw) != 1 or not raw[0].isdigit() or len(raw[0]) > 20:
        raise HTTPException(400, '文件长度格式无效')
    size = int(raw[0])
    if size > maximum:
        raise HTTPException(413, '素材过大')
    return size


def _open(stack, root, maximum):
    require_space(root, maximum)
    folder = stack.enter_context(TemporaryDirectory(prefix='attachment-', dir=root))
    path = Path(folder) / 'body'
    return path, stack.enter_context(path.open('xb'))


def _write(file, digest, block):
    if file.write(block) != len(block):
        raise OSError('incomplete attachment write')
    digest.update(block)


def _store(stack):
    # Do not allow boto3 credential discovery to contact an instance metadata service.
    if os.getenv('XIAOBAI_BOS_BUCKET') and not (os.getenv('XIAOBAI_BOS_ACCESS_KEY_ID') and os.getenv('XIAOBAI_BOS_SECRET_ACCESS_KEY')):
        raise ValueError('fixed private storage credentials required')
    store = ObjectStore.attachments()
    if store.profile is not None or store.prefix or store.bucket != os.getenv('XIAOBAI_BOS_BUCKET'):
        raise ValueError('attachment store mismatch')
    if store.bucket:
        stack.callback(store.client.close)
    return store


async def _archive(stack, path, ref):
    timeout = value('TRANSFER_SECONDS')
    deadline = monotonic() + timeout
    async with asyncio.timeout(timeout):
        store = await run_local(_store, stack)
        if store.bucket:
            await direct_storage.transfer(store, 'PUT', ref, path, deadline, attachment=True, local=run_local)
        else:
            # Isolated tests only. The service refuses startup without a shared bucket.
            if await run_local(store.put, path, expected=ref) != ref:
                raise OSError('private attachment identity changed')


async def _receive(request, root, maximum):
    declared = _declared(request, maximum)
    stack = ExitStack()
    size = 0
    digest = hashlib.sha256()
    stage = 'receive'
    try:
        async with asyncio.timeout(value('API_UPLOAD_SECONDS')):
            path, file = await run_local(_open, stack, root, maximum)
            async for chunk in request.stream():
                size += len(chunk)
                if size > maximum:
                    raise HTTPException(413, '素材过大')
                if declared is not None and size > declared:
                    raise HTTPException(400, '文件长度不匹配')
                for start in range(0, len(chunk), CHUNK):
                    await run_local(_write, file, digest, memoryview(chunk)[start:start + CHUNK])
            if declared is not None and size != declared:
                raise HTTPException(400, '文件长度不匹配')
            await run_local(file.close)
        stage = 'archive'
        ref = {'sha256':digest.hexdigest(), 'size':size}
        await _archive(stack, path, ref)
        return ref
    except (HTTPException, OperationError):
        raise
    except ClientDisconnect:
        raise HTTPException(400, '文件传输已中断') from None
    except Exception as error:
        report('attachment.storage_failed', upload_stage=stage, object_bytes=size, **exception_details(error))
        if stage == 'receive' and isinstance(error, TimeoutError):
            raise HTTPException(408, '接收素材超时，请检查网络后重试') from None
        raise HTTPException(503, Failure('storage_write_failed', '文件归档失败，附件尚未登记',
                                         'storage_write', '保留原文件并使用排查编号核对存储状态',
                                         False, 'unknown' if stage == 'archive' else 'none'),
                            headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS'))}) from None
    finally:
        try:
            await run_local(stack.close)
        except Exception as error:
            report('attachment.cleanup_failed', **exception_details(error))


async def accept(request, *, root, maximum, check_owner, publish):
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(503, Failure('api_upload_capacity', '附件上传名额暂满，本次文件尚未接收',
                                         'admission','请稍后再上传',True),
                            headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS'))})
    try:
        await run_local(check_owner)
        ref = await _receive(request, root, maximum)
        try:
            await run_local(publish, ref)
        except (HTTPException, OperationError):
            raise
        except Exception as error:
            report('attachment.publication_unknown', object_bytes=ref['size'], **exception_details(error))
            raise HTTPException(503, Failure('asset_publication_unknown', '暂时无法确认附件是否已保存',
                                             'publication', '请先核对当前对话文件，避免重复上传',
                                             False, 'unknown'),
                                headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS'))}) from None
    finally:
        _SLOTS.release()
