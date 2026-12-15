"""Bounded immutable storyboard transfers in a killable host child process.

This is a host-only helper, never a model tool. It opens no SQL connections.
"""
import argparse
import ctypes
import json
import logging
import os
import resource
import signal
from pathlib import Path
import subprocess
import sys
from time import monotonic

from . import process, telemetry as obs
from .errors import OperationError, safe_reason
from .objects import ObjectStore, digest, storage_access
from .runtime_config import value
from .settings import ROOT
from .storyboards import failed


MAX_OBJECT_BYTES = 8 * 1024 * 1024


def error_detail(error):
    """Safe concrete storage causes; no SDK body, request headers or object content."""
    response = getattr(error, 'response', None)
    if isinstance(response, dict):
        metadata = response.get('ResponseMetadata') or {}
        remote = response.get('Error') or {}
        code = remote.get('Code')
        status = metadata.get('HTTPStatusCode')
        if isinstance(code, str) and code.isascii() and code.replace('_', '').isalnum():
            return f'object_service_code={code[:64]}, http_status={status if type(status) is int else "unknown"}'
    if isinstance(error, OperationError):
        return safe_reason(error.failure.message)
    if isinstance(error, OSError) and error.errno:
        return f'errno={error.errno}, cause={os.strerror(error.errno)}'
    if isinstance(error, (ValueError, RuntimeError)) and str(error).startswith('storyboard_'):
        return safe_reason(str(error))
    if isinstance(error, TimeoutError):
        return 'storage_socket_timeout'
    return f'storage_transfer_failed, exception={type(error).__name__[:80]}'


def transfer(request):
    """One bounded transfer; SDK retries and multipart workers are disabled."""
    path = Path(request['path'])
    profile = request['profile']
    store = ObjectStore(profile, retry_attempts=0)
    store.local = Path(request['local'])
    if request['action'] == 'put':
        if not 0 < path.stat().st_size <= MAX_OBJECT_BYTES:
            raise ValueError('storyboard_object_size_invalid')
        ref = digest(path)
        if profile:
            ref['storage'] = profile
        if store.prefix:
            ref['prefix'] = store.prefix
        key = store.key(ref)
        with storage_access('storage_write'):
            if store.bucket:
                # A single content-addressed PUT cannot expose a partial object.
                with path.open('rb') as body:
                    store.client.put_object(Bucket=store.bucket, Key=key, Body=body,
                                            ContentLength=ref['size'])
            else:
                dest = store.local / key
                dest.parent.mkdir(parents=True, exist_ok=True)
                store.copy_local(path, dest)
        return ref
    if request['action'] != 'get':
        raise ValueError('storyboard_object_action_invalid')
    ref = request['ref']
    if type(ref.get('size')) is not int or not 0 < ref['size'] <= MAX_OBJECT_BYTES:
        raise ValueError('storyboard_object_size_invalid')
    if ref.get('storage') != profile:
        raise ValueError('storyboard_object_profile_mismatch')
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Range, ContentLength and ETag are verified by iter_bytes; the parent
        # kills this entire process if even a slow trickle exceeds its deadline.
        with path.open('wb') as output:
            for block in store.iter_bytes(ref, 0, ref['size'] - 1):
                output.write(block)
        if ref.get('sha256') and digest(path) != {'size': ref['size'], 'sha256': ref['sha256']}:
            raise store.invalid_size()
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return ref


def run(store, action, path, *, ref=None, check=None, deadline):
    path = Path(path)
    request_path = path.parent / 'transfer-request.json'
    response_path = path.parent / 'transfer-response.json'
    request = {'action': action, 'path': str(path), 'local': str(store.local),
               'profile': ref.get('storage') if ref is not None else store.profile, 'ref': ref,
               'parent_pid': os.getpid()}
    body = json.dumps(request).encode()
    if len(body) > 16384:
        raise failed('storyboard_object_reference_limit', '分镜对象引用超过 16384 字节')
    request_path.write_bytes(body)
    remaining = deadline - monotonic()
    timeout = min(value('STORYBOARD_STORAGE_SECONDS'), remaining)
    if timeout <= 0:
        raise failed('storyboard_deadline', '分镜工具已到总时限，未启动对象传输')
    started = monotonic()
    code = None
    reason = None
    phase = 'storyboard'
    object_size = ref.get('size') if ref else path.stat().st_size if path.is_file() else None
    try:
        env = {key: val for key, val in os.environ.items()
               if key in {'PATH', 'LANG', 'LC_ALL', 'TZ', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'XIAOBAI_DATA'}
               or key.startswith(('XIAOBAI_BOS_', 'XIAOBAI_S3_', 'AWS_'))}
        env['PYTHONPATH'] = str(ROOT)
        result = process.run([sys.executable, '-m', 'shared.storyboard_storage',
                              str(request_path), str(response_path)], cwd=ROOT, timeout=timeout,
                             env=env, check=check, on_stderr=lambda line: None, output_limit=65536)
        if result.returncode or not response_path.is_file() or response_path.stat().st_size > 16384:
            code = 'storyboard_storage_process_failed'
            raise failed(code, f'分镜对象{action}进程失败：exit_code={result.returncode}，期限 {timeout:.1f} 秒')
        response = json.loads(response_path.read_bytes())
        if not response.get('ok'):
            code = response.get('code') or 'storyboard_storage_failed'
            reason = safe_reason(response.get('reason', 'storage_child_no_cause'))
            raise failed(code, f"分镜对象{action}失败：{code}，{response.get('error_type')}；"
                               f"原因 {reason}；对象 {(ref or {}).get('sha256', '尚未归档')}，大小 {object_size} 字节")
        return response['ref']
    except subprocess.TimeoutExpired as error:
        code = 'storyboard_storage_timeout'
        reason = f'storage_{action}_wall_clock_exceeded, limit_seconds={timeout:.3f}'
        if action == 'get':
            path.unlink(missing_ok=True)
        raise failed(code, f'分镜对象{action}超过 {timeout:.1f} 秒，已回收传输进程；不会重发模型请求') from error
    except BaseException as error:
        code = code or (error.failure.code if isinstance(error, OperationError) else 'storyboard_storage_interrupted')
        phase = error.failure.phase if isinstance(error, OperationError) else 'storage'
        reason = reason or error_detail(error)
        if action == 'get':
            path.unlink(missing_ok=True)
        raise
    finally:
        obs.event('storyboard.storage_result', level=logging.ERROR if code else logging.INFO,
                  action=action, error_code=code, sha256=(ref or {}).get('sha256'),
                  error_phase=phase if code else None,
                  reason=reason, object_bytes=object_size, maximum_bytes=MAX_OBJECT_BYTES,
                  elapsed_ms=round((monotonic() - started) * 1000), timeout_seconds=round(timeout, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    parser.add_argument('response', type=Path)
    args = parser.parse_args()
    # The parent controls both paths. Never print exception text, SDK credentials
    # or request content to stdout/stderr.
    try:
        if args.request.stat().st_size > 16384:
            raise ValueError('storyboard_reference_limit')
        request = json.loads(args.request.read_bytes())
        # Linux host helper: kill on parent exit, including the startup race.
        if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError('storyboard_parent_fence_failed')
        if os.getppid() != request['parent_pid']:
            raise RuntimeError('storyboard_parent_exited')
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OBJECT_BYTES, MAX_OBJECT_BYTES))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        response = {'ok': True, 'ref': transfer(request)}
    except Exception as error:
        response = {'ok': False, 'code': error.failure.code if isinstance(error, OperationError)
                    else 'storyboard_storage_failed', 'error_type': type(error).__name__, 'reason': error_detail(error)}
    args.response.write_text(json.dumps(response))


if __name__ == '__main__':
    main()
