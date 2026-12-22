"""Bounded immutable storyboard transfers in a killable host child process.

This is a host-only helper, never a model tool. It opens no SQL connections.
"""
import argparse
import asyncio
import ctypes
import json
import logging
from math import isfinite
import os
import resource
import signal
from pathlib import Path
import subprocess
import tempfile
import sys
from time import monotonic

from . import process, storage_failures, telemetry as obs
from .error_diagnostics import best_effort, boundary_error, boundary_detail
from .errors import OperationError
from .objects import ObjectStore, WorkspaceTransferError, digest, storage_access
from .runtime_config import OPTIONS, value
from .settings import ROOT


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
    if isinstance(error, OperationError):
        return storage_failures.original_reason(error.failure)
    if isinstance(error, OSError) and error.errno:
        return f'errno={error.errno}, cause={os.strerror(error.errno)}'
    if isinstance(error, TimeoutError):
        return 'storage_socket_timeout'
    return 'storage_transfer_failed'


def _host_transfer(request, path):
    """A private staging file in the original fenced, killable child."""
    from .direct_bos import fetch_plan_attachment
    from .direct_storage import workspace_page, workspace_transfer
    from .storage_budget import require_shared_object_store

    require_shared_object_store()
    deadline = request['transfer_deadline']
    if type(deadline) not in (int, float) or not isfinite(deadline) or deadline <= monotonic():
        raise TimeoutError('object transfer deadline')
    put = request['action'] == 'put'
    page = request.get('byte_range')
    if (request['action'] not in ('get', 'put')
            or (page is not None and (put or request.get('purpose') != 'script_writer'
                                      or request['profile'] is not None))
            or request['profile'] not in (None, 'bos')
            or (put and (request['ref'] is not None or request['profile'] is not None))):
        raise ValueError('storyboard_transfer_request_invalid')
    ref = request['ref']
    if not put and (type(ref) is not dict
                    or (request['profile'] is None and set(ref) != {'size', 'sha256'})):
        raise ValueError('storyboard_transfer_request_invalid')
    size = path.stat().st_size if put else ref.get('size')
    maximum = value('MAX_UPLOAD_BYTES') if request.get('media') else transfer_limit(request)
    if (type(size) is not int or not 0 < size <= maximum
            or type(request.get('expected_bytes')) is not int or size != request['expected_bytes']):
        raise ValueError('storyboard_object_size_invalid')
    if page is not None:
        checked_range(ref, page)
    if put:
        ref = digest(path)
        if ref['size'] != size:
            raise ValueError('storyboard_object_size_invalid')
    if ref.get('storage') != request['profile']:
        raise ValueError('storyboard_object_profile_mismatch')

    # Canonicalize the host staging directory, never a model-provided path.
    path = path.parent.resolve(strict=True) / path.name

    async def exchange():
        # The parent still owns cancellation, lease checks and the process deadline.
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError()
        async with asyncio.timeout(left):
            if request['profile'] == 'bos':
                await fetch_plan_attachment(ref, path, deadline)
            elif page is not None:
                await workspace_page(store, ref, path, deadline, page)
            else:
                await workspace_transfer(store, 'PUT' if put else 'GET', ref, path)

    store = ObjectStore(retry_attempts=0) if request['profile'] is None else None
    try:
        with storage_access('storage_write' if put else 'storage_read'):
            try:
                asyncio.run(exchange())
            except TimeoutError as error:
                raise WorkspaceTransferError(status=None, uncertain=put) from error
    finally:
        if store is not None:
            best_effort('host_storage_close', store.client.close)
    return ref


def transfer(request):
    """One native remote exchange or an isolated, no-bucket fixture."""
    path = Path(request['path'])
    if 'transfer_deadline' in request:
        return _host_transfer(request, path)
    if os.getenv('XIAOBAI_BOS_BUCKET'):
        raise ValueError('storyboard_transfer_deadline_missing')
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
        # Filesystem fixtures still use the real child process and limits.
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


def run(store, action, path, *, ref=None, check=None, deadline, purpose='storyboard', byte_range=None, job=None):
    path = Path(path)
    remote = bool(store.bucket or os.getenv('XIAOBAI_BOS_BUCKET'))
    if remote and action == 'get':
        # Parent owns the private stage even if the child is killed in flight.
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            return _run(store, action, Path(folder) / 'object', ref, check, deadline, purpose,
                        byte_range, remote, output=path, job=job)
    return _run(store, action, path, ref, check, deadline, purpose, byte_range, remote, job=job)


def _run(store, action, path, ref, check, deadline, purpose, byte_range, remote, *, output=None, job=None):
    purposes = {'storyboard': 'STORYBOARD_STORAGE_SECONDS', 'script_writer': 'SCRIPT_WRITER_STORAGE_SECONDS',
                'video_analysis': 'VIDEO_ANALYSIS_STORAGE_SECONDS',
                'video_analysis_media': 'VIDEO_ANALYSIS_STORAGE_SECONDS', 'video_review': 'TRANSFER_SECONDS',
                'plan_upload': 'DSH_TOOL_TIMEOUT_SECONDS', 'catalog_encoder': 'LIBRARY_INDEX_OPERATION_SECONDS',
                'director_memory': 'DSH_WORKING_MEMORY_REFRESH_SECONDS',
                'agent_profile': 'AGENT_PROFILE_TRANSFER_SECONDS',
                'generation_input': 'GENERATION_INPUT_STORAGE_SECONDS'}
    if purpose not in purposes:
        raise ValueError('Unknown immutable transfer purpose')
    if byte_range is not None:
        if purpose != 'script_writer' or action != 'get' or not isinstance(ref, dict):
            raise ValueError('storyboard_object_range_invalid')
        checked_range(ref, byte_range)
    timeout_option = purposes[purpose]
    evidence = {}

    def failure(code, *, unknown=False):
        code = code.replace('storyboard_', purpose + '_', 1)
        detail = storage_failures.failure(code, purpose, 'unknown' if unknown else 'none')
        return storage_failures.bind(OperationError(detail), job, action, evidence, ref, size)

    maximum = (value('MAX_UPLOAD_BYTES') if purpose in {'video_analysis_media', 'video_review', 'plan_upload'} else
               OPTIONS['STORYBOARD_REVISION_STATE_BYTES'][2] if purpose == 'director_memory' else
               value('LIBRARY_SEMANTIC_MODEL_BYTES') if purpose == 'catalog_encoder' else
               (value('GENERATION_INPUT_MAX_BYTES') if action == 'put' else OPTIONS['GENERATION_INPUT_MAX_BYTES'][2])
               if purpose == 'generation_input' else MAX_OBJECT_BYTES)
    size = ref.get('size') if ref is not None else path.stat().st_size
    request_path = path.parent / '.transfer-request.json'
    response_path = path.parent / '.transfer-response.json'
    request = {'action': action, 'path': str(path), 'local': str(store.local),
               'profile': ref.get('storage') if ref is not None else store.profile, 'ref': ref,
               'parent_pid': os.getpid(), 'media':purpose in {'video_analysis_media', 'video_review', 'plan_upload'},
               'catalog':purpose == 'catalog_encoder', 'director_memory':purpose == 'director_memory',
               'generation_input':purpose == 'generation_input'}
    if remote:
        request['purpose'] = purpose
        request['expected_bytes'] = size
        request['transfer_deadline'] = min(deadline, monotonic() + value(timeout_option))
    if byte_range is not None:
        request['byte_range'] = byte_range
    body = json.dumps(request).encode()
    if len(body) > 16384:
        raise failure('storyboard_object_reference_limit')
    request_path.write_bytes(body)
    remaining = deadline - monotonic()
    timeout = min(value(timeout_option), remaining)
    if timeout <= 0:
        raise failure('storyboard_deadline')
    started = monotonic()
    code = None
    reason = None
    phase = purpose
    remote_write = 'transfer_deadline' in request and action == 'put'
    identity = storage_failures.object_fields(ref, size)
    try:
        if type(size) is not int or not 0 < size <= maximum:
            raise failure('storyboard_object_size_invalid')
        env = {key: val for key, val in os.environ.items()
               if key in {'PATH', 'LANG', 'LC_ALL', 'TZ', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'XIAOBAI_DATA'}
               or key.startswith(('XIAOBAI_BOS_', 'AWS_'))}
        if 'transfer_deadline' in request:
            # Never consume the response from an earlier transfer.
            response_path.unlink(missing_ok=True)
            for name in ('MAX_UPLOAD_BYTES', 'TRANSFER_SECONDS', 'OBJECT_TRANSFER_CONCURRENCY'):
                env['XIAOBAI_' + name] = str(value(name))
            env['XIAOBAI_TRANSFER_SOCKET_SECONDS'] = str(min(value('TRANSFER_SOCKET_SECONDS'), value('BOS_READ_TIMEOUT')))
        env['PYTHONPATH'] = str(ROOT)
        result = process.run([sys.executable, '-m', 'shared.storyboard_storage',
                              str(request_path), str(response_path)], cwd=ROOT, timeout=timeout,
                             env=env, check=check, on_stderr=lambda line: None, output_limit=65536)
        if result.returncode or not response_path.is_file() or response_path.stat().st_size > 16384:
            code = 'storyboard_storage_process_failed'
            evidence = boundary_detail({'returncode': result.returncode})
            reason = 'storage_child_exit_or_missing_receipt'
            raise failure(code, unknown=remote_write)
        try:
            response = json.loads(response_path.read_bytes())
        except (ValueError, OSError, RecursionError):
            response = None
        if not _host_response(response, ref, size, local_profile=request['profile'] if not remote else None):
            code = 'storyboard_storage_process_failed'
            reason = 'storage_child_invalid_receipt'
            raise failure(code, unknown=remote_write)
        if not response['ok']:
            evidence = boundary_detail(response.get('boundary'))
            code = storage_failures.child_code(response['code'])
            uncertain = remote_write and (response.get('uncertain') is not False
                                          or code == 'storyboard_storage_failed')
            raise failure(code, unknown=uncertain)
        if output is not None:
            expected = byte_range[1] - byte_range[0] + 1 if byte_range else size
            if path.is_symlink() or not path.is_file() or path.stat().st_size != expected:
                raise failure('stored_file_corrupt')
            path.replace(output)
        return response['ref']
    except subprocess.TimeoutExpired as error:
        evidence = boundary_error(error)
        code = 'storyboard_storage_timeout'
        reason = f'storage_{action}_wall_clock_exceeded, limit_seconds={timeout:.3f}'
        if action == 'get':
            path.unlink(missing_ok=True)
        raise failure(code, unknown=remote_write) from error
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
                  **identity,
                  error_phase=phase if code else None,
                  **({'boundary':evidence} if evidence else {}),
                  reason=reason, maximum_bytes=maximum,
                  elapsed_ms=round((monotonic() - started) * 1000), timeout_seconds=round(timeout, 3))


def _host_response(response, original, size, *, local_profile=None):
    if type(response) is not dict or type(response.get('ok')) is not bool:
        return False
    if not response['ok']:
        return type(response.get('code')) is str and type(response.get('error_type')) is str
    result = response.get('ref')
    if type(result) is not dict or type(result.get('size')) is not int or result['size'] != size:
        return False
    if original is not None:
        return result == original
    if local_profile is not None:
        if result.get('storage') != local_profile:
            return False
        result = {key: field for key, field in result.items() if key not in ('storage', 'prefix')}
    return (set(result) == {'sha256', 'size'} and type(result['sha256']) is str
            and len(result['sha256']) == 64 and all(c in '0123456789abcdef' for c in result['sha256']))


def _failed_response(error):
    code = error.failure.code if isinstance(error, OperationError) else 'storyboard_storage_failed'
    response = dict(ok=False, code=code, error_type=type(error).__name__,
                    boundary=boundary_error(error))
    if isinstance(error.__cause__, WorkspaceTransferError):
        cause = error.__cause__
        response['boundary'].update(boundary_detail({'http_status': cause.status}))
        response['uncertain'] = cause.uncertain
    return response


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
        response = _failed_response(error)
    args.response.write_text(json.dumps(response))


if __name__ == '__main__':
    main()
