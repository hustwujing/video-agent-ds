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
from .error_diagnostics import boundary_error, boundary_detail
from .errors import OperationError, safe_reason
from .objects import ObjectStore, digest, storage_access
from .runtime_config import OPTIONS, value
from .settings import ROOT
from .storyboards import failed


MAX_OBJECT_BYTES = 8 * 1024 * 1024


def transfer_limit(request):
    if request.get('generation_input') is True:
        return OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]
    if request.get('media') is True:
        return 5 * 1024**3
    if request.get('catalog') is True or request.get('director_memory') is True:
        return 32 * 1024**2
    return MAX_OBJECT_BYTES


def checked_range(ref, byte_range):
    if (not isinstance(byte_range, list) or len(byte_range) != 2
            or any(type(item) is not int for item in byte_range)
            or type(ref.get('size')) is not int
            or not 0 <= byte_range[0] <= byte_range[1] < ref['size']
            or byte_range[1] - byte_range[0] + 1 > 524288):
        raise ValueError('storyboard_object_range_invalid')
    return byte_range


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
    maximum = transfer_limit(request)
    if request['action'] == 'put':
        if request.get('byte_range') is not None:
            raise ValueError('storyboard_object_range_invalid')
        if not 0 < path.stat().st_size <= maximum:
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
    if type(ref.get('size')) is not int or not 0 < ref['size'] <= maximum:
        raise ValueError('storyboard_object_size_invalid')
    if ref.get('storage') != profile:
        raise ValueError('storyboard_object_profile_mismatch')
    byte_range = request.get('byte_range')
    start, stop = checked_range(ref, byte_range) if byte_range is not None else (0, ref['size'] - 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Range, ContentLength and ETag are verified by iter_bytes; the parent
        # kills this entire process if even a slow trickle exceeds its deadline.
        with path.open('wb') as output:
            for block in store.iter_bytes(ref, start, stop):
                output.write(block)
        if path.stat().st_size != stop - start + 1:
            raise store.invalid_size()
        # Range consumers must additionally verify their frozen page digest.
        if byte_range is None and ref.get('sha256') and digest(path) != {'size': ref['size'], 'sha256': ref['sha256']}:
            raise store.invalid_size()
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return ref


def run(store, action, path, *, ref=None, check=None, deadline, purpose='storyboard', byte_range=None):
    purposes = {'storyboard': ('分镜', 'STORYBOARD_STORAGE_SECONDS'),
                'script_writer': ('编剧', 'SCRIPT_WRITER_STORAGE_SECONDS'),
                'video_analysis': ('视频解析', 'VIDEO_ANALYSIS_STORAGE_SECONDS'),
                'video_analysis_media': ('视频解析原片', 'VIDEO_ANALYSIS_STORAGE_SECONDS'),
                'plan_upload': ('上传参考', 'DSH_TOOL_TIMEOUT_SECONDS'),
                'catalog_encoder': ('素材编码器', 'LIBRARY_INDEX_OPERATION_SECONDS'),
                'director_memory': ('导演工作记忆', 'DSH_WORKING_MEMORY_REFRESH_SECONDS'),
                'agent_profile': ('提示词', 'AGENT_PROFILE_TRANSFER_SECONDS')}
    purposes['generation_input'] = ('生成原输入', 'GENERATION_INPUT_STORAGE_SECONDS')
    if purpose not in purposes:
        raise ValueError('Unknown immutable transfer purpose')
    if byte_range is not None:
        if purpose != 'script_writer' or action != 'get' or not isinstance(ref, dict):
            raise ValueError('storyboard_object_range_invalid')
        checked_range(ref, byte_range)
    label, timeout_option = purposes[purpose]
    def failure(code, message):
        if purpose == 'storyboard':
            return failed(code, message)
        from .errors import Failure
        code = code.replace('storyboard_', purpose + '_', 1)
        return OperationError(Failure(code, message.replace('分镜', label), purpose,
            '保留原请求标识核对归档结果；不会重新发送模型请求', False, 'none'))
    path = Path(path)
    maximum = (value('MAX_UPLOAD_BYTES') if purpose in {'video_analysis_media', 'plan_upload'} else
               OPTIONS['STORYBOARD_REVISION_STATE_BYTES'][2] if purpose == 'director_memory' else
               value('LIBRARY_SEMANTIC_MODEL_BYTES') if purpose == 'catalog_encoder' else
               (value('GENERATION_INPUT_MAX_BYTES') if action == 'put' else OPTIONS['GENERATION_INPUT_MAX_BYTES'][2])
               if purpose == 'generation_input' else MAX_OBJECT_BYTES)
    size = ref.get('size') if ref is not None else path.stat().st_size
    request_path = path.parent / '.transfer-request.json'
    response_path = path.parent / '.transfer-response.json'
    request = {'action': action, 'path': str(path), 'local': str(store.local),
               'profile': ref.get('storage') if ref is not None else store.profile, 'ref': ref,
               'parent_pid': os.getpid(), 'media':purpose in {'video_analysis_media', 'plan_upload'},
               'catalog':purpose == 'catalog_encoder', 'director_memory':purpose == 'director_memory',
               'generation_input':purpose == 'generation_input'}
    if byte_range is not None:
        request['byte_range'] = byte_range
    body = json.dumps(request).encode()
    if len(body) > 16384:
        raise failure('storyboard_object_reference_limit', '分镜对象引用超过 16384 字节')
    request_path.write_bytes(body)
    remaining = deadline - monotonic()
    timeout = min(value(timeout_option), remaining)
    if timeout <= 0:
        raise failure('storyboard_deadline', '分镜工具已到总时限，未启动对象传输')
    started = monotonic()
    code = None
    evidence = {}
    reason = None
    phase = purpose
    object_size = ref.get('size') if ref else path.stat().st_size if path.is_file() else None
    try:
        if type(size) is not int or not 0 < size <= maximum:
            raise failure('storyboard_object_size_invalid','分镜对象大小超过传输上限')
        env = {key: val for key, val in os.environ.items()
               if key in {'PATH', 'LANG', 'LC_ALL', 'TZ', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'XIAOBAI_DATA'}
               or key.startswith(('XIAOBAI_BOS_', 'XIAOBAI_S3_', 'AWS_'))}
        env['PYTHONPATH'] = str(ROOT)
        result = process.run([sys.executable, '-m', 'shared.storyboard_storage',
                              str(request_path), str(response_path)], cwd=ROOT, timeout=timeout,
                             env=env, check=check, on_stderr=lambda line: None, output_limit=65536)
        if result.returncode or not response_path.is_file() or response_path.stat().st_size > 16384:
            code = 'storyboard_storage_process_failed'
            raise failure(code, f'分镜对象{action}进程失败：exit_code={result.returncode}，期限 {timeout:.1f} 秒')
        response = json.loads(response_path.read_bytes())
        if not response.get('ok'):
            evidence = boundary_detail(response.get('boundary'))
            code = response.get('code') or 'storyboard_storage_failed'
            reason = safe_reason(response.get('reason', 'storage_child_no_cause'))
            raise failure(code, f"分镜对象{action}失败：{code}，{response.get('error_type')}；"
                               f"原因 {reason}；对象 {(ref or {}).get('sha256', '尚未归档')}，大小 {object_size} 字节")
        return response['ref']
    except subprocess.TimeoutExpired as error:
        evidence = boundary_error(error)
        code = 'storyboard_storage_timeout'
        reason = f'storage_{action}_wall_clock_exceeded, limit_seconds={timeout:.3f}'
        if action == 'get':
            path.unlink(missing_ok=True)
        raise failure(code, f'分镜对象{action}超过 {timeout:.1f} 秒，已回收传输进程；不会重发模型请求') from error
    except BaseException as error:
        code = code or (error.failure.code if isinstance(error, OperationError) else 'storyboard_storage_interrupted')
        phase = error.failure.phase if isinstance(error, OperationError) else 'storage'
        evidence = evidence or boundary_error(error)
        reason = reason or error_detail(error)
        if action == 'get':
            path.unlink(missing_ok=True)
        raise
    finally:
        obs.event(purpose + '.storage_result', level=logging.ERROR if code else logging.INFO,
                  action=action, error_code=code.replace('storyboard_', purpose + '_', 1) if code else None,
                  sha256=(ref or {}).get('sha256'),
                  error_phase=phase if code else None,
                  **({'boundary':evidence} if evidence else {}),
                  reason=reason, object_bytes=object_size, maximum_bytes=maximum,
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
        maximum = transfer_limit(request)
        resource.setrlimit(resource.RLIMIT_FSIZE, (maximum, maximum))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        response = {'ok': True, 'ref': transfer(request)}
    except Exception as error:
        response = {'ok': False, 'code': error.failure.code if isinstance(error, OperationError)
                    else 'storyboard_storage_failed', 'error_type': type(error).__name__, 'boundary':boundary_error(error), 'reason': error_detail(error)}
    args.response.write_text(json.dumps(response))


if __name__ == '__main__':
    main()
