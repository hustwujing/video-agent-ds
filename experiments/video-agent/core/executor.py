"""Fault-tolerant updream CLI execution adapter with idempotency, fallback routing, takes & recovery.

Key invariants enforced in code:
0. Durable unknown submissions and capacity waits halt before any route change;
   adapter policy cannot authorize a new request while acceptance is unresolved.
1. Error-code matrix from ``adapter_overrides.json``:
   - NETWORK_ERROR / TASK_TIMEOUT -> replay SAME idempotency_key (or poll task_wait).
   - CONTENT_POLICY / INVALID_INPUT / UPSTREAM_ERROR / INVALID_ARGUMENT -> switch to next
     fallback route with a NEW idempotency_key.
   - INSUFFICIENT_CREDIT / AUTH_INVALID / PERMISSION_DENIED / FACE_AUDIT_REJECTED -> halt
     immediately and escalate to user.
2. Exclusive locked incremental state merging on run_state.json so concurrent background generation
   never clobbers user edits made during conversation.
3. Multi-version takes archiving (generated/<id>_v{n}.ext) & in-flight task_id persistence/recovery.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import stat
import sys
import threading
import time
import tempfile
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextvars import copy_context
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .loader import load_adapter_policy
from shared.generation_receipts import committed_result,reuse_completion,reconcile_receipts
from shared.errors import Failure,OperationError
from shared.generation_scope import dependencies
from shared.generation_control import WaveControl
from shared import video_policy
from shared.run_state import reserve_generation
from shared.runtime_config import value as configured
from .media_ops import preprocess_run_media, probe_media, extract_tail_frame, ensure_min_image_side, upload_asset_cached, sha256_file
from .orchestrator import (
    _BINDING_HEADER,
    _IMAGE_TAG,
    _align_named_image_tags,
    _is_concrete_ref,
    _sync_shot_ref_index_block,
    _sync_design_prompt_refs,
    _collect_shot_design_deps,
    _duration_bounds,
    _recompute_summary,
    character_requirements,
    _run_state_lock,
    get_domain_generation_auth,
    is_generation_auth_valid,
    load_run_state,
    run_dir_of,
    save_run_state,
)
from .shot_compiler import apply_submission_defaults, deduplicate_superseded_refs, missing_dialogue, needs_source_video

CommandRunner = Callable[[list[str]], dict[str, Any]]


def _emit_progress(stage: str, message: str, **extra: Any) -> None:
    """Emit a structured single-line progress event to stderr for live UI/SSE streaming."""
    payload = {"stage": stage, "message": message, "ts": int(time.time()), **extra}
    try:
        sys.stderr.write("[PROGRESS] " + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _generate_observation(cmd: list[str]) -> dict[str, Any] | None:
    """Snapshot bounded original video parameters, without logging their contents."""
    from shared import telemetry as obs
    if 'generate' not in cmd or cmd[cmd.index('generate') + 1:][:1] != ['video']:
        return None
    result = {'reason': 'original_parameters_unavailable'}
    try:
        if cmd.count('--params-json') != 1 or cmd.count('--idempotency-key') != 1:
            return result
        key = cmd[cmd.index('--idempotency-key') + 1]
        if not re.fullmatch(r'[0-9a-f]{64}', key) or obs.context.get().get('request_key') != key:
            return {'reason': 'original_request_identity_unavailable'}
        path = Path(cmd[cmd.index('--params-json') + 1])
        raw, stamp = _read_generate_parameters(path)
        params = json.loads(raw)
        duration, kind, refs = params.get('duration'), params.get('generate_type'), params.get('ref_images', [])
        if (type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400
                or not isinstance(kind, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', kind)
                or not isinstance(refs, list) or len(refs) > 32
                or any(not isinstance(ref, str) or len(ref.encode()) > 16384 for ref in refs)):
            return result
        return {'path': path, 'stamp': stamp, 'fields': {
            'request_key': key, 'duration': duration, 'generate_type': kind,
            'params_sha256': hashlib.sha256(raw).hexdigest(), 'params_bytes': len(raw),
            'ref_images_sha256': [hashlib.sha256(ref.encode()).hexdigest() for ref in refs],
            'ref_images_order_sha256': hashlib.sha256(json.dumps(refs, ensure_ascii=False,
                separators=(',', ':')).encode()).hexdigest(), 'ref_images_count': len(refs)}}
    except (OSError, ValueError, TypeError, AttributeError, IndexError, RecursionError):
        return result


def _read_generate_parameters(path: Path) -> tuple[bytes, tuple]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024**2:
            raise ValueError('Original parameter file exceeds observation bound')
        raw = stream.read(1024**2 + 1)
        if len(raw) != info.st_size:
            raise ValueError('Original parameter file changed while reading')
        return raw, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _record_generate_invocation(snapshot: dict[str, Any] | None, state: str) -> None:
    """A returned/timed-out local invocation is not proof of provider acceptance."""
    from shared import telemetry as obs
    if snapshot is None:
        return
    reason = snapshot.get('reason')
    if not reason:
        try:
            raw, stamp = _read_generate_parameters(snapshot['path'])
            if stamp != snapshot['stamp'] or hashlib.sha256(raw).hexdigest() != snapshot['fields']['params_sha256']:
                reason = 'original_parameters_changed_during_invocation'
        except (OSError, ValueError):
            reason = 'original_parameters_unavailable_after_invocation'
    if reason:
        obs.event('updream.generate.evidence_unavailable', level=logging.WARNING,
                  reason=reason, invocation_state=state)
        return
    obs.event('updream.generate.invoked', invocation_state=state, **snapshot['fields'])


def default_updream_runner(cmd: list[str]) -> dict[str, Any]:
    from shared import telemetry as obs
    observed = obs.debug_enabled()
    if observed:
        obs.capture("updream.cli", "input", cmd)
        if "--params-json" in cmd:
            try:
                obs.capture("updream.cli.params", "input", json.loads(Path(cmd[cmd.index("--params-json") + 1]).read_text()))
            except (OSError, ValueError):
                pass
    snapshot = _generate_observation(cmd)
    timeout = 660
    if os.getenv('XIAOBAI_MEDIA_JOB_ID') and cmd[-3:-1] == ['task', 'get']:
        from shared.runtime_config import value
        timeout = value('EXTERNAL_RECONCILE_REQUEST_SECONDS')
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        _record_generate_invocation(snapshot, 'timeout')
        return {"ok": False, "error": {"code": "TASK_TIMEOUT", "message": "updream CLI execution timed out"}}
    except (FileNotFoundError, PermissionError):
        from shared.provider import LocalStartFailure
        return LocalStartFailure()
    except OSError:
        return {"ok": False, "error": {"code": "NETWORK_ERROR", "message": "生成工具进程通信异常"}}
    _record_generate_invocation(snapshot, 'returned')
    raw = proc.stdout.strip()
    if observed:
        try:detail = json.loads(raw)
        except ValueError:detail = {"stdout": raw[:16384]}
        obs.capture("updream.cli", "output", {"returncode": proc.returncode, "body": detail, "stderr": proc.stderr[-8192:]})
    if not raw:
        # Stderr alone cannot establish rejection or authorize a different route.
        return {"ok": False, "error": {"code": "CLI_RECEIPT_MISSING",
                                       "message": f"生成工具未返回回执，退出码 {proc.returncode}"}}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        brace = raw.find("{")
        if brace > 0:
            try:
                return json.loads(raw[brace:])
            except json.JSONDecodeError:
                pass
        return {"ok": False, "error": {"code": "UPSTREAM_ERROR", "message": raw[:500]}}


def _submit_media(cmd: list[str], item_id: str, tier: str, runner: CommandRunner, *, continuation=None, take_input=None, unchanged=False, duplicate=False) -> dict[str, Any]:
    """Route paid submissions through Xiaobai's durable provider ledger in workers."""
    if os.environ.get("XIAOBAI_MEDIA_JOB_ID") and runner is default_updream_runner:
        from shared.provider import submit_and_wait
        return submit_and_wait(cmd, item_id, tier, runner, continuation=continuation, take_input=take_input,
                               unchanged=unchanged, duplicate=duplicate)
    if unchanged:
        return {'ok':False,'error':{'code':video_policy.UNCHANGED}}
    if duplicate:
        return {'ok':False, 'duplicate_video_route':True}
    return runner(cmd)


def _generation_history(data, kind, item_id, tier, runner, *, model=None, prompt=None, take_input=None):
    if os.environ.get('XIAOBAI_MEDIA_JOB_ID') and runner is default_updream_runner:
        from shared.generation_inputs import take_metadata
        from shared.provider import request_key
        job_id = os.environ['XIAOBAI_MEDIA_JOB_ID']
        return take_metadata(data.get('generation_input_ref'), job_id,
                             request_key(job_id, kind, item_id, tier), kind, item_id, tier)
    metadata = {'model': model, 'prompt': prompt, 'input_history_status': 'recorded' if prompt is not None else 'unavailable'}
    if kind == 'video':
        metadata.update(submitted_prompt=prompt, prompt=(take_input or {}).get('prompt'),
                        ref_images=(take_input or {}).get('ref_images', []))
    return metadata


def _durable_pending_task(error: dict[str, Any] | None) -> str | None:
    error=error if isinstance(error,dict) else {}
    if error.get('code') not in {'PROVIDER_PENDING','COLLECTION_FAILED'}:return None
    return _extract_task_id_from_error(error)


def _reconcile_committed_provider_attempts(item_id: str, media_kind: str, runner: CommandRunner) -> None:
    """Drain earlier accepted attempts without ever creating another provider task."""
    if not os.environ.get('XIAOBAI_MEDIA_JOB_ID') or runner is not default_updream_runner:return
    from shared.provider import poll_accepted_siblings
    poll_accepted_siblings(item_id, media_kind, runner)


_TASK_ID_PATTERNS = (
    re.compile(r"等待任务\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"),
    re.compile(r"task[_\s-]*id[=:\s]+([0-9a-fA-F-]{8,64})", re.IGNORECASE),
)


def _extract_task_id_from_error(err_obj: dict[str, Any] | None) -> str | None:
    """Extract cloud task_id from error.data.task_id, error.task_id, or error.message (updream CLI TASK_TIMEOUT)."""
    if not isinstance(err_obj, dict):
        return None
    err_data = err_obj.get("data") or {}
    if isinstance(err_data, dict):
        for k in ("task_id", "taskId"):
            if err_data.get(k):
                return str(err_data[k]).strip()
        if isinstance(err_data.get("task"), dict) and err_data["task"].get("task_id"):
            return str(err_data["task"]["task_id"]).strip()
    for k in ("task_id", "taskId"):
        if err_obj.get(k):
            return str(err_obj[k]).strip()
    msg = str(err_obj.get("message") or "")
    for pat in _TASK_ID_PATTERNS:
        m = pat.search(msg)
        if m:
            return m.group(1).strip()
    return None


def _continue_waiting_task(
    task_id: str,
    media_kind: str,
    item_id: str,
    model: str,
    tier: str,
    project_id: str | None,
    runner: CommandRunner,
    max_wait_rounds: int = 3,
    wait_timeout: str = "10m",
) -> tuple[str, dict[str, Any]]:
    """Keep polling an already-submitted cloud task via `updream task wait` without resubmitting/double-billing.

    Returns (outcome, payload):
      - ("completed", wdata)
      - ("halted", werr)
      - ("failed", werr)
    """
    if os.getenv('XIAOBAI_MEDIA_JOB_ID'):
        return 'halted', {'code': 'TASK_TIMEOUT', 'task_id': task_id}
    last_err: dict[str, Any] = {"code": "TASK_TIMEOUT", "message": f"task {task_id} wait exhausted"}
    for wait_round in range(1, max_wait_rounds + 1):
        _emit_progress(
            f"{media_kind}_wait_continue",
            f"{item_id} 仍在云端渲染（任务 {task_id[:8]}…，第 {wait_round}/{max_wait_rounds} 轮续等，不重复提交扣费）…",
            shot_id=item_id if media_kind == "video" else None,
            design_id=item_id if media_kind == "design" else None,
            model=model,
            route=tier,
            task_id=task_id,
        )
        wait_cmd = ["updream"]
        if project_id:
            wait_cmd += ["--project", project_id]
        wait_cmd += ["task", "wait", task_id, "--timeout", wait_timeout]
        wresp = runner(wait_cmd)
        if wresp.get("ok") is True:
            from shared.provider import matches_task
            data = wresp.get('data')
            if not isinstance(data, dict) or not matches_task(data, task_id):
                return 'halted', {'code': 'COLLECTION_FAILED'}
            task = data['task'] if isinstance(data.get('task'), dict) else data
            if str(task.get('status') or '').lower() not in ('', 'completed', 'succeeded', 'done', 'success'):
                return 'halted', {'code': 'PROVIDER_PENDING'}
            return "completed", data
        werr = wresp.get("error", {}) or {}
        last_err = werr
        wcode = str(werr.get("code") or "")
        if wcode == "SERVICE_UNAVAILABLE":
            return "halted", werr
        if wcode in ("TASK_TIMEOUT", "NETWORK_ERROR", "INTERRUPTED"):
            continue
        return "failed", werr
    return "failed", last_err


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ArtifactDownloadError(RuntimeError):
    """Preserve the bounded transfer code without retaining a signed URL in receipts."""
    def __init__(self, code):
        self.code = code
        super().__init__(f'生成产物未完整下载（{code}）')


def _download_failure(error, task_id):
    from shared.errors import artifact_download_error
    cause = error.code if isinstance(error, ArtifactDownloadError) else None
    failure = artifact_download_error(task_id, cause)
    if os.getenv('XIAOBAI_MEDIA_COLLECTION_EXHAUSTED'):
        failure['data']['last_download_failed'] = True
    return failure


def _download_url(url: str, dst: Path) -> Path:
    """Collect once over bounded HTTPS. Only a complete artifact replaces the old file."""
    from shared import transfers
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent, prefix='.generation-', suffix='.part', delete=False) as file:
        tmp = Path(file.name)
    from shared.error_diagnostics import report
    from time import monotonic
    started = monotonic()
    progress = {}

    def record_download(code=None):
        elapsed = max(1, round((monotonic() - started) * 1000))
        rate = progress.get('received_bytes', 0) * 1000 // elapsed
        report('generation.download_failed' if code else 'generation.download_completed',
               level=40 if code else 20, duration_ms=elapsed, bytes_per_second=rate,
               **({'error_code': code} if code else {}), **progress)

    try:
        if not transfers.download(url, tmp, configured('MAX_UPLOAD_BYTES'), progress=progress):
            raise ValueError('生成产物为空')
        progress['phase'] = 'publish'
        os.replace(tmp, dst)
        record_download()
        return dst
    except Exception as error:
        code = error.failure.code if isinstance(error, OperationError) else 'artifact_unavailable'
        if isinstance(error, TimeoutError):
            code = 'transfer_timeout'
        record_download(code)
        raise ArtifactDownloadError(code) from None
    finally:
        tmp.unlink(missing_ok=True)


def _next_take_version(existing_takes: list[dict[str, Any]] | None, fallback_path: Path | None = None,
                       *, floor: int = 0) -> int:
    if type(floor) is not int or not 0 <= floor < 2**31:
        raise ValueError('历史 Take 版本下界无效，拒绝覆盖已有产物')
    mx = floor
    for tk in existing_takes or []:
        try:
            mx = max(mx, int(tk.get("version") or 0))
        except Exception:
            pass
    if mx == 0 and fallback_path and fallback_path.exists():
        return 2
    return mx + 1


def _persist_active_task_locked(
    run_id: str,
    media_kind: str,
    item_id: str,
    task_id: str,
    model: str | None = None,
    route: str | None = None,
) -> None:
    """Persist the in-flight cloud task_id under lock so restarts/timeouts can recover without double-billing."""
    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        items = live.get("design_image_stage", []) if media_kind == "design" else live.get("video_shots", [])
        key = "design_id" if media_kind == "design" else "shot_id"
        for it in items:
            if it.get(key) == item_id:
                if not task_id or (it.get('active_task_id') and it['active_task_id'] != str(task_id)):
                    raise ValueError('原任务号缺失或冲突，停止写入')
                it.update(active_task_id=str(task_id), active_task_model=model, active_task_route=route,
                          active_task_started_at=_now_iso())
                break
        else:
            raise ValueError('原任务目标不存在，停止写入')
        save_run_state(live)


def _pending_collection(key, identifier, task_id, tier, model, attempts):
    error = {'code': 'COLLECTION_FAILED', 'data': {'task_id': task_id},
             'message': '原任务结果待核对，已暂停新提交'}
    attempts.append({'route': tier, 'model': model, 'task_id': task_id, 'status': 'recover_pending', 'error': error})
    return {key: identifier, 'status': 'halted', 'timeout_pending': True, 'task_id': task_id,
            'error': error, 'attempts': attempts}


def _clear_active_task(item):
    for key in ('active_task_id', 'active_task_model', 'active_task_route', 'active_task_started_at'):
        item.pop(key, None)


def _try_recover_inflight_task(run_id, run_dir, media_kind, item, project_id, runner):
    """A pre-ledger active task authorizes collection only, including in repair mode."""
    from shared.provider import matches_task
    tid = str(item['active_task_id']).strip()
    video = media_kind == 'video'
    key = 'shot_id' if video else 'design_id'
    identifier = item[key]
    model = item.get('active_task_model')
    tier = item.get('active_task_route')
    attempt = {'route': tier, 'model': model, 'task_id': tid}
    base = {key: identifier, 'task_id': tid, 'model': model, 'route_used': tier,
            'input_history_status': 'unavailable'}

    def stopped(code='PROVIDER_PENDING', *, terminal=False):
        status = 'failed' if terminal else 'halted'
        error = {'code': code, 'data': {'task_id': tid},
                 'message': '原生成任务已失败或取消' if terminal else '原任务结果待核对，已暂停新提交'}
        return {**base, 'status': status, 'error': error, 'timeout_pending': not terminal,
                'original_terminal': terminal, 'attempts': [{**attempt, 'status': status, 'error': error}]}

    if not tid or len(tid) > 128 or tid.startswith('-'):
        return stopped()
    _emit_progress(f'{media_kind}_recover', f'{identifier} 正在回收上次的云端任务',
                   **{key: identifier}, model=model, route=tier, task_id=tid)
    cmd = ['updream'] + (['--project', project_id] if project_id else [])
    response = runner([*cmd, 'task', 'get', tid])
    if response.get('ok') is not True:
        return stopped()
    data = response.get('data')
    for waiting in (False, True):
        if not isinstance(data, dict) or not matches_task(data, tid):
            return stopped()
        task = data['task'] if isinstance(data.get('task'), dict) else data
        status = str(task.get('status') or '').lower()
        if status in ('failed', 'error', 'cancelled', 'canceled'):
            if video and status in ('failed','error') and video_policy.terminal_policy(task, {}):
                rejected = stopped(video_policy.TERMINAL, terminal=True)
                rejected['content_policy_blocked'] = True
                return rejected
            from shared.errors import generation_error
            from shared.provider import error_code, failed_video_code, terminal_generation_code
            original = error_code(task.get('error')) or error_code({'code': task.get('error_code')})
            if status in ('cancelled','canceled'):
                code = 'TASK_CANCELLED'
            elif video:
                code = failed_video_code(task, {}, {'model': model}, original)
            else:
                code = terminal_generation_code(original)
            failure = generation_error({'code':code, 'data':{'task_id':tid}})
            # A submission-only rejection must never reauthorize a recovered task.
            if not failure or failure.side_effect_state != 'accepted' or failure.retryable:
                code = 'TASK_FAILED'
                failure = generation_error({'code':code})
            result = stopped(code, terminal=True)
            result['error']['message'] = failure.message
            return result
        if status in ('completed', 'succeeded', 'success', 'done') or (waiting and not status):
            break
        if waiting:
            return stopped()
        if os.getenv('XIAOBAI_MEDIA_JOB_ID'):
            if status in {'pending', 'running', 'processing', 'queued', 'creating'}:
                # A poll is not a new attempt. The Worker persists the original ID and yields.
                return {**stopped(), 'legacy_task_wait': True, 'attempts': []}
            return stopped()
        outcome, data = _continue_waiting_task(tid, media_kind, identifier, model, tier, project_id,
                                               runner, max_wait_rounds=2, wait_timeout='8m')
        if outcome != 'completed':
            return stopped()
    url = _extract_result_url(data, media_kind)
    if not url:
        return stopped('COLLECTION_FAILED')
    extension = 'mp4' if video else 'png'
    directory = run_dir / 'generated'
    version = _next_take_version(item.get('takes'), directory / f'{identifier}.{extension}',
                                 floor=item.get('take_version_floor', 0))
    try:
        path = _download_url(url, directory / f'{identifier}_v{version}.{extension}')
        if video:
            base['duration_actual_sec'] = probe_media(path)['duration_sec']
    except Exception as download_error:
        return {**base, 'status': 'download_failed', 'legacy_task_download': True,
                'error': _download_failure(download_error, tid),
                'attempts': [{**attempt, 'status': 'download_failed'}]}
    return {**base, 'status': 'completed', 'node_id': data.get('node_id') or item.get('node_id'),
            'result_url': url, 'local_path': str(path), 'version': version, 'recovered': True,
            'attempts': [{**attempt, 'status': 'recovered'}]}


def _extract_result_url(data: dict[str, Any], media_kind: str = "video") -> str | None:
    """Extract media URL from updream CLI output across both flat and nested task schemas."""
    if not isinstance(data, dict):
        return None
    candidates: list[dict[str, Any]] = [data]
    if isinstance(data.get("task"), dict):
        candidates.append(data["task"])
    for obj in candidates:
        urls = obj.get("result_urls") or []
        if isinstance(urls, list) and urls and isinstance(urls[0], str) and urls[0]:
            return urls[0]
        if isinstance(obj.get("result_url"), str) and obj.get("result_url"):
            return obj["result_url"]
        res = obj.get("result")
        if isinstance(res, dict):
            if media_kind == "video":
                for v in res.get("videos") or []:
                    if isinstance(v, dict):
                        u = v.get("video_url") or v.get("url")
                        if isinstance(u, str) and u:
                            return u
            else:
                for im in res.get("images") or []:
                    if isinstance(im, dict):
                        u = im.get("image_url") or im.get("url")
                        if isinstance(u, str) and u:
                            return u
    return None


def _resolve_task_result_url(
    data: dict[str, Any],
    media_kind: str,
    project_id: str | None,
    runner: CommandRunner,
) -> tuple[str | None, str | None, Any]:
    """Return (result_url, task_id, node_id), querying `updream task get` if URL wasn't inlined."""
    task_obj = data.get("task") if isinstance(data.get("task"), dict) else {}
    from shared.provider import matches_task
    task_id = data.get("task_id") or task_obj.get("task_id") or task_obj.get('id')
    if task_id and not matches_task(data, task_id):
        return None, str(task_id), None
    node_id = data.get("node_id") or (data.get("node") or {}).get("id")
    res_url = _extract_result_url(data, media_kind=media_kind)
    if not res_url and task_id:
        tcmd = ["updream"]
        if project_id:
            tcmd += ["--project", project_id]
        tcmd += ["task", "get", str(task_id)]
        try:
            tresp = runner(tcmd)
            if tresp.get("ok") and isinstance(tresp.get("data"), dict) and matches_task(tresp["data"], task_id):
                res_url = _extract_result_url(tresp["data"], media_kind=media_kind)
        except Exception:
            pass
    return res_url, str(task_id) if task_id else None, node_id


def _classify_error(err_obj: dict[str, Any], policy: dict[str, Any]) -> str:
    ep = policy.get("error_handling_policy", {})
    code = str(err_obj.get("code") or "")
    data = err_obj.get('data')
    if isinstance(data, dict) and data.get('task_id'):
        return 'halt'
    if code in {'CLI_START_FAILED', 'CLI_RECEIPT_MISSING', 'SUBMISSION_UNKNOWN','PROVIDER_CAPACITY','PROVIDER_QUEUE_FULL','GENERATION_NOT_SUBMITTED',
                'PROVIDER_PENDING','COLLECTION_FAILED'}:
        return 'halt'
    details = err_obj.get('details')
    backend_code = str(details.get('backend_code') or '') if isinstance(details,dict) else ''
    msg = str(err_obj.get("message") or "")

    # Support both formal v2 nested policy and flat overlay policy
    def _codes_of(nested_key: str, flat_key: str) -> set[str]:
        out: set[str] = set()
        nested = ep.get(nested_key)
        if isinstance(nested, dict):
            out.update(nested.get("error_codes", []))
            out.update(nested.get("backend_codes", []))
        flat = ep.get(flat_key)
        if isinstance(flat, list):
            out.update(flat)
        return out

    halt_codes = _codes_of("halt_immediately_and_report_user", "halt_and_ask_user")
    replay_codes = _codes_of("retry_same_idempotency_key", "replay_same_idempotency_key")
    switch_codes = _codes_of("switch_route_with_new_idempotency_key", "switch_fallback_new_key")

    for cand in (backend_code, code):
        if cand and cand in halt_codes:
            return "halt"
    # Policy / copyright / invalid-input rejections MUST switch route immediately (never misclassified as transient!)
    if (
        code in ("INVALID_INPUT", "INVALID_ARGUMENT", "CONTENT_POLICY")
        or "CONTENT_POLICY" in msg
        or any(tok in msg for tok in ("敏感", "版权限制", "侵犯版权", "合规", "违规", "审核未通过"))
    ):
        return "switch_fallback"
    # Infrastructure / gateway transient errors (HTTP 502/503/504/429/Canvas timeout) retry same route with backoff.
    # Use strict HTTP status pattern so e.g. "输入高度 504px 不支持" is NEVER misclassified as HTTP 504!
    msg_low = msg.lower()
    http_status = int(err_obj.get("http_status") or 0)
    has_http_transient_code = bool(
        re.search(r"(?:http|status|code|error|gateway|server)[^0-9a-z]{0,8}(429|502|503|504)(?![0-9a-z])", msg_low)
        or re.search(r"(?<![0-9a-z])(429|502|503|504)\s+(?:bad gateway|service unavailable|gateway timeout|too many requests)", msg_low)
    )
    if (
        http_status in (429, 502, 503, 504)
        or has_http_transient_code
        or any(tok in msg_low for tok in ("timed out", "timeout", "temporarily unavailable", "rate limit", "canvas project resolution"))
    ):
        return "replay_same_key"
    for cand in (backend_code, code):
        if cand and cand in replay_codes:
            return "replay_same_key"
        if cand and cand in switch_codes:
            return "switch_fallback"
    return "switch_fallback"


@contextmanager
def _acquire_generation_lock(run_id: str) -> Iterator[None]:
    """Non-blocking single-flight generation lock per run_id to prevent duplicate concurrent billing."""
    rdir = run_dir_of(run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    lock_path = rdir / ".generation.lock"
    lf = lock_path.open("a+")
    try:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"GENERATION_ALREADY_RUNNING: 任务 {run_id} 已有生成批次正在后台运行，已拦截重复提交以防重复扣费。"
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        finally:
            lf.close()


def check_updream_auth(runner: CommandRunner = default_updream_runner) -> dict[str, Any]:
    res = runner(["updream", "auth", "status"])
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error")}
    data = res.get("data", {})
    # Never expose raw api_key prefix if unnecessary; return safe summary only
    return {
        "ok": True,
        "authenticated": bool(data.get("authenticated")),
        "base_url": data.get("base_url"),
        "project": data.get("project"),
        "color": data.get("color"),
        "credits": data.get("credits"),
    }


def _sanitize_project_name(name: str | None) -> str:
    raw = re.sub(r"[\r\n\t]+", " ", str(name or "")).strip()
    if not raw:
        raw = f"VideoAgent_{time.strftime('%m%d_%H%M%S')}"
    return raw[:60]


def create_updream_project(
    name: str | None = None,
    runner: CommandRunner = default_updream_runner,
) -> dict[str, Any]:
    """Create a fresh, isolated UpDream project for a conversation/run WITHOUT mutating ~/.updream/cli.json."""
    clean_name = _sanitize_project_name(name)
    if os.getenv('XIAOBAI_MEDIA_JOB_ID') and runner is default_updream_runner:
        found=runner(['updream','project','list','--search',clean_name,'--size','100'])
        if found.get('ok'):
            data=found.get('data') or {};rows=data.get('items') or data.get('projects') or data.get('list') or []
            exact=[row for row in rows if isinstance(row,dict) and str(row.get('name') or '')==clean_name]
            if len(exact)>1:
                return {'ok':False,'error':{'code':'PROJECT_RECONCILIATION_CONFLICT','message':'存在多个同名项目，无法安全选择'}}
            if exact:
                pid=str(exact[0].get('project_id') or exact[0].get('id') or '')
                if pid:
                    opened=runner(['updream','project','open',pid]);url=''
                    if opened.get('ok'):url=str((opened.get('data') or {}).get('url') or '')
                    return {'ok':True,'project_id':pid,'name':clean_name,'url':url,'recovered':True}
    res = runner(["updream", "project", "create", "--name", clean_name])
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or {"code": "PROJECT_CREATE_FAILED", "message": "创建 UpDream 项目失败"}}
    data = res.get("data") or {}
    pid = str(data.get("project_id") or "").strip()
    if not pid:
        return {"ok": False, "error": {"code": "PROJECT_CREATE_FAILED", "message": "UpDream 返回中缺少 project_id"}}
    project_url = ""
    try:
        ores = runner(["updream", "project", "open", pid])
        if ores.get("ok") and isinstance(ores.get("data"), dict):
            project_url = str(ores["data"].get("url") or "").strip()
    except Exception:
        project_url = ""
    return {
        "ok": True,
        "project_id": pid,
        "name": str(data.get("name") or clean_name),
        "url": project_url,
    }


def rename_updream_project(
    project_id: str,
    name: str,
    runner: CommandRunner = default_updream_runner,
) -> dict[str, Any]:
    """Best-effort rename of an existing UpDream project."""
    pid = str(project_id or "").strip()
    if not pid:
        return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "project_id is required"}}
    clean_name = _sanitize_project_name(name)
    res = runner(["updream", "project", "update", pid, "--name", clean_name])
    if not res.get("ok"):
        return {"ok": False, "project_id": pid, "name": clean_name, "error": res.get("error")}
    data = res.get("data") or {}
    return {
        "ok": True,
        "project_id": pid,
        "name": str(data.get("name") or clean_name),
    }


def _resolve_op_constraints(policy: dict[str, Any], model: str, gen_type: str) -> dict[str, Any]:
    all_live = policy.get("live_operation_constraints", {})
    live_ops = all_live.get(model) or {}
    op_cfg = dict(live_ops.get(gen_type) or {})
    if "aspect_ratios" in live_ops:
        op_cfg["aspect_ratios"] = live_ops["aspect_ratios"]
    if not op_cfg:
        base = policy.get("updream_field_map", {}).get("model_reference_limits", {}).get(model, {})
        op_cfg = dict(base)
    if gen_type == "t2v":
        op_cfg["max_ref_images"] = 0
        op_cfg["max_ref_videos"] = 0
        op_cfg["max_ref_audios"] = 0
        op_cfg["supports_audio_url"] = False
    return op_cfg


def _retry_limit(policy: dict[str, Any]) -> int:
    ep = policy.get("error_handling_policy", {})
    nested = ep.get("retry_same_idempotency_key")
    if isinstance(nested, dict):
        return max(1, int(nested.get("max_retries", 3)))
    return 2


def _resolve_ref_https_url(ref: dict[str, Any]) -> str | None:
    u = ref.get("uploaded_url")
    if isinstance(u, str) and u.strip():
        return u.strip()
    cid = str(ref.get("cloud_asset_id") or "").strip()
    if cid.startswith("https://"):
        return cid
    return None


def _selected_image_refs(ref_images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract reference image URLs while strictly enforcing <= 1 reference image per library character pack_id.

    Guards against both newly compiled runs and legacy run_state.json files accidentally feeding
    conflicting multi-style/multi-outfit images of the same character into Wan 3.0.
    """
    best_by_pack: dict[str, tuple[int, str]] = {}
    for idx, r in enumerate(ref_images or []):
        url = _resolve_ref_https_url(r)
        if not url:
            continue
        pid = r.get("pack_id")
        if isinstance(pid, str) and pid and not pid.startswith("user_"):
            is_primary_cand = bool(
                r.get("is_primary")
                or r.get("role_tag") == "三视图"
                or str(r.get("path") or "").lower().endswith("three_view.png")
            )
            if pid not in best_by_pack:
                best_by_pack[pid] = (idx, url)
            elif is_primary_cand:
                prev_idx, _ = best_by_pack[pid]
                prev_ref = ref_images[prev_idx]
                prev_is_primary = bool(
                    prev_ref.get("is_primary")
                    or prev_ref.get("role_tag") == "三视图"
                    or str(prev_ref.get("path") or "").lower().endswith("three_view.png")
                )
                if not prev_is_primary:
                    best_by_pack[pid] = (idx, url)

    chosen_pack_indices = {idx for idx, _ in best_by_pack.values()}
    selected = []
    seen_urls: set[str] = set()
    for idx, r in enumerate(ref_images or []):
        url = _resolve_ref_https_url(r)
        if not url:
            continue
        pid = r.get("pack_id")
        if isinstance(pid, str) and pid and not pid.startswith("user_") and idx not in chosen_pack_indices:
            continue
        if url not in seen_urls:
            selected.append(r)
            seen_urls.add(url)
    return selected


def _align_design_prompt_refs(design: dict[str, Any], selected_refs: list[dict[str, Any]]) -> str:
    """Align [参考图N] tags in design['prompt'] strictly to the submitted selected_refs order."""
    prompt_txt = str(design.get("prompt") or "")
    if _BINDING_HEADER.match(prompt_txt):
        return _sync_design_prompt_refs(prompt_txt, selected_refs)
    if not _IMAGE_TAG_WS.search(prompt_txt):
        return prompt_txt
    orig_refs = list(design.get("ref_images") or [])
    by_url = {_resolve_ref_https_url(r): i for i, r in enumerate(selected_refs, 1) if _resolve_ref_https_url(r)}
    by_stage = {str(r["stage_ref"]): i for i, r in enumerate(selected_refs, 1) if r.get("stage_ref")}
    by_upload = {str(r["upload_id"]): i for i, r in enumerate(selected_refs, 1) if r.get("upload_id")}
    by_local = {str(r["local_path"]): i for i, r in enumerate(selected_refs, 1) if r.get("local_path")}
    by_pack = {str(r["pack_id"]): i for i, r in enumerate(selected_refs, 1) if r.get("pack_id")}

    def _remap(match: re.Match[str]) -> str:
        num = int(match.group(1))
        ref = orig_refs[num - 1] if 1 <= num <= len(orig_refs) else {}
        if not ref:
            raise ValueError(f"设计图提示词引用了不存在的[参考图{num}]（当前仅绑定 {len(selected_refs)} 张有效参考图）")
        idx = (
            by_url.get(_resolve_ref_https_url(ref))
            or by_stage.get(str(ref.get("stage_ref") or ""))
            or by_upload.get(str(ref.get("upload_id") or ""))
            or by_local.get(str(ref.get("local_path") or ""))
            or (by_pack.get(str(ref.get("pack_id") or "")) if ref.get("pack_id") else None)
        )
        if idx is None:
            raise ValueError(f"设计图提示词引用的[参考图{num}]未就绪/未上传，无法提交以免参考图错位")
        return f"[参考图{idx}]"

    return _IMAGE_TAG_WS.sub(_remap, prompt_txt)


def _execute_single_design_image(
    run_id: str,
    run_dir: Path,
    design: dict[str, Any],
    aspect_ratio: str,
    policy: dict[str, Any],
    project_id: str | None,
    dry_run: bool,
    runner: CommandRunner,
    is_repair: bool = False,
    original_attempts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    did = design["design_id"]
    if not dry_run:
        committed=committed_result(design,'image')
        if committed:
            _reconcile_committed_provider_attempts(did,'image',runner)
            return committed
        if original_attempts and runner is default_updream_runner:
            return _recover_original_generation(run_dir, design, 'image', original_attempts, runner)
    img_aliases = policy.get("image_model_frontend_aliases", {})
    ver = _next_take_version(design.get("takes"), run_dir / "generated" / f"{did}.png",
                             floor=design.get('take_version_floor', 0))
    if dry_run:
        from .design_settings import quote_settings
        m_raw = design["adapter_routes"]["primary"]["model"]
        return {
            "design_id": did,
            "status": "completed",
            "dry_run": True,
            "model": img_aliases.get(m_raw, m_raw),
            "image_settings": quote_settings(design, design['adapter_routes']['primary'], policy, aspect_ratio),
            "result_url": f"https://dry-run.local/design/{did}_v{ver}.png",
            "local_path": None,
            "version": ver,
            "attempts": [{"route": "primary", "status": "dry_run_ok"}],
        }

    if design.get("active_task_id"):
        recovered = _try_recover_inflight_task(run_id, run_dir, "design", design, project_id, runner)
        if recovered is not None:
            return recovered

    from .design_settings import route_params as design_route_params
    selected_design_refs = _selected_image_refs(design.get("ref_images", []))
    ref_urls = [_resolve_ref_https_url(r) for r in selected_design_refs]
    # Guard: never silently degrade an image task that declared reference inputs into 0-ref blind text-to-image!
    if (design.get("require_source_refs") or design.get("ref_images")) and not ref_urls:
        return {
            "design_id": did,
            "status": "halted",
            "error": {
                "code": "MISSING_REF_IMAGES",
                "message": (
                    f"参考图任务 {did} 声明了参考输入，但没有任何有效本地参考图已就绪/上传。"
                    "已拦截以防零参考图盲画跑偏；请先用 extract_style_frame / upload / char 绑定有效参考图，或改为显式无参考生图。"
                ),
            },
            "attempts": [],
        }
    try:
        effective_design_prompt = _align_design_prompt_refs(design, selected_design_refs)
    except ValueError as exc:
        return {
            "design_id": did,
            "status": "halted",
            "error": {"code": "REFERENCE_MISMATCH", "message": str(exc)},
            "attempts": [],
        }
    attempts: list[dict[str, Any]] = []
    max_attempts = _retry_limit(policy) + 1
    reuse_node_id = design.get("node_id")

    for tier in ("primary", "fallback_1", "fallback_2"):
        rc = design["adapter_routes"].get(tier)
        if not rc:
            continue
        model, params = design_route_params(design, rc, policy, aspect_ratio, ref_urls)

        params_file = run_dir / "params" / f"{did}_{tier}.json"
        params_file.parent.mkdir(parents=True, exist_ok=True)
        params_file.write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")

        idem_key = f"img-{did}-{tier}-{uuid.uuid4().hex[:10]}"
        for retry_idx in range(max_attempts):
            _emit_progress(
                "design_submit",
                f"参考图 {did} 提交至 {model}（{tier}，第 {retry_idx + 1} 次）渲染中…",
                design_id=did,
                model=model,
                route=tier,
            )
            cmd = ["updream"]
            if project_id:
                cmd += ["--project", project_id]
            node_flags = ["--node", str(reuse_node_id)] if reuse_node_id else ["--new-node"]
            cmd += [
                "generate",
                "image",
                *node_flags,
                "--prompt",
                effective_design_prompt,
                "--model",
                model,
                "--params-json",
                str(params_file),
                "--idempotency-key",
                idem_key,
                "--wait",
            ]
            resp = _submit_media(cmd, did, tier, runner)
            if resp.get("ok"):
                data = resp.get("data", {})
                history = _generation_history(data, 'image', did, tier, runner,
                                              model=model, prompt=effective_design_prompt)
                model = history['model']
                res_url, task_id, node_id = _resolve_task_result_url(data, "image", project_id, runner)
                if task_id and not os.getenv('XIAOBAI_MEDIA_JOB_ID'):
                    _persist_active_task_locked(run_id, 'design', did, task_id, model, tier)
                if not res_url or not task_id:
                    return _pending_collection('design_id', did, task_id, tier, model, attempts)
                _emit_progress("design_done", f"参考图 {did} 生成完成（{model} · v{ver}）", design_id=did, model=model, task_id=task_id)
                local_out = run_dir / "generated" / f"{did}_v{ver}.png"
                downloaded_path: Path | None = None
                if res_url:
                    try:
                        downloaded_path = _download_url(res_url, local_out)
                    except Exception as dl_exc:
                        attempts.append({"route": tier, "model": model, "task_id": task_id, "status": "download_failed", "error": _download_failure(dl_exc, task_id)})
                        return {
                            "design_id": did,
                            "status": "download_failed",
                            "model": model,
                            "result_url": res_url,
                            "task_id": task_id,
                            "node_id": node_id or reuse_node_id,
                            "error": _download_failure(dl_exc, task_id),
                            "attempts": attempts,
                        }
                attempts.append({"route": tier, "model": model, "task_id": task_id, "node_id": node_id, "status": "completed"})
                return {
                    "design_id": did,
                    "status": "completed",
                    "model": model,
                    "task_id": task_id,
                    "node_id": node_id or reuse_node_id,
                    "result_url": res_url,
                    "local_path": str(downloaded_path) if downloaded_path else None,
                    "version": ver,
                    "attempts": attempts,
                    "route_used": tier,
                    **history,
                }
            err = resp.get("error", {})
            err_data = err.get("data") or {}
            if err_data.get("node_id"):
                reuse_node_id = str(err_data["node_id"])
            pending_tid=_durable_pending_task(err)
            if pending_tid:
                attempts.append({'route':tier,'model':model,'task_id':pending_tid,'status':'provider_pending','error':err})
                return {'design_id':did,'status':'halted','timeout_pending':True,'task_id':pending_tid,'error':err,'attempts':attempts}
            action = _classify_error(err, policy)
            attempts.append({"route": tier, "model": model, "status": "failed", "error": err, "action": action, "idempotency_key": idem_key})
            timeout_tid = _extract_task_id_from_error(err)
            if err.get("code") == "TASK_TIMEOUT" and timeout_tid:
                _persist_active_task_locked(run_id, "design", did, timeout_tid, model, tier)
                outcome, wpayload = _continue_waiting_task(
                    task_id=timeout_tid,
                    media_kind="design",
                    item_id=did,
                    model=model,
                    tier=tier,
                    project_id=project_id,
                    runner=runner,
                    max_wait_rounds=3,
                    wait_timeout="5m",
                )
                if outcome == "completed":
                    res_url, resolved_tid, node_id = _resolve_task_result_url(wpayload, "image", project_id, runner)
                    if not res_url or (resolved_tid and resolved_tid != timeout_tid):
                        return _pending_collection('design_id', did, timeout_tid, tier, model, attempts)
                    final_tid = resolved_tid or timeout_tid
                    _emit_progress("design_done", f"参考图 {did} 生成完成（{model} · v{ver}）", design_id=did, model=model, task_id=final_tid)
                    local_out = run_dir / "generated" / f"{did}_v{ver}.png"
                    downloaded_path = None
                    if res_url:
                        try:
                            downloaded_path = _download_url(res_url, local_out)
                        except Exception as dl_exc:
                            attempts.append({"route": tier, "model": model, "task_id": final_tid, "status": "download_failed", "error": _download_failure(dl_exc, final_tid)})
                            return {"design_id": did, "status": "download_failed", "result_url": res_url, "task_id": final_tid, "error": _download_failure(dl_exc, final_tid), "attempts": attempts}
                    attempts.append({"route": tier, "model": model, "task_id": final_tid, "status": "completed_after_wait"})
                    return {
                        "design_id": did,
                        "status": "completed",
                        "model": model,
                        "task_id": final_tid,
                        "node_id": node_id or reuse_node_id,
                        "result_url": res_url,
                        "local_path": str(downloaded_path) if downloaded_path else None,
                        "version": ver,
                        "attempts": attempts,
                        "route_used": tier,
                        **_generation_history(wpayload, 'image', did, tier, runner,
                                              model=model, prompt=effective_design_prompt),
                    }
                return _pending_collection('design_id', did, timeout_tid, tier, model, attempts)
            if action == "halt":
                return {"design_id": did, "status": "halted", "error": err, "attempts": attempts}
            if action == "replay_same_key" and retry_idx + 1 < max_attempts:
                idem_key = err_data.get("idempotency_key") or idem_key
                continue
            short_err = str(err.get("message") or err.get("code") or "未知错误")[:100]
            _emit_progress(
                "design_fallback",
                f"参考图 {did} 在 {model}（{tier}）失败：{short_err}，准备切换备选路由重试…",
                design_id=did,
                model=model,
                route=tier,
            )
            break

    final_error = next((attempt['error'] for attempt in reversed(attempts) if attempt.get('error')),
                       {'code': 'DESIGN_FAILED', 'message': '参考图未完成，未取得可用生成结果'})
    return {"design_id": did, "status": "failed", "attempts": attempts, "error": final_error}


_SEEDANCE_MODELS = {"sed2-5", "sed2-5-flash", "sed2", "sed2-fast", "sed2-mini", "seedance2.0", "seedance-2.0", "seedance2.5", "seedance-2.5"}
_SEEDANCE25_EDIT_PREFIX_MODELS = {"sed2-5", "sed2-5-flash"}
_WAN30_MODELS = {"wan-3.0", "wan-3.0-enhanced", "happywan"}
_HAILUO_H3_MODELS = {"hailuo-h3", "minimax-h3"}
_KLING_OMNI_MODELS = {"kling-v3-omni", "kling-omni"}


def _format_prompt_for_video_model(prompt: str, model: str, generate_type: str) -> str:
    """Translate canonical [参考图N]/[参考视频N]/[参考音频N] tags to each video model's native wire syntax."""
    text = str(prompt or "").strip()
    if not text:
        return text
    m = str(model or "").strip().lower()
    if m in _SEEDANCE_MODELS:
        text = re.sub(r"\[\s*参考图\s*(\d+)\s*\]", r"@图片\1", text)
        text = re.sub(r"\[\s*参考视频\s*(\d+)\s*\]", r"@视频\1", text)
        text = re.sub(r"\[\s*参考音频\s*(\d+)\s*\]", r"@音频\1", text)
        if m in _SEEDANCE25_EDIT_PREFIX_MODELS and generate_type == "video_edit" and not text.startswith("编辑视频："):
            text = f"编辑视频：{text}"
    elif m in _WAN30_MODELS:
        text = re.sub(r"\[\s*参考图\s*(\d+)\s*\]", r"图\1", text)
        text = re.sub(r"\[\s*参考视频\s*(\d+)\s*\]", r"视频\1", text)
        text = re.sub(r"\[\s*参考音频\s*(\d+)\s*\]", r"参考音频\1", text)
    elif m in _HAILUO_H3_MODELS:
        text = re.sub(r"\[\s*参考图\s*(\d+)\s*\]", r"<Picture \1>", text)
        text = re.sub(r"\[\s*参考视频\s*(\d+)\s*\]", r"<Video \1>", text)
        text = re.sub(r"\[\s*参考音频\s*(\d+)\s*\]", r"<Audio \1>", text)
    elif m in _KLING_OMNI_MODELS:
        text = re.sub(r"\[\s*参考图\s*(\d+)\s*\]", r"<<<image_\1>>>", text)
        text = re.sub(r"\[\s*参考视频\s*(\d+)\s*\]", r"<<<video_\1>>>", text)
    return text


_IMAGE_TAG_WS = re.compile(r"\[\s*参考图\s*(\d+)\s*\]")
_AUDIO_TAG = re.compile(r"\[\s*参考音频\s*(\d+)\s*\]")
_VIDEO_TAG = re.compile(r"\[\s*参考视频\s*(\d+)\s*\]")


def _submission_prompt(
    shot: dict[str, Any],
    images: list[dict[str, Any]],
    audios: list[dict[str, Any]] | None = None,
    state: dict[str, Any] | None = None,
    has_ref_video: bool | None = None,
) -> str:
    """Render image, audio & video numbers from exactly the references submitted on this route while preserving state/designs."""
    from .confirmed_dialogue import check_submission, submission_shot
    shot = submission_shot(shot, state or {})
    raw_prompt = str(shot.get("prompt", "") or "")
    header_match = _BINDING_HEADER.match(raw_prompt)
    header_text = header_match.group(0) if header_match else ""
    original = [r for r in shot.get("ref_images", []) if _is_concrete_ref(r)]
    body = _BINDING_HEADER.sub("", raw_prompt)
    # Compose against the untouched manual prompt on each submission, before validating
    # references. Repairs can replace the structured fields without accumulating old cues.
    route_sound = shot.get("adapter_routes", {}).get("primary", {}).get("params", {}).get("sound")
    audio_enabled = (shot.get("shot_spec") or {}).get("audio_enabled", route_sound)
    if shot.get("custom_prompt_override") and audio_enabled:
        direction = str(shot.get("voice_direction") or "").strip()
        if direction and direction not in body:
            body += f"\n声音指导：{direction}"
        dialogue = missing_dialogue(body, str(shot.get("dialogue_text") or "").strip(), direction)
        if dialogue and 'confirmed_dialogue' not in shot:
            body += f"\n台词：{dialogue}"
    body = _align_named_image_tags(body, original)
    by_url = {_resolve_ref_https_url(r): i for i, r in enumerate(images, 1) if _resolve_ref_https_url(r)}
    by_stage = {str(r["stage_ref"]): i for i, r in enumerate(images, 1) if r.get("stage_ref")}
    by_upload = {str(r["upload_id"]): i for i, r in enumerate(images, 1) if r.get("upload_id")}
    by_local = {str(r["local_path"]): i for i, r in enumerate(images, 1) if r.get("local_path")}
    by_pack = {r["pack_id"]: i for i, r in enumerate(images, 1) if r.get("pack_id")}

    def wire_index(match: re.Match[str]) -> str:
        number = int(match[1])
        ref = original[number - 1] if 1 <= number <= len(original) else {}
        index = (
            by_url.get(_resolve_ref_https_url(ref))
            or by_stage.get(str(ref.get("stage_ref") or ""))
            or by_upload.get(str(ref.get("upload_id") or ""))
            or by_local.get(str(ref.get("local_path") or ""))
            or by_pack.get(ref.get("pack_id"))
        )
        if index is None:
            raise ValueError(f"本路由未绑定正文引用的[参考图{number}]")
        return f"[参考图{index}]"

    body = _IMAGE_TAG_WS.sub(wire_index, body)

    # Align and validate [参考音频N] against the exact audio list submitted on this route
    orig_all_auds = [a for a in shot.get("ref_audios", []) if _is_concrete_ref(a)]
    orig_active_auds = [a for a in orig_all_auds if not a.get("inactive_for_shot")]
    wire_auds = (
        list(audios)
        if audios is not None
        else list(orig_active_auds)
    )
    if _AUDIO_TAG.search(body):
        aud_by_url = {_resolve_ref_https_url(a): i for i, a in enumerate(wire_auds, 1) if _resolve_ref_https_url(a)}
        aud_by_local = {str(a.get("local_path")): i for i, a in enumerate(wire_auds, 1) if a.get("local_path")}
        aud_by_key: dict[tuple[str, str], int] = {}
        aud_by_pack: dict[str, int] = {}
        aud_by_name: dict[str, list[int]] = {}
        orig_known_names: set[str] = set()
        for a in orig_all_auds:
            cn = str(a.get("canonical_name") or "").strip()
            if cn:
                orig_known_names.add(cn)
        for i, a in enumerate(wire_auds, 1):
            pid = str(a.get("pack_id") or "")
            aid = str(a.get("audio_id") or a.get("asset_code") or a.get("upload_id") or "")
            if pid and aid:
                aud_by_key[(pid, aid)] = i
            if pid and pid not in aud_by_pack:
                aud_by_pack[pid] = i
            cname = str(a.get("canonical_name") or "").strip()
            if cname:
                aud_by_name.setdefault(cname, []).append(i)

        # Named annotation lookup from BOTH header ("- [参考音频N] = <name>干声") and body ("[参考音频N]（<name>干声...）")
        named_aud_map: dict[int, int] = {}
        for tag_num, ann in re.findall(r"\[\s*参考音频\s*(\d+)\s*\]\s*=\s*([^\n·（(]+)", header_text):
            clean_ann = re.sub(r"(?:参考)?(?:角色)?干声.*$", "", ann.strip()).strip()
            cands = aud_by_name.get(clean_ann, [])
            if len(cands) == 1:
                named_aud_map[int(tag_num)] = cands[0]
            elif clean_ann in orig_known_names and not cands:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{tag_num}]（{clean_ann}）")
        for tag_num, ann in re.findall(r"\[\s*参考音频\s*(\d+)\s*\]\s*[（(]([^，,·：:）)\n]+)", body):
            clean_ann = re.sub(r"(?:参考)?干声$", "", ann.strip()).strip()
            cands = aud_by_name.get(clean_ann, [])
            if len(cands) == 1:
                old_n = int(tag_num)
                if old_n in named_aud_map and named_aud_map[old_n] != cands[0]:
                    raise ValueError(f"[参考音频{old_n}] 同时指向两条不同干声，请修正提示词")
                named_aud_map[old_n] = cands[0]
            elif clean_ann in orig_known_names and not cands:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{tag_num}]（{ann.strip()}）")

        has_inactive_auds = any(a.get("inactive_for_shot") for a in orig_all_auds)
        header_has_auds = bool(_AUDIO_TAG.search(header_text))
        # If there are inactive audios and no active-only binding header mapped them, resolve against full orig_all_auds
        # so an unannotated [参考音频1] pointing to inactive track #1 fails strictly instead of silently swapping to track #2!
        if has_inactive_auds and not header_has_auds:
            orig_aud_base = orig_all_auds
        else:
            mentioned_aud_nums = [int(n) for n in _AUDIO_TAG.findall(body)]
            use_all_base = any(n > len(orig_active_auds) for n in mentioned_aud_nums) and len(orig_all_auds) >= max(mentioned_aud_nums, default=0)
            orig_aud_base = orig_all_auds if use_all_base else orig_active_auds

        def wire_audio_index(match: re.Match[str]) -> str:
            number = int(match[1])
            if number in named_aud_map:
                return f"[参考音频{named_aud_map[number]}]"
            ref_a = orig_aud_base[number - 1] if 1 <= number <= len(orig_aud_base) else {}
            if not ref_a:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{number}]")
            if ref_a.get("inactive_for_shot"):
                raise ValueError(f"本路由未绑定正文引用的[参考音频{number}]（该音频已标记为本镜非说话人）")
            pid = str(ref_a.get("pack_id") or "")
            aid = str(ref_a.get("audio_id") or ref_a.get("asset_code") or ref_a.get("upload_id") or "")
            index = (
                aud_by_url.get(_resolve_ref_https_url(ref_a))
                or (aud_by_local.get(str(ref_a.get("local_path"))) if ref_a.get("local_path") else None)
                or (aud_by_key.get((pid, aid)) if (pid and aid) else None)
                or (aud_by_pack.get(pid) if pid else None)
            )
            if index is None:
                cname = str(ref_a.get("canonical_name") or "").strip()
                cands = aud_by_name.get(cname, [])
                if len(cands) == 1:
                    index = cands[0]
            if index is None:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{number}]")
            return f"[参考音频{index}]"

        body = _AUDIO_TAG.sub(wire_audio_index, body)

    # Determine whether this submission actually carries a reference video
    if has_ref_video is None:
        if "uploaded_clip_url" in shot and shot.get("uploaded_clip_url") is None:
            eff_has_video = False
        else:
            eff_has_video = bool(shot.get("uploaded_clip_url") or shot.get("source_clip_local") or shot.get("source_clip_asset_id"))
    else:
        eff_has_video = bool(has_ref_video)

    if not eff_has_video and _VIDEO_TAG.search(body):
        raise ValueError("本路由未提交参考视频，但正文仍引用了[参考视频N]")
    if not eff_has_video and needs_source_video(shot):
        raise ValueError("本镜要求沿用原片动作或运镜，但本路由未提交参考视频。请绑定源视频，或明确改为独立创作。")

    # Clear superseded_ref_images on the wire copy so _sync_shot_ref_index_block never mutates the already-frozen images list
    wire: dict[str, Any] = {
        **shot,
        "ref_images": list(images),
        "ref_audios": list(wire_auds),
        "superseded_ref_images": [],
        "prompt": body,
    }
    if not eff_has_video:
        wire["source_clip_local"] = None
        wire["source_clip_asset_id"] = None
        wire["uploaded_clip_url"] = None
    _sync_shot_ref_index_block(wire, state)
    if not eff_has_video and _VIDEO_TAG.search(wire.get("prompt", "")):
        # Strip any dangling [参考视频1] synthesized by shot_spec when no ref video is actually submitted
        wire["prompt"] = re.sub(r"参考\s*\[\s*参考视频\s*\d+\s*\][^，。；;]*[，。；;]?", "", wire["prompt"])
        wire["prompt"] = re.sub(r"^\s*-\s*\[\s*参考视频\s*\d+\s*\][^\n]*\n?", "", wire["prompt"], flags=re.MULTILINE)
    result = apply_submission_defaults(shot, wire["prompt"], images, bool(audio_enabled), state)
    return check_submission(shot, raw_prompt, result, bool(audio_enabled))


def _execute_checked_video_shot(*args, **kwargs):
    result = _execute_single_video_shot(*args, **kwargs)
    shot, dry_run = args[2], args[5]
    if not dry_run and result.get('status') == 'completed':
        from .video_read import generation_tech_fields
        generation_tech_fields(result, shot)
    return result


def _quote_continuation(run_dir, shot, state, completed_predecessors):
    """Validate quote metadata only; a quote never creates or resolves a Take."""
    from shared.video_continuation import graph, selected_take
    indexed, parents = graph(state['video_shots'])
    source_id = parents[shot['shot_id']]
    # Only successful earlier dry-run nodes in this exact invocation qualify.
    # An old completed Take must not replace a parent being regenerated here.
    if source_id in completed_predecessors:
        return shot
    take = selected_take(indexed[source_id])
    if take['version'] < 1 or not isinstance(take['local_path'], str):
        raise ValueError(f"接续来源 {source_id} 的原 Take 版本或文件身份无效")
    path = Path(take['local_path'])
    if not path.is_absolute() or not path.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError(f"接续来源 {source_id} 的原 Take 文件不属于当前方案")
    return shot


def _continuation_inputs(run_id, run_dir, shot, state, project_id, dry_run,
                         quote_predecessors=frozenset()):
    """Build wire-only references from the exact approved source Take."""
    from shared.video_continuation import selected_take
    from shared import db
    source_id = shot.get('continue_from_shot')
    if not source_id:
        return shot
    if dry_run:
        return _quote_continuation(run_dir, shot, state, quote_predecessors)
    source = next((item for item in state['video_shots'] if item['shot_id'] == source_id), None)
    if source is None:
        raise ValueError(f"镜头 {shot['shot_id']} 缺少接续来源 {source_id}")
    job_id = os.getenv('XIAOBAI_MEDIA_JOB_ID')
    approved = get_domain_generation_auth(state, 'video') or {}
    if job_id and source_id in approved.get('approved_shot_ids', []):
        indexes = [index for index, take in enumerate(source.get('takes', [])) if take.get('media_job_id') == job_id]
        if len(indexes) != 1:
            raise ValueError(f"镜头 {shot['shot_id']} 的来源 {source_id} 在本次原任务 {job_id} 中有 {len(indexes)} 个 Take，须唯一")
        source = {**source, 'active_take_index': indexes[0]}
    take = selected_take(source)
    path = Path(take['local_path']).resolve()
    if not path.is_relative_to(run_dir.resolve()) or not path.is_file():
        raise ValueError(f"镜头 {shot['shot_id']} 的来源 {source_id} Take {take['take_id']} 原文件未就绪")
    identity = {**take, 'local_path': path.relative_to(run_dir).as_posix()}
    binding = shot.get('continuation_binding') or {}
    if binding and binding.get('media_job_id') == job_id:
        if binding['source_take'] != identity or binding['source_sha256'] != sha256_file(path):
            raise ValueError(f"镜头 {shot['shot_id']} 原接续 Take {binding['source_take']['take_id']} 已变化，禁止换源")
        tail = run_dir / binding['tail_path']
        if not tail.resolve().is_relative_to(run_dir.resolve()) or not tail.is_file() or sha256_file(tail) != binding['tail_sha256']:
            raise ValueError(f"镜头 {shot['shot_id']} 原接续尾帧缺失或校验失败，须恢复原文件")
    else:
        source_sha = sha256_file(path)
        token = db.fingerprint([source_id, identity, source_sha])
        folder = run_dir / 'preprocessed' / 'tail_frames'
        raw = folder / (token + '-raw.png')
        tail = folder / (token + '.png')
        extract_tail_frame(path, raw, tail_offset_sec=.08)
        tail = Path(ensure_min_image_side(raw, tail, min_side=320)['dst'])
        binding = {'version': 1, 'media_job_id': job_id, 'source_shot_id': source_id,
                   'source_take': identity, 'source_sha256': source_sha, 'tail_sha256': sha256_file(tail),
                   'tail_path': tail.relative_to(run_dir).as_posix(), 'tail_offset_sec': .08}
        binding['tail_local_path'] = str(tail)
        if not dry_run:
            with _run_state_lock(run_id):
                live = load_run_state(run_id)
                child = next(item for item in live['video_shots'] if item['shot_id'] == shot['shot_id'])
                child['continuation_binding'] = binding
                save_run_state(live)
    uploaded = upload_asset_cached(tail, run_dir.parent / 'upload_cache.json', project_id=project_id, dry_run=dry_run)
    refs = [*shot.get('ref_images', []), {'kind': 'tail_frame', 'continuation_from_shot': source_id,
        'role_tag': '前段尾帧接续', 'local_path': str(tail), 'uploaded_url': uploaded['url'],
        'owner_name': f'前段 {source_id} 尾帧', 'source_take_id': take['take_id']}]
    number = sum(_is_concrete_ref(ref) for ref in refs)
    prompt = str(shot.get('prompt') or '') + (f'\n【前段尾帧接续】以[参考图{number}]作为前段 {source_id} '
             '实际结尾的接续参考，保持人物站位、朝向、服装、光影与空间轴线。')
    return {**shot, 'prompt': prompt, 'ref_images': refs, 'continuation_binding': binding,
            'generation_mode': '定妆图生视频' if shot.get('generation_mode') in {None, '文生视频'} else shot.get('generation_mode')}


def _recover_continuation(run_dir, shot, state, runner):
    """A prior SQL request is collected without opening its source or tail again."""
    execution = state.get('generation_execution') or {}
    job_id = os.getenv('XIAOBAI_MEDIA_JOB_ID')
    if execution.get('job_id') != job_id or not job_id:
        return None
    originals = [row for row in execution['original_attempts'] if row['item_id'] == shot['shot_id']]
    if not originals:
        return None
    return _recover_original_generation(run_dir, shot, 'video', originals, runner)


def _recover_original_generation(run_dir, item, kind, originals, runner):
    """Recover a frozen original identity before validating inputs for new work."""
    from shared.provider import request_key, submit_and_wait
    job_id = os.environ['XIAOBAI_MEDIA_JOB_ID']
    id_key = 'design_id' if kind == 'image' else 'shot_id'
    identifier = item[id_key]
    # Prefer a completed/accepted original over a preceding rejected fallback.
    original = min(originals, key=lambda row: {'completed': 0, 'accepted': 1, 'unknown': 2,
                   'submitting': 2}.get(row['state'], 3))
    tier = next(tier for tier in ('primary', 'fallback_1', 'fallback_2')
                if request_key(job_id, kind, identifier, tier) == original['request_key'])
    reply = submit_and_wait(['updream', 'generate', kind, '--wait'], identifier, tier, runner, existing_only=True)
    evidence = original['receipt'].get('continuation')
    result = {id_key: identifier, 'route_used': tier, 'model': None,
              'task_id': original['task_id'], 'attempts': []}
    if evidence:
        result['continuation_binding'] = evidence
    if not reply.get('ok'):
        error = reply.get('error') or {'code': 'COLLECTION_FAILED', 'message': '原生成任务回执尚未确认'}
        if kind == 'video' and error.get('code') in video_policy.REFUSALS:
            prior = reply.get('video_input') or {}
            result.update(model=prior.get('model'),content_policy_blocked=True,
                          attempts=[{**prior, 'route':tier, 'status':'failed', 'error':error,
                                     'error_category':'content_policy','task_id':original['task_id']}])
        return {**result, 'status': 'halted', 'error': error}
    # Accepted siblings may still require polling after the job's collection budget is spent.
    previous = (item.get('attempts') or [None])[-1]
    if (os.getenv('XIAOBAI_MEDIA_COLLECTION_EXHAUSTED') and isinstance(previous, dict)
            and previous.get('status') == 'download_failed' and previous.get('task_id') == original['task_id']):
        from shared.errors import artifact_download_error, record
        data = record(record(previous.get('error')).get('data'))
        # The counter advances on pause. The final granted lease still gets its download.
        if data.get('last_download_failed') is True:
            return {**result, 'status': 'download_failed',
                    'error': artifact_download_error(original['task_id'], data.get('cause'))}
    result.update(_generation_history(reply.get('data') or {}, kind, identifier, tier, runner))
    url, task_id, node = _resolve_task_result_url(reply.get('data') or {}, kind, None, runner)
    if not url:
        return {**result, 'status': 'halted', 'error': {'code': 'COLLECTION_FAILED',
                'message': '原生成任务已完成但结果地址缺失', 'data': {'task_id': original['task_id']}}}
    extension = '.png' if kind == 'image' else '.mp4'
    version = _next_take_version(item.get('takes'), run_dir / 'generated' / (identifier + extension),
                                 floor=item.get('take_version_floor', 0))
    target = run_dir / 'generated' / f'{identifier}_v{version}{extension}'
    try:
        path = _download_url(url, target)
        if kind == 'video':
            result['duration_actual_sec'] = probe_media(path)['duration_sec']
    except Exception as error:
        from shared import telemetry
        failure = _download_failure(error, original['task_id'])
        telemetry.event('generation.original_download_failed', level=40, media_kind=kind, item_id=identifier,
                        task_id=original['task_id'], reason=failure['message'], expected_files=1, actual_files=0)
        attempt = {'route': tier, 'task_id': original['task_id'], 'status': 'download_failed', 'error': failure}
        return {**result, 'status': 'download_failed', 'error': failure, 'attempts': [attempt]}
    result.update(status='completed', task_id=task_id, node_id=node, result_url=url,
                  local_path=str(path), version=version)
    return result


def _execute_single_video_shot(
    run_id: str,
    run_dir: Path,
    shot: dict[str, Any],
    policy: dict[str, Any],
    project_id: str | None,
    dry_run: bool,
    runner: CommandRunner,
    is_repair: bool = False,
    state_snapshot: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    original_attempts: list[dict[str, Any]] | None = None,
    quote_predecessors: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    sid = shot["shot_id"]
    if not dry_run:
        committed=committed_result(shot,'video')
        if committed:
            _reconcile_committed_provider_attempts(sid,'video',runner)
            return committed
        if original_attempts and runner is default_updream_runner:
            return _recover_original_generation(run_dir, shot, 'video', original_attempts, runner)
        if shot.get('continue_from_shot') and runner is default_updream_runner:
            recovered = _recover_continuation(run_dir, shot, state_snapshot or {}, runner)
            if recovered is not None:
                return recovered
    routes = shot.get("adapter_routes", {})
    tier_order = ["primary", "fallback_1", "fallback_2"]
    if shot.get("prefer_route") in routes:
        pref = shot["prefer_route"]
        tier_order = [pref] + [t for t in tier_order if t != pref]
    elif is_repair and shot.get("attempts"):
        # Remember non-transient model incompatibilities (CONTENT_POLICY / INVALID_INPUT / Chinese UPSTREAM_ERROR copyright)
        # so repair runs don't blindly hit the exact same rejected model first!
        bad_tiers: set[str] = set()
        for prev in shot.get("attempts", []):
            if prev.get("status") == "failed" and prev.get("action") == "switch_fallback":
                err_code = str((prev.get("error") or {}).get("code") or "")
                err_msg = str((prev.get("error") or {}).get("message") or "")
                if (
                    err_code in ("INVALID_INPUT", "CONTENT_POLICY", "UPSTREAM_ERROR")
                    or "CONTENT_POLICY" in err_msg
                    or any(k in err_msg for k in ("版权限制", "侵犯版权", "敏感", "违规", "合规"))
                ):
                    if prev.get("route"):
                        bad_tiers.add(str(prev["route"]))
        if bad_tiers:
            tier_order = [t for t in tier_order if t not in bad_tiers] + [t for t in tier_order if t in bad_tiers]

    ver = _next_take_version(shot.get("takes"), run_dir / "generated" / f"{sid}.mp4",
                             floor=shot.get('take_version_floor', 0))

    if not dry_run and shot.get("active_task_id"):
        recovered = _try_recover_inflight_task(run_id, run_dir, "video", shot, project_id, runner)
        if recovered is not None:
            return recovered

    field_map = policy.get("updream_field_map", {}).get("video", {})
    if shot.get('continue_from_shot'):
        shot = _continuation_inputs(run_id, run_dir, shot, state_snapshot, project_id, dry_run,
                                    quote_predecessors)
    # Deduplicate superseded refs BEFORE freezing params['ref_images'] so wire indices stay strictly 1:1
    prep_shot = {**shot, "ref_images": list(shot.get("ref_images", []))}
    if state_snapshot is not None:
        deduplicate_superseded_refs(prep_shot, state_snapshot)
    selected_images = _selected_image_refs(prep_shot.get("ref_images", []))
    ref_img_urls = [_resolve_ref_https_url(r) for r in selected_images]
    selected_audios = [
        a
        for a in shot.get("ref_audios", [])
        if not a.get("inactive_for_shot") and _resolve_ref_https_url(a)
    ]
    ref_aud_urls = [_resolve_ref_https_url(a) for a in selected_audios]
    clip_url = shot.get("uploaded_clip_url")
    max_attempts = _retry_limit(policy) + 1
    # canvas_sync_policy: qc_repair_attempt reuses existing shot node_id
    reuse_node_id = str(shot["node_id"]) if (is_repair and shot.get("node_id")) else None

    target_duration = round(float(shot.get("duration_sec") or 0))
    failed_wires: set[str] = set()
    rejected = video_policy.rejected_inputs(shot.get('attempts') or [])
    attempts: list[dict[str, Any]] = []
    for tier in tier_order:
        if cancel_event is not None and cancel_event.is_set():
            return {"shot_id": sid, "status": "halted", "error": {"code": "CANCELLED_BY_HALT", "message": "同批其他镜头触发中止，已跳过本镜后续重试"}, "attempts": attempts}
        rc = routes.get(tier)
        if not rc:
            continue
        model = rc["model"]
        params = dict(rc["params"])
        wire_duration = params.get("duration")
        explicit = shot.get("duration_explicit")
        if explicit and wire_duration == -1:
            # Some automatic-duration routes also accept the explicit duration mode
            # used to avoid reserving excess credits.
            fixed = policy.get("low_credit_explicit_duration", {})
            fixed_bounds = _duration_bounds(fixed.get("fallback_duration_mode", ""))
            if model in fixed.get("applies_to_models", []) and fixed_bounds and fixed_bounds[0] <= target_duration <= fixed_bounds[1]:
                wire_duration = params["duration"] = target_duration
        # A route must preserve the authorized runtime; never silently shorten it.
        shorter_fallback = tier != "primary" and wire_duration is not None and 0 < wire_duration < target_duration
        if (explicit and wire_duration != target_duration) or shorter_fallback:
            attempts.append({
                "route": tier, "model": model, "status": "skipped",
                "error": {"code": "UNSUPPORTED_DURATION", "message": f"本路由无法按镜头计划提交 {target_duration} 秒"},
            })
            continue
        if dry_run:
            if needs_source_video(shot) and not any(shot.get(key) for key in (
                    'source_clip_local', 'source_clip_asset_id', 'uploaded_clip_url')):
                return {'shot_id': sid, 'status': 'failed', 'attempts': attempts,
                        'error': {'code': 'MISSING_LOCAL_ASSETS',
                                  'message': '镜头要求参考视频，但方案没有绑定原参考视频'}}
            # Quotes use metadata only. Check authored dialogue without fetching or inventing wire refs.
            from .confirmed_dialogue import submission_shot
            try:
                submission_shot(shot, state_snapshot or {})
            except ValueError as exc:
                return {'shot_id':sid, 'status':'failed', 'attempts':attempts,
                        'error':{'code':'REFERENCE_MISMATCH', 'message':str(exc)}}
            return {
                "shot_id": sid, "status": "completed", "dry_run": True, "route_used": tier,
                "model": model, "params": params, "local_path": shot.get("source_clip_local"),
                "version": ver, "attempts": [*attempts, {"route": tier, "model": model, "status": "dry_run_ok"}],
            }
        gen_type = str(params.get("generate_type") or "ref2v")
        if shot.get('continue_from_shot') and gen_type == 't2v':
            gen_type = 'ref2v'
            params['generate_type'] = gen_type
        eff_videos = [clip_url] if clip_url else []

        # Live reference-model modality guard:
        # - Never submit video_edit without a video, or ref2v with 0 references
        # - Never silently drop ref_images into t2v when reference images exist on a reference-driven mode!
        if model in _WAN30_MODELS or model in _SEEDANCE_MODELS or model == "paiwo-v7":
            if model == "paiwo-v7" and gen_type == "t2v" and (ref_img_urls or eff_videos or ref_aud_urls):
                # Free-create shots can gain references after compilation.
                # Preserve those bindings in V7's reference-capable operation.
                gen_type = "ref2v"
            if gen_type == "video_edit" and not eff_videos:
                gen_type = "ref2v" if (ref_img_urls or ref_aud_urls) else "t2v"
            if gen_type == "t2v" and ref_img_urls and shot.get("generation_mode") in ("多图配干声重拍", "定妆图生视频", "原片视觉换角"):
                gen_type = "ref2v"
            if gen_type == "ref2v" and not eff_videos and not ref_img_urls and not ref_aud_urls:
                gen_type = "t2v"
            params["generate_type"] = gen_type
            if gen_type == "t2v":
                params.pop("keep_original_sound", None)
                params.pop("ref_videos", None)
                params.pop("ref_images", None)
                params.pop("audio_urls", None)

        rc_fmap = rc.get("updream_field_map") or field_map.get("by_generate_type", {}).get(gen_type, {}) or field_map
        op_limits = _resolve_op_constraints(policy, model, gen_type)

        # Enforce live operation_constraints (orientation-preserving aspect_ratio fallback: 3:4 -> 9:16 portrait!)
        allowed_ar = op_limits.get("aspect_ratios")
        if allowed_ar and params.get("aspect_ratio") and params["aspect_ratio"] not in allowed_ar:
            req_ar = str(params["aspect_ratio"])
            if req_ar in ("3:4", "9:16", "2:3", "4:5"):
                params["aspect_ratio"] = "9:16" if "9:16" in allowed_ar else ("3:4" if "3:4" in allowed_ar else allowed_ar[0])
            else:
                params["aspect_ratio"] = "16:9" if "16:9" in allowed_ar else allowed_ar[0]

        max_v = int(op_limits.get("max_ref_videos", 10))
        has_wire_video = bool(eff_videos and max_v > 0)
        if has_wire_video:
            eff_videos = eff_videos[:max_v]
            params[rc_fmap.get("ref_videos") or rc_fmap.get("ref_videos_field", "ref_videos")] = eff_videos

        wire_images = []
        if ref_img_urls:
            max_i = int(
                op_limits.get("max_ref_images_with_video", op_limits.get("max_ref_images", 10))
                if has_wire_video
                else op_limits.get("max_ref_images", 10)
            )
            if max_i > 0:
                wire_images = selected_images[:max_i]
                params[rc_fmap.get("ref_images") or rc_fmap.get("ref_images_field", "ref_images")] = ref_img_urls[:max_i]

        wire_audios: list[dict[str, Any]] = []
        if ref_aud_urls and op_limits.get("supports_audio_url", True) and int(op_limits.get("max_ref_audios", 0)) > 0:
            max_a = int(op_limits.get("max_ref_audios", 3))
            wire_audios = selected_audios[:max_a]
            params[rc_fmap.get("ref_audios") or rc_fmap.get("ref_audios_field", "audio_urls")] = ref_aud_urls[:max_a]

        try:
            canonical_prompt = _submission_prompt(
                shot, wire_images, wire_audios, state=state_snapshot, has_ref_video=has_wire_video
            )
        except ValueError as exc:
            attempts.append({"route": tier, "model": model, "status": "failed",
                             "error": {"code": "REFERENCE_MISMATCH", "message": str(exc)}})
            continue
        effective_prompt = _format_prompt_for_video_model(canonical_prompt, model, gen_type)

        wire_digest = video_policy.wire_digest(model, effective_prompt, params)
        duplicate = wire_digest in failed_wires
        digest = video_policy.fingerprint(effective_prompt, params)
        unchanged = (model,digest) in rejected or (model,digest[:16]) in rejected
        params_file = run_dir / "params" / f"{sid}_{tier}.json"
        params_file.parent.mkdir(parents=True, exist_ok=True)
        params_file.write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")

        idem_key = f"vid-{sid}-{tier}-{uuid.uuid4().hex[:10]}"
        for retry_idx in range(max_attempts):
            if not unchanged and not duplicate:
                _emit_progress(
                    "video_submit",
                    f"{sid} 正在核对 {model} 的生成请求（{tier}，第 {retry_idx + 1} 次）",
                    shot_id=sid,
                    model=model,
                    route=tier,
                )
            cmd = ["updream"]
            if project_id:
                cmd += ["--project", project_id]
            node_flags = ["--node", reuse_node_id] if reuse_node_id else ["--new-node"]
            wait_timeout_str = "15m" if float(shot.get("duration_sec") or 0) >= 8.0 else "10m"
            cmd += [
                "generate",
                "video",
                *node_flags,
                "--prompt",
                effective_prompt,
                "--model",
                model,
                "--params-json",
                str(params_file),
                "--idempotency-key",
                idem_key,
                "--wait",
                "--wait-timeout",
                wait_timeout_str,
            ]
            take_input = {'prompt': canonical_prompt, 'ref_images': wire_images}
            resp = _submit_media(cmd, sid, tier, runner, continuation=shot.get('continuation_binding'),
                                 take_input=take_input, unchanged=unchanged, duplicate=duplicate)
            if resp.get('duplicate_video_route'):
                _emit_progress("video_fallback", f"{sid} 已跳过与失败请求完全相同的备用方案",
                               shot_id=sid, model=model, route=tier)
                break
            if resp.get("ok"):
                data = resp.get("data", {})
                history = _generation_history(data, 'video', sid, tier, runner,
                                              model=model, prompt=effective_prompt, take_input=take_input)
                model = history['model']
                res_url, task_id, node_id = _resolve_task_result_url(data, "video", project_id, runner)
                if task_id and not os.getenv('XIAOBAI_MEDIA_JOB_ID'):
                    _persist_active_task_locked(run_id, 'video', sid, task_id, model, tier)
                if not res_url or not task_id:
                    return _pending_collection('shot_id', sid, task_id, tier, model, attempts)
                _emit_progress(
                    "video_download",
                    f"{sid} 云端生成完成（{model}），正在下载成片到本地…",
                    shot_id=sid,
                    model=model,
                    route=tier,
                    task_id=task_id,
                )
                local_out = run_dir / "generated" / f"{sid}_v{ver}.mp4"
                downloaded_path: Path | None = None
                dur_actual = float(shot["duration_sec"])
                if res_url:
                    try:
                        downloaded_path = _download_url(res_url, local_out)
                        dur_actual = probe_media(downloaded_path)["duration_sec"]
                    except Exception as dl_exc:
                        attempts.append(
                            {
                                "route": tier,
                                "model": model,
                                "task_id": task_id,
                                "node_id": node_id or reuse_node_id,
                                "idempotency_key": idem_key,
                                "status": "download_failed",
                                "error": _download_failure(dl_exc, task_id),
                            }
                        )
                        return {
                            "shot_id": sid,
                            "status": "download_failed",
                            "route_used": tier,
                            "model": model,
                            "task_id": task_id,
                            "node_id": node_id or reuse_node_id,
                            "result_url": res_url,
                            "local_path": None,
                            "error": _download_failure(dl_exc, task_id),
                            "attempts": attempts,
                        }
                _emit_progress(
                    "video_done",
                    f"{sid} 已完成（{model} · v{ver}，{dur_actual:.1f}s）",
                    shot_id=sid,
                    model=model,
                    route=tier,
                    task_id=task_id,
                )
                attempts.append(
                    {
                        "route": tier,
                        "model": model,
                        "task_id": task_id,
                        "node_id": node_id or reuse_node_id,
                        "idempotency_key": idem_key,
                        "status": "completed",
                    }
                )
                return {
                    "shot_id": sid,
                    "status": "completed",
                    "ref_images": wire_images,
                    "continuation_binding": shot.get('continuation_binding'),
                    "prompt": canonical_prompt,
                    "route_used": tier,
                    "model": model,
                    "task_id": task_id,
                    "node_id": node_id or reuse_node_id,
                    "result_url": res_url,
                    "local_path": str(downloaded_path) if downloaded_path else None,
                    "duration_actual_sec": dur_actual,
                    "version": ver,
                    "attempts": attempts,
                    **history,
                }

            err = resp.get("error", {})
            err_data = err.get("data") or {}
            if err_data.get("node_id"):
                reuse_node_id = str(err_data["node_id"])
            pending_tid=_durable_pending_task(err)
            if pending_tid:
                attempts.append({'route':tier,'model':model,'task_id':pending_tid,'status':'provider_pending','error':err})
                return {'shot_id':sid,'status':'halted','timeout_pending':True,'task_id':pending_tid,'error':err,'attempts':attempts}
            if err.get('code') == video_policy.UNCHANGED:
                attempts.append({'route':tier, 'model':model, 'status':'skipped', 'error_category':'content_policy',
                                 'input_fingerprint':digest, 'error':err})
                break
            action = _classify_error(err, policy)
            metadata = {}
            if err.get('code') in video_policy.REFUSALS:
                # The receipt wins over mutable local params on every re-claim.
                original = resp.get('video_input', {'model':model, 'input_fingerprint':digest})
                metadata = {'error_category':'content_policy', **original}
                if original:
                    rejected.add((original['model'],original['input_fingerprint']))
                if not original or err.get('code') == video_policy.TERMINAL:
                    action = 'halt'
                elif action != 'halt':
                    action = 'switch_fallback'
            attempts.append(
                {
                    "route": tier,
                    "model": model,
                    "status": "failed",
                    "error": err,
                    "action": action,
                    "idempotency_key": idem_key,
                    **metadata,
                }
            )
            timeout_tid = _extract_task_id_from_error(err)
            # CRITICAL: Handle TASK_TIMEOUT with a task_id EVEN on the final retry attempt!
            # NEVER clear active_task_id and switch to fallback_1 if the cloud task may still be running (prevents double billing!).
            if err.get("code") == "TASK_TIMEOUT" and timeout_tid:
                _persist_active_task_locked(run_id, "video", sid, timeout_tid, model, tier)
                outcome, wpayload = _continue_waiting_task(
                    task_id=timeout_tid,
                    media_kind="video",
                    item_id=sid,
                    model=model,
                    tier=tier,
                    project_id=project_id,
                    runner=runner,
                    max_wait_rounds=3,
                    wait_timeout="10m",
                )
                if outcome == "completed":
                    res_url, resolved_tid, node_id = _resolve_task_result_url(wpayload, "video", project_id, runner)
                    if not res_url or (resolved_tid and resolved_tid != timeout_tid):
                        return _pending_collection('shot_id', sid, timeout_tid, tier, model, attempts)
                    final_tid = resolved_tid or timeout_tid
                    _emit_progress(
                        "video_download",
                        f"{sid} 云端生成完成（{model}，续等回收），正在下载成片到本地…",
                        shot_id=sid,
                        model=model,
                        route=tier,
                        task_id=final_tid,
                    )
                    local_out = run_dir / "generated" / f"{sid}_v{ver}.mp4"
                    downloaded_path = None
                    dur_actual = float(shot["duration_sec"])
                    if res_url:
                        try:
                            downloaded_path = _download_url(res_url, local_out)
                            dur_actual = probe_media(downloaded_path)["duration_sec"]
                        except Exception as dl_exc:
                            attempts.append({"route": tier, "model": model, "task_id": final_tid, "status": "download_failed", "error": _download_failure(dl_exc, final_tid)})
                            return {
                                "shot_id": sid,
                                "status": "download_failed",
                                "route_used": tier,
                                "model": model,
                                "task_id": final_tid,
                                "node_id": node_id or reuse_node_id,
                                "result_url": res_url,
                                "local_path": None,
                                "error": _download_failure(dl_exc, final_tid),
                                "attempts": attempts,
                            }
                    _emit_progress(
                        "video_done",
                        f"{sid} 已完成（{model} · v{ver}，{dur_actual:.1f}s）",
                        shot_id=sid,
                        model=model,
                        route=tier,
                        task_id=final_tid,
                    )
                    attempts.append({"route": tier, "model": model, "task_id": final_tid, "status": "completed_after_wait"})
                    return {
                        "shot_id": sid,
                        "status": "completed",
                        "ref_images": wire_images,
                        "continuation_binding": shot.get('continuation_binding'),
                        "prompt": canonical_prompt,
                        "route_used": tier,
                        "model": model,
                        "task_id": final_tid,
                        "node_id": node_id or reuse_node_id,
                        "result_url": res_url,
                        "local_path": str(downloaded_path) if downloaded_path else None,
                        "duration_actual_sec": dur_actual,
                        "version": ver,
                        "attempts": attempts,
                        **_generation_history(wpayload, 'video', sid, tier, runner,
                                              model=model, prompt=effective_prompt, take_input=take_input),
                    }
                return _pending_collection('shot_id', sid, timeout_tid, tier, model, attempts)
            if action == "halt":
                _emit_progress(
                    "video_halted",
                    f"{sid} 在 {model} 中止：{str(err.get('message') or err.get('code') or '')[:120]}",
                    shot_id=sid,
                    model=model,
                    route=tier,
                )
                return {"shot_id": sid, "status": "halted", "error": err, "attempts": attempts,
                        **({'content_policy_blocked':True} if metadata else {})}
            if action == "replay_same_key" and retry_idx + 1 < max_attempts:
                _emit_progress(
                    "video_retry",
                    f"{sid} 遇到 {err.get('code') or '超时/网络抖动'}，保持幂等键短暂退避后继续重试 {model}…",
                    shot_id=sid,
                    model=model,
                    route=tier,
                )
                if runner is default_updream_runner:
                    time.sleep(min(6.0, 2.0 * (retry_idx + 1)))
                idem_key = err_data.get("idempotency_key") or idem_key
                continue
            failed_digest = resp.get('failed_wire_digest', wire_digest)
            if failed_digest:
                failed_wires.add(failed_digest)
            short_err = str(err.get("message") or err.get("code") or "未知错误")[:100]
            _emit_progress(
                "video_fallback",
                f"{sid} 在 {model}（{tier}）失败：{short_err}，正在检查其他可用方案…",
                shot_id=sid,
                model=model,
                route=tier,
            )
            break

    return video_policy.aggregate(sid, attempts)


def _merge_active_receipt(item, result):
    if result['status'] != 'completed' and not result.get('original_terminal'):
        return
    active = item.get('active_task_id')
    if active and str(active) != str(result.get('task_id')):
        raise ValueError('原任务已变更，拒绝合并不同任务的回执')
    _clear_active_task(item)


def _merge_design_result(run_id: str, dres: dict[str, Any], img_cost: int) -> dict[str, Any]:
    """Merge one receipt while preserving takes, cost dedupe and dependent URLs."""
    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        d_live = next((x for x in live.get("design_image_stage", []) if x["design_id"] == dres["design_id"]), None)
        if d_live is not None:
            if dres['status']=='completed':reuse_completion(d_live,dres)
            _merge_active_receipt(d_live, dres)
            d_live["status"] = dres["status"]
            d_live.setdefault("attempts", []).extend(dres.get("attempts", []))
            if dres.get("node_id"):
                d_live["node_id"] = dres["node_id"]
            if dres["status"] == "completed":
                d_live["model_used"] = dres.get("model")
                d_live["result_url"] = dres.get("result_url")
                d_live["local_path"] = dres.get("local_path")
                d_live.pop("repair_note", None)
                if not dres.get('reused'):
                    takes = list(d_live.get("takes") or [])
                    ver_num = int(dres.get("version") or (len(takes) + 1))
                    takes.append(
                        {
                            "take_id": f"{dres['design_id']}_v{ver_num}",
                            "version": ver_num,
                            "local_path": dres.get("local_path"),
                            "result_url": dres.get("result_url"),
                            "model": dres.get("model"),
                            "route_used": dres.get("route_used"),
                            **{k: dres[k] for k in ('prompt', 'generation_input_ref', 'input_history_status') if k in dres},
                            "task_id": dres.get("task_id"),
                            "media_job_id": os.getenv('XIAOBAI_MEDIA_JOB_ID'),
                            "estimated_credits": img_cost,
                            "created_at": _now_iso(),
                        }
                    )
                    d_live["takes"] = takes
                    d_live["active_take_index"] = len(takes) - 1
                    live["credits_spent"] = int(live.get("credits_spent", 0)) + img_cost
                # Propagate bound URLs/paths to referencing shots & chained designs
                stage_key = f"design:{dres['design_id']}"
                for sh in live.get("video_shots", []):
                    for ref in sh.get("ref_images", []):
                        if ref.get("stage_ref") == stage_key:
                            if dres.get("result_url"):
                                ref["uploaded_url"] = dres["result_url"]
                            if dres.get("local_path"):
                                ref["local_path"] = dres["local_path"]
                for d_other in live.get("design_image_stage", []):
                    for ref in d_other.get("ref_images", []):
                        if ref.get("stage_ref") == stage_key:
                            if dres.get("result_url"):
                                ref["uploaded_url"] = dres["result_url"]
                            if dres.get("local_path"):
                                ref["local_path"] = dres["local_path"]
        _recompute_summary(live)
        save_run_state(live)
        return live


def _design_receipt(future, did):
    """Keep worker failures on the original item, without exposing raw provider errors."""
    try:
        result = future.result()
        if (not isinstance(result, dict) or result.get('design_id') != did
                or not isinstance(result.get('status'), str)):
            raise ValueError('Image worker returned an invalid receipt identity or status')
        return result
    except Exception as exc:
        from shared import telemetry
        from shared.failure_diagnostics import exception_chain
        failure = (exc.failure if isinstance(exc, OperationError) else
                   Failure('WORKER_EXCEPTION', '图片执行中断，需要核对原请求', 'image_execution',
                           '保留排查编号，查询原任务后再决定下一步', False, 'unknown'))
        error = failure.public(reference=uuid.uuid4().hex)
        telemetry.event('generation.image_worker_failed', level=40, design_id=did,
                        error=error, exceptions=exception_chain(exc))
        return {'design_id': did, 'status': 'failed', 'attempts': [], 'error': error}


def _design_batch_interrupted(active, prior):
    # Successful peers admitted in this same validated batch need no re-check.
    # Drain any earlier slot or a fresh failure before making another admission.
    for future, did in active.items():
        if future.done():
            if future in prior or future.cancelled() or future.exception() is not None:
                return True
            result = future.result()
            if not isinstance(result, dict) or result.get('design_id') != did or result.get('status') != 'completed':
                return True
    return False


def _run_design_stage(run_id, rdir, target_designs, phase, policy, project_id, dry_run,
                      max_concurrency, runner, img_cost, execution_mode, wave_control):
    """Refill free slots only after the parent receipt has been merged under the run lock."""
    from .design_settings import estimated_credits
    costs = {item['design_id']: estimated_credits(item, policy, img_cost) for item in target_designs}
    selected = set(costs)
    remaining = set(selected)
    workers = max(1, min(max_concurrency, configured('GENERATION_CONCURRENCY'), len(selected)))
    completed_this_round = set()
    results = []
    active = {}
    scheduling_error = None
    fatal = False
    blocked = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while active or remaining:
            if fatal and not active and not wave_control.stopping:
                # Include every original attempt, even beyond the current pool size.
                wave_control.stop_new()
            if (remaining and len(active) < workers and scheduling_error is None
                    and (not fatal or wave_control.stopping) and not any(f.done() for f in active)):
                try:
                    state = load_run_state(run_id)
                    designs = {d['design_id']: d for d in state.get('design_image_stage', [])}
                    if not remaining <= designs.keys():
                        raise PermissionError('PLAN_VERSION_STALE: 待生成的参考图已移除。')
                    # A selected repair's old Take stays unavailable while in flight or pending.
                    completed = {key for key, d in designs.items()
                                 if key not in selected and d.get('status') == 'completed'} | completed_this_round
                    ready, stopped = wave_control.ready(designs, remaining, completed, dependencies,
                                                        workers - len(active), 'design_id', 'image')
                    results.extend(stopped)
                    remaining.difference_update(row['design_id'] for row in stopped)
                    if ready:
                        _validate_generation_auth_and_isolation(run_id, state, phase, ready, [], [], dry_run)
                    prior = set(active)
                    for design in ready:
                        # A peer can finish during validation, merge, or even the preceding submit.
                        # Drain it before granting another slot.
                        if _design_batch_interrupted(active, prior):
                            break
                        did = design['design_id']
                        future = pool.submit(copy_context().run, _execute_single_design_image, run_id,
                                             rdir, design, state['aspect_ratio'], policy, project_id,
                                             dry_run, runner, phase == 'repair' or design.get('status') == 'pending_repair',
                                             original_attempts=wave_control.attempts('image', did))
                        active[future] = did
                        remaining.remove(did)
                except Exception as exc:
                    # Preserve the first failure, but collect already admitted peers before returning.
                    scheduling_error = exc
            if not active:
                if scheduling_error is not None:
                    raise scheduling_error
                blocked = bool(remaining)
                break
            finished, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in finished:
                did = active.pop(future)
                result = _design_receipt(future, did)
                results.append(result)
                if not dry_run:
                    try:
                        _merge_design_result(run_id, result, costs[did])
                    except Exception as exc:
                        if scheduling_error is None:
                            scheduling_error = exc
                        continue
                if result['status'] == 'completed':
                    completed_this_round.add(did)
                elif not _durable_pending_task(result.get('error')):
                    fatal = True
                waiting = sum(bool(_durable_pending_task(r.get('error'))) for r in results)
                done = len(completed_this_round)
                failed = len(results) - done - waiting
                _emit_progress('design_progress', f'参考图：完成 {done}，等待 {waiting}，异常 {failed}',
                               execution_mode=execution_mode, done=done, waiting=waiting,
                               failed=failed, total=len(selected))
            if scheduling_error is not None and not active:
                raise scheduling_error

    unfinished = [r for r in results if r.get('status') != 'completed']
    summary = {'ok': False, 'stage': 'design', 'execution_mode': execution_mode,
               'design_results': results, 'video_results': [], 'results': results}
    if unfinished:
        result = next((r for r in unfinished if not _durable_pending_task(r.get('error'))), unfinished[0])
        return results, {**summary, 'halted': result.get('status') == 'halted',
                         'error': result.get('error') or {'code': 'DESIGN_FAILED', 'message': '参考图尚未完成，请查看具体错误。'}}
    if blocked:
        return results, {**summary, 'blocked': True, 'error': {'code': 'DESIGN_DEPENDENCY_NOT_READY',
                        'message': '参考图依赖尚未完成或存在循环，请检查依赖关系。'}}
    return results, None


def _resolve_generation_targets(
    state: dict[str, Any],
    phase: str,
    shot_ids: list[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve (target_designs, target_shots, pending_dep_designs) strictly separating image vs video phases."""
    if phase not in ("design", "smoke", "batch", "repair"):
        raise ValueError(f"Unsupported generation phase: {phase!r} (expected one of design/smoke/batch/repair)")
    all_gen_shots = [s for s in state["video_shots"] if s["shot_state"] == "generate"]
    all_designs = list(state.get("design_image_stage", []))
    designs_map = {d["design_id"]: d for d in all_designs if d.get("design_id")}

    def _pending_deps_for(shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        dep_order: list[str] = []
        for s in shots:
            for did in _collect_shot_design_deps(s, state):
                if did not in dep_order:
                    dep_order.append(did)
        return [
            designs_map[did]
            for did in dep_order
            if did in designs_map and designs_map[did].get("status") != "completed"
        ]

    if phase == "design":
        target_shots: list[dict[str, Any]] = []
        if shot_ids:
            req_dids = set(shot_ids)
            target_designs = [d for d in all_designs if d["design_id"] in req_dids and d.get("status") != "completed"]
        else:
            target_designs = [
                d
                for d in all_designs
                if d.get("status") != "completed" and (not d.get("optional") or d.get("enabled", True))
            ]
        return target_designs, target_shots, []

    if phase == "smoke":
        hero_id = state["summary"].get("hero_smoke_shot_id")
        if shot_ids:
            target_shots = [s for s in all_gen_shots if s["shot_id"] in set(shot_ids)]
        else:
            hero = next((s for s in all_gen_shots if s["shot_id"] == hero_id), all_gen_shots[0] if all_gen_shots else None)
            target_shots = [hero] if hero else []
        return [], target_shots, _pending_deps_for(target_shots)

    if phase == "repair":
        if shot_ids:
            req_set = set(shot_ids)
            target_designs = [d for d in all_designs if d["design_id"] in req_set]
            target_shots = [s for s in state["video_shots"] if s["shot_id"] in req_set and s.get("shot_state") == "generate"]
        else:
            target_designs = [d for d in all_designs if d.get("status") == "pending_repair"]
            target_shots = [s for s in state["video_shots"] if s.get("status") == "pending_repair" and s.get("shot_state") == "generate"]
        return target_designs, target_shots, _pending_deps_for(target_shots)

    # batch
    if shot_ids:
        target_shots = [s for s in all_gen_shots if s["shot_id"] in set(shot_ids)]
    else:
        target_shots = [s for s in all_gen_shots if s.get("status") != "completed"]
    return [], target_shots, _pending_deps_for(target_shots)


def _require_adapted_characters(state, shots):
    # Recompute from active bindings. A saved summary or a design bound on
    # another shot cannot authorize direct use of a network image.
    selected = {shot["shot_id"] for shot in shots}
    if not selected:
        return
    requirements = character_requirements(state)
    for field, code, remedy in (
        ("cross_style_unadapted_characters", "CROSS_STYLE_UNADAPTED",
         "先通过 world_adapt(stylize_characters=true) 或 add_ref_image 绑定并验收目标画风定妆图。"
         "用户明确要求保留原画风时可设置 keep_original_character_style=true。"),
        ("research_character_redraw_targets", "RESEARCH_CHARACTER_REDRAW_REQUIRED",
         "先用 add_ref_image 将网络角色原图重绘为定妆图并验收。"
         "用户明确要求直用原图时可设置 world_adapt(allow_raw_research_characters=true)。"),
    ):
        hits = [entry for entry in requirements[field] if selected.intersection(entry["shot_ids"])]
        if hits:
            names = "、".join(str(entry["canonical_name"])[:48] for entry in hits[:8])
            raise PermissionError(f"{code}: 目标镜头的角色（{names}）尚未完成定妆。{remedy}")


def _validate_generation_auth_and_isolation(
    run_id: str,
    state: dict[str, Any],
    phase: str,
    target_designs: list[dict[str, Any]],
    target_shots: list[dict[str, Any]],
    pending_dep_designs: list[dict[str, Any]],
    dry_run: bool,
    *,
    control: WaveControl | None = None,
) -> None:
    if dry_run:
        _require_adapted_characters(state, target_shots)
        return
    if os.getenv('XIAOBAI_MEDIA_RECOVERY_ONLY'):
        if not os.getenv('XIAOBAI_MEDIA_JOB_ID') or not os.getenv('XIAOBAI_MEDIA_JOB_LEASE'):
            raise PermissionError('RECOVERY_IDENTITY_REQUIRED: 恢复查询必须携带原媒体任务和租约身份')
        # Worker-only query mode: the SQL provider hook rejects every request
        # without an original receipt, regardless of JSON authorization flags.
        return
    if target_designs and target_shots:
        raise PermissionError(
            "MIXED_MEDIA_GENERATION_FORBIDDEN: 图片生成与视频生成已解耦，禁止在同一次调用中混跑参考图与视频镜头；请先单独完成参考图生成/返修并验收，再执行视频镜头。"
        )
    if target_shots and pending_dep_designs:
        dep_labels = "、".join(f"{d.get('design_id')}({d.get('title') or '参考图'})" for d in pending_dep_designs)
        raise PermissionError(
            f"PENDING_DESIGN_IMAGES: 目标视频镜头依赖的前置参考图尚未生成完成（{dep_labels}）。"
            "图片生成与视频生成确认门已解耦，严禁在视频任务中夹带生图；请先通过图片生成确认门单独执行 phase='design' 并验收后，再启动视频生成。"
        )
    if control is None or control.original is None:
        try:
            _require_adapted_characters(state, target_shots)
        except PermissionError:
            # A pre-upgrade job may already have receipts. Fence the entire
            # batch against new work before collecting any of those originals.
            if control is None or not control.job:
                raise
            control.stop_new()
            if not control.original:
                raise
    auth = state.get("generation_auth")
    if not isinstance(auth, dict):
        auth = {}
    cur_ver = int(state.get("plan_version") or 1)
    if auth.get("approved_run_id") and auth["approved_run_id"] != run_id:
        raise PermissionError(f"AUTHORIZATION_RUN_MISMATCH: 授权记录属于 {auth['approved_run_id']}，禁止对 {run_id} 扣费")

    if target_designs:
        img_auth = get_domain_generation_auth(state, "image")
        if not img_auth:
            raise PermissionError(
                "IMAGE_AUTH_REQUIRED: 生成参考图需先通过 request_approval 为准确图片编号请求确认，视频授权不可替代生图授权。"
            )
        if not is_generation_auth_valid(state, "image"):
            reason = f"（变更项：{img_auth.get('stale_reason')}）" if img_auth.get("stale_reason") else ""
            raise PermissionError(
                f"PLAN_VERSION_STALE: 图片生成范围已更新至 v{cur_ver}{reason}（上次生图授权为 v{img_auth.get('approved_plan_version')}），请重新通过图片生成确认门后再生成。"
            )
        approved_dids = {str(x) for x in (img_auth.get("approved_design_ids") or []) if str(x)}
        unapproved = [d["design_id"] for d in target_designs if d["design_id"] not in approved_dids]
        if unapproved:
            raise PermissionError(
                f"IMAGE_SCOPE_EXCEEDED: 参考图 {', '.join(unapproved)} 不在已确认的图片生成范围内，请先通过图片生成确认门授权。"
            )
        return

    if target_shots:
        vid_auth = get_domain_generation_auth(state, "video")
        if not vid_auth:
            raise PermissionError(
                "VIDEO_AUTH_REQUIRED: 生成视频需先通过 request_approval 为准确镜头编号请求确认，图片授权不可替代视频授权。"
            )
        if not is_generation_auth_valid(state, "video"):
            reason = f"（变更项：{vid_auth.get('stale_reason')}）" if vid_auth.get("stale_reason") else ""
            raise PermissionError(
                f"PLAN_VERSION_STALE: 视频生成范围/成本已更新至 v{cur_ver}{reason}（上次授权为 v{vid_auth.get('approved_plan_version')}），请重新通过视频确认门后再开拍。"
            )
        if phase == "batch" and not is_generation_auth_valid(state, "batch"):
            raise PermissionError(
                "VIDEO_BATCH_AUTH_REQUIRED: 当前仅授权首镜试拍（smoke），批量续拍需先经视频批量确认门授权。"
            )
        if phase == "smoke" and (len(target_shots) != 1 or not is_generation_auth_valid(state, "smoke")):
            raise PermissionError("VIDEO_SCOPE_EXCEEDED: 试拍只允许一个已确认的镜头。")
        approved = set(vid_auth.get("approved_shot_ids") or [])
        unapproved = [sh["shot_id"] for sh in target_shots if sh["shot_id"] not in approved]
        if unapproved:
            raise PermissionError(
                f"VIDEO_SCOPE_EXCEEDED: 镜头 {', '.join(unapproved)} 不在已确认的视频生成范围内，请先通过视频生成确认门授权。"
            )
        return

    # 0-item no-op: still reject stale active authorization
    if not is_generation_auth_valid(state):
        reason = f"（变更项：{auth.get('stale_reason')}）" if auth.get("stale_reason") else ""
        raise PermissionError(
            f"PLAN_VERSION_STALE: 方案的付费范围/成本已更新至 v{cur_ver}{reason}（上次授权为 v{auth.get('approved_plan_version')}），请重新确认后再开拍。"
        )


def run_generation(
    run_id: str,
    phase: str = "smoke",
    shot_ids: list[str] | None = None,
    confirmed: bool = True,
    dry_run: bool = False,
    project_id: str | None = None,
    max_concurrency: int = 3,
    runner: CommandRunner = default_updream_runner,
    auto_create_project: bool | None = None,
) -> dict[str, Any]:
    """Execute design images OR video shots with strict media decoupling, fallback, takes & locked merges.

    phase:
      - ``design``: run pending non-optional design_image_stage tasks (requires image auth)
      - ``smoke``: run hero smoke video shot only (requires video auth + completed design deps)
      - ``batch``: run remaining pending video shots concurrently (requires batch video auth + completed design deps)
      - ``repair``: re-run specified design_ids OR shot_ids separately (never mixed in one call)
    """
    if not dry_run and not confirmed:
        raise PermissionError(
            "CONFIRMATION_REQUIRED: 未经用户确认门放行，底层拒绝执行付费云端生成。"
        )
    with _acquire_generation_lock(run_id):
        return _run_generation_locked(
            run_id=run_id,
            phase=phase,
            shot_ids=shot_ids,
            dry_run=dry_run,
            project_id=project_id,
            max_concurrency=max_concurrency,
            runner=runner,
            auto_create_project=auto_create_project,
        )


def _run_generation_locked(
    run_id: str,
    phase: str,
    shot_ids: list[str] | None,
    dry_run: bool,
    project_id: str | None,
    max_concurrency: int,
    runner: CommandRunner,
    auto_create_project: bool | None,
) -> dict[str, Any]:
    wave_control = WaveControl(dry_run=dry_run)
    wave_control.observe()

    def checked_targets(snapshot: dict[str, Any]):
        designs, shots, deps = _resolve_generation_targets(snapshot, phase, shot_ids)
        _validate_generation_auth_and_isolation(run_id, snapshot, phase, designs, shots, deps, dry_run,
                                                control=wave_control if runner is default_updream_runner else None)
        if shots and wave_control.original is None:
            from shared.video_continuation import graph, selected_take
            indexed, parents = graph(snapshot['video_shots'])
            selected = {shot['shot_id'] for shot in shots}
            original = {row['item_id'] for row in snapshot.get('generation_execution', {}).get('original_attempts', [])}
            for shot in shots:
                parent = parents.get(shot['shot_id'])
                if parent and parent not in selected and shot['shot_id'] not in original:
                    selected_take(indexed[parent])
        return designs, shots

    # Read after acquiring the generation lock and reject unauthorized work before any cloud calls.
    state = load_run_state(run_id)
    target_designs, target_shots = checked_targets(state)
    if not target_designs and not target_shots:
        return {
            "ok": True, "halted": False, "dry_run": dry_run, "phase": phase, "run_phase_now": state["phase"],
            "updream_project_id": state.get("updream_project_id"), "updream_project_url": state.get("updream_project_url"),
            "preprocess": {}, "design_results": [], "video_results": [], "budget": state["budget"],
            "execution_mode": "single",
        }
    reserve_generation(state, target_designs, target_shots, wave_control)
    policy = load_adapter_policy(state.get('generation_settings'))
    if not dry_run:
        with _run_state_lock(run_id):
            state=load_run_state(run_id)
            old_basis=state.get('credits_spent_basis')
            reconciliation=reconcile_receipts(state,policy)
            if reconciliation['duplicate_receipts'] or old_basis!='local_estimate':
                save_run_state(state)
        target_designs, target_shots = checked_targets(state)
    rdir = run_dir_of(run_id)

    # Resolve isolated UpDream project for this conversation/run (never silently pile onto global default project!)
    effective_project_id: str | None = (
        str(project_id or "").strip()
        or str(state.get("updream_project_id") or "").strip()
        or os.environ.get("VIDEO_AGENT_UPDREAM_PROJECT_ID", "").strip()
        or None
    )
    should_auto_create = (
        auto_create_project is True
        or (auto_create_project is None and runner is default_updream_runner)
    )
    if not dry_run and not effective_project_id and should_auto_create and wave_control.original is None:
        base_title=state.get("blueprint_title") or state.get("topic") or 'VideoAgent'
        proj_title=f'{base_title}-{run_id[-8:]}'
        _emit_progress("project_init", f"正在为本次对话初始化独立 UpDream 项目（{proj_title}）…", phase=phase)
        created = create_updream_project(proj_title, runner=runner)
        if created.get("ok") and created.get("project_id"):
            effective_project_id = str(created["project_id"])
            with _run_state_lock(run_id):
                live = load_run_state(run_id)
                live["updream_project_id"] = effective_project_id
                if created.get("url"):
                    live["updream_project_url"] = created["url"]
                if created.get("name"):
                    live["updream_project_name"] = created["name"]
                save_run_state(live)
                state = live
        elif os.getenv('XIAOBAI_MEDIA_JOB_ID'):
            raise OperationError(Failure('provider_project_unconfirmed','未能确认本次创作的独立项目',
                                         'provider_project','使用排查编号核对原项目，确认前不会提交生成',False,'unknown'))
    elif effective_project_id and not state.get("updream_project_id"):
        with _run_state_lock(run_id):
            live = load_run_state(run_id)
            live["updream_project_id"] = effective_project_id
            save_run_state(live)
            state = live

    # Informational cost rates only (never blocks execution)
    ce = policy.get("credit_estimates", {})
    rate = int(ce.get("video_per_sec_by_resolution", {}).get(state["resolution"], 75))
    img_cost = int(ce.get("image_per_task", 25))

    # Auto preprocess (+ upload when not dry-run)
    _emit_progress(
        "preprocess_start",
        f"正在预处理并上传参考素材（{len(target_shots)} 个目标镜头 / {len(target_designs)} 张参考图）…",
        phase=phase,
        shots=[s["shot_id"] for s in target_shots],
    )
    prep_report = {} if wave_control.original is not None else preprocess_run_media(
        run_id,
        shot_ids=[s["shot_id"] for s in target_shots] if target_shots else None,
        upload=not dry_run,
        project_id=effective_project_id,
        dry_run=dry_run,
    )
    _emit_progress(
        "preprocess_done",
        f"参考素材预处理完成（已就绪 {len(prep_report.get('images', []))} 图 / {len(prep_report.get('videos', []))} 视频）",
        phase=phase,
    )
    # Preprocessing may overlap plan edits. Execute only the validated snapshot, never
    # substitute live shot parameters after checking its authorization.
    state = load_run_state(run_id)
    target_designs, target_shots = checked_targets(state)

    reserve_generation(state, target_designs, target_shots, wave_control)

    # Guard against placeholder-only原片视觉换角 runs missing required source video before hitting paid API.
    target_shot_set = {s['shot_id'] for s in target_shots}
    if any(s.get('continue_from_shot') in target_shot_set for s in target_shots):
        execution_mode = 'serial_chained'
    elif len(target_shots or target_designs) > 1 and min(max_concurrency, configured('GENERATION_CONCURRENCY')) > 1:
        execution_mode = 'parallel'
    else:
        execution_mode = 'single'
    if not dry_run and prep_report.get("missing_local_assets"):
        blocking_missing = [
            m for m in prep_report["missing_local_assets"]
            if m.get("shot_id") in target_shot_set
        ]
        s_check = {s["shot_id"]: s for s in state["video_shots"]}
        unready_shots = []
        for sid in target_shot_set:
            sh = s_check[sid]
            has_vid = bool(sh.get("uploaded_clip_url"))
            if sh.get("generation_mode") == "原片视觉换角" and not has_vid:
                if not any(r.get("stage_ref") for r in sh.get("ref_images", [])):
                    unready_shots.append(sid)
        if unready_shots and blocking_missing:
            return {
                "ok": False,
                "blocked": True,
                "reason": "MISSING_LOCAL_ASSETS",
                "execution_mode": execution_mode,
                "message": f"镜头 {unready_shots} 需要原片参考视频，但当前缺少本地源视频。请上传参考视频，或用 shot_refs 切换为 ref2v 生成。",
                "unready_shots": unready_shots,
                "missing_local_assets": blocking_missing,
            }

    design_results: list[dict[str, Any]] = []
    if target_designs:
        design_results, failure = _run_design_stage(
            run_id, rdir, target_designs, phase, policy, effective_project_id, dry_run,
            max_concurrency, runner, img_cost, execution_mode, wave_control)
        if failure:
            return failure

    video_results: list[dict[str, Any]] = []
    if target_shots:
        total_targets = len(target_shots)
        workers = max(1, min(max_concurrency, configured("GENERATION_CONCURRENCY"), total_targets))
        done_so_far = 0
        failed_so_far = 0
        waiting_so_far = 0

        cancel_event = threading.Event()
        remaining = {shot['shot_id'] for shot in target_shots}
        completed_this_round = set()
        while remaining:
            state = load_run_state(run_id)
            indexed = {shot['shot_id']: shot for shot in state['video_shots']}
            if not remaining <= indexed.keys():
                raise PermissionError('PLAN_VERSION_STALE: 接续目标镜头已移除')
            completed = {key for key, shot in indexed.items() if shot.get('status') == 'completed'} | completed_this_round
            original = {row['item_id'] for row in state.get('generation_execution', {}).get('original_attempts', [])}
            ready, stopped = wave_control.ready(indexed, remaining, completed,
                lambda shot: [shot['continue_from_shot']] if shot.get('continue_from_shot') and shot['shot_id'] not in original else [],
                workers, 'shot_id', 'video')
            if stopped:
                video_results.extend(stopped)
                remaining.difference_update(row['shot_id'] for row in stopped)
                if not ready:
                    continue
            if not ready:
                break  # Original pending/failed predecessor receipts remain authoritative.
            _validate_generation_auth_and_isolation(run_id, state, phase, [], ready, [], dry_run,
                                                    control=wave_control if runner is default_updream_runner else None)
            fatal = False
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {
                    pool.submit(copy_context().run, _execute_checked_video_shot, run_id, rdir, sh, policy, effective_project_id, dry_run, runner, phase == "repair", state, cancel_event,
                                original_attempts=wave_control.attempts('video', sh['shot_id']),
                                quote_predecessors=frozenset(completed_this_round) if dry_run else frozenset()): sh["shot_id"]
                    for sh in ready
                }
                for fut in as_completed(futs):
                    if fut.cancelled():
                        continue
                    sid_f = futs[fut]
                    try:
                        vres = fut.result()
                    except Exception as exc:
                        from shared import telemetry
                        from shared.failure_diagnostics import exception_chain
                        failure = (exc.failure if isinstance(exc, OperationError) else
                                   Failure('generation_quote_invalid', '接续来源或生成参数不完整', 'generation_quote',
                                           '核对原依赖与当前方案后重新报价；尚未提交生成', False, 'none') if dry_run else
                                   Failure('WORKER_EXCEPTION', '视频执行中断，需要核对原请求', 'video_execution',
                                           '保留排查编号，查询原任务后再决定下一步', False, 'unknown'))
                        error = failure.public(reference=uuid.uuid4().hex)
                        telemetry.event('generation.video_worker_failed', level=40, shot_id=sid_f,
                                        error=error, exceptions=exception_chain(exc))
                        vres = {'shot_id': sid_f, 'status': 'failed', 'error': error, 'attempts': []}
                    video_results.append(vres)
                    remaining.remove(sid_f)
                    if vres.get('status') == 'completed':
                        completed_this_round.add(sid_f)
                    # Durable pending/collection receipts yield this worker round;
                    # they must not cancel siblings that still need reconciliation.
                    pending_receipt = bool(_durable_pending_task(vres.get("error")))
                    fatal |= vres.get('status') != 'completed' and not pending_receipt
                    if not dry_run:
                        with _run_state_lock(run_id):
                            live = load_run_state(run_id)
                            sh = next((x for x in live.get("video_shots", []) if x["shot_id"] == vres["shot_id"]), None)
                            if sh is not None:
                                if vres['status']=='completed':reuse_completion(sh,vres)
                                sh.setdefault("attempts", []).extend(vres.get("attempts", []))
                                _merge_active_receipt(sh, vres)
                                sh["status"] = vres["status"]
                                if vres.get("node_id"):
                                    sh["node_id"] = vres["node_id"]
                                if vres["status"] == "completed":
                                    done_so_far += 1
                                    for field in ('l0_tech_audit', 'tech_ok', 'tech_blockers', 'tech_warnings'):
                                        if field in vres:
                                            sh[field] = vres[field]
                                    if vres.get('reused'):
                                        for take in sh.get('takes', []):
                                            if take.get('task_id') == vres.get('task_id'):
                                                take.update({k: vres[k] for k in ('l0_tech_audit', 'tech_ok', 'tech_blockers', 'tech_warnings') if k in vres})
                                    sh["model_used"] = vres.get("model")
                                    sh["route_used"] = vres.get("route_used")
                                    sh["task_id"] = vres.get("task_id")
                                    sh["result_url"] = vres.get("result_url")
                                    sh.pop("repair_note", None)
                                    sh.pop("needs_regen", None)
                                    sh.pop("stale_reason", None)
                                    if vres.get("duration_actual_sec") is not None:
                                        sh["duration_actual_sec"] = vres["duration_actual_sec"]
                                    if vres.get("local_path"):
                                        sh["generated_local_path"] = vres["local_path"]
                                    if not vres.get('reused'):
                                        takes = list(sh.get("takes") or [])
                                        ver_num = int(vres.get("version") or (len(takes) + 1))
                                        estimated=int(round(float(sh["duration_sec"]) * rate))
                                        takes.append(
                                            {
                                                **{k: vres[k] for k in ("prompt", "submitted_prompt", "ref_images", "continuation_binding",
                                                                      "generation_input_ref", "input_history_status") if k in vres},
                                                **{k: vres[k] for k in ('l0_tech_audit', 'tech_ok', 'tech_blockers', 'tech_warnings') if k in vres},
                                                "take_id": f"{vres['shot_id']}_v{ver_num}",
                                                "version": ver_num,
                                                "local_path": vres.get("local_path"),
                                                "result_url": vres.get("result_url"),
                                                "model": vres.get("model"),
                                                "route_used": vres.get("route_used"),
                                                "task_id": vres.get("task_id"),
                                                "media_job_id": os.getenv('XIAOBAI_MEDIA_JOB_ID'),
                                                "estimated_credits": estimated,
                                                "duration_actual_sec": vres.get("duration_actual_sec"),
                                                "created_at": _now_iso(),
                                            }
                                        )
                                        sh.pop("latest_qc_report", None)
                                        sh["takes"] = takes
                                        sh["active_take_index"] = len(takes) - 1
                                        live["credits_spent"] = int(live.get("credits_spent", 0)) + estimated
                                elif pending_receipt:
                                    waiting_so_far += 1
                                else:
                                    failed_so_far += 1
                            _recompute_summary(live)
                            save_run_state(live)
                            state = live
                    else:
                        if vres["status"] == "completed":
                            done_so_far += 1
                        elif pending_receipt:
                            waiting_so_far += 1
                        else:
                            failed_so_far += 1

                    _emit_progress(
                        "batch_progress",
                        f"已完成 {done_so_far}/{total_targets} 镜"
                        + (f"（等待生成或回收 {waiting_so_far}）" if waiting_so_far else "")
                        + (f"（失败/中止 {failed_so_far}）" if failed_so_far else "")
                        + f" · 最新：{vres['shot_id']} ({'等待生成或回收' if pending_receipt else vres['status']})",
                        shot_id=vres["shot_id"],
                        shot_status=vres["status"],
                        completed=done_so_far,
                        failed=failed_so_far,
                        waiting=waiting_so_far,
                        total=total_targets,
                        execution_mode=execution_mode,
                        model=vres.get("model"),
                        route=vres.get("route_used"),
                        task_id=vres.get("task_id"),
                    )

            if fatal:
                wave_control.stop_new()

    halted = (bool(remaining) if target_shots else False) or any(r.get("status") == "halted" for r in video_results) or any(r.get("status") == "halted" for r in design_results)
    failed = any(r.get("status") in ("failed", "download_failed") for r in video_results) or any(r.get("status") in ("failed", "download_failed") for r in design_results)
    if not dry_run:
        with _run_state_lock(run_id):
            live = load_run_state(run_id)
            if phase == "smoke" and not halted and not failed:
                live["phase"] = "SMOKE"
            elif phase == "batch" and not halted and not failed:
                live["phase"] = "BATCH"
            # CRITICAL: phase == "repair" MUST preserve current phase (NEVER promote SMOKE -> BATCH silently!)
            _recompute_summary(live)
            save_run_state(live)
            state = live

    return {
        "ok": not halted and not failed,
        "halted": halted,
        "dry_run": dry_run,
        "phase": phase,
        "run_phase_now": state["phase"],
        "updream_project_id": effective_project_id,
        "updream_project_url": state.get("updream_project_url"),
        "preprocess": prep_report,
        "design_results": design_results,
        "video_results": video_results,
        "blocked_shot_ids": sorted(remaining) if target_shots else [],
        "budget": state["budget"],
        "execution_mode": execution_mode,
        "summary": {**state["summary"], "execution_mode": execution_mode},
    }
