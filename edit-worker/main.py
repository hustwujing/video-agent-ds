from shared.error_diagnostics import exception_details
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import logging
import signal
from threading import Event
import mimetypes
import os
import re
import tempfile
import time
from pathlib import Path

from shared import db, media, provider, workflow, telemetry as obs
from shared.business import MEDIA, checked_id, options, run_cli
from shared.lease import heartbeat
from shared.runtime_config import validate, value as configured, allocation
from shared.errors import Cancelled, Failure, OperationError, PROVIDER, from_exception, media_failure
from shared.objects import ObjectStore
from result_payload import completion_result, publication_failure
from shared.settings import BUSINESS, DATA
from shared.workspace import asset_filename, hydrate_named, metadata, read_state, references, require_file, video_names

import sys
sys.path.append(str(BUSINESS))
from aliyun import cleanup, recover_expired_preparation, recover_failed_preparation, retire
import agent_job

def file_progress(job,stage,label):
    def report(current,total):
        if current in (1,total) or current%max(1,(total+9)//10)==0:
            media.progress(job,stage,message=f'{label}（{current}/{total}）')
    return report


def staged_asset_path(workspace,kind,row):
    """Place media inputs under the CLI's owner-scoped media root.

    The child process applies its own path validation in addition to Landlock.
    Video inspection inputs therefore belong below ``runs``; staging them at
    the workspace root makes a valid BOSS attachment look like an arbitrary
    host path to that second boundary.
    """
    root=workspace/'runs'/'_inputs' if kind in {'video_read','reference_analyze'} else workspace
    root.mkdir(parents=True,exist_ok=True)
    name=asset_filename(row['name'])
    suffix=Path(name).suffix.lower()
    extension=suffix if re.fullmatch(r'\.[a-z0-9]{1,12}',suffix) else ''
    return root/('.asset-'+row['id']+extension),name


def stage_workspace(job, args, workspace, store, manifest, check=None):
    if job['kind'] in {'image_search', 'reference_discover'}:
        from shared.discovery_staging import stage
        return stage(job, args, workspace, store, manifest, check=check)
    progress=file_progress(job,'workspace_preparing','正在准备本次需要的素材') if job.get('phase')=='queued' else None
    store.hydrate(metadata(manifest), workspace, portable=True)
    if job['kind'] == 'reference_analyze':
        return
    state = read_state(workspace, job["run_id"])
    if job["kind"] == "video_read":
        if args.get("path"):
            names = {require_file(manifest, args["path"])}
        elif args.get("source"):
            names = video_names(workspace, manifest, state, args["source"])
        else:
            names = set()
    elif job['kind']=='extract_style_frame':
        names=video_names(workspace,manifest,state,args['source'])
    elif job["kind"] == "extract_qc":
        selected_ids = set(args.get("shot_ids", []))
        clips = [
            shot.get(field) for shot in state.get("video_shots", [])
            if not selected_ids or shot["shot_id"] in selected_ids
            for field in ("source_clip_local", "generated_local_path")
        ]
        designs = [item for item in state.get("design_image_stage", [])
                   if not selected_ids or selected_ids.intersection((item.get("shot_id"), item.get("design_id")))]
        design_inputs = [{"local_path": item.get("local_path"), "ref_images": item.get("ref_images", [])}
                         for item in designs]
        names = set(references([clips, design_inputs, state.get("bound_characters", [])], workspace, manifest))
    elif job["kind"] == "post_assemble":
        clips = [
            shot.get("source_clip_local" if shot["shot_state"] == "reuse_clean" else "generated_local_path")
            for shot in state.get("video_shots", []) if shot["shot_state"] != "skip"
        ]
        if args.get("fallback_source"):
            clips.extend(shot.get("source_clip_local") for shot in state.get("video_shots", [])
                         if shot["shot_state"] != "skip")
        names = set(references([clips, state.get("post_assembly")], workspace, manifest))
    else:
        from shared.workspace import generation_inputs
        names = set(references(generation_inputs(state, job_id=job['id']) if job['kind']=='run_generation' else state, workspace, manifest))
    hydrate_named(store, manifest, workspace, names,progress=progress)


def reference_analysis_remaining(job):
    started = job.get('processing_started_at')
    budget = configured('REFERENCE_ANALYSIS_TIMEOUT_SECONDS')
    if started is None:
        raise OperationError(Failure('reference_analysis_start_missing',
            '参考分析缺少原执行起点（processing_started_at 为空），已停止本次处理',
            'reference_analysis', '保留原任务，使用排查编号核对执行记录', False, 'unknown'))
    elapsed = max(0, time.time() - started / 1000)
    if elapsed >= budget:
        raise OperationError(Failure('reference_analysis_timeout',
            f'参考分析达到原任务执行期限：已用 {elapsed:.1f} 秒，上限 {budget} 秒',
            'reference_analysis', '请查看原任务及已返回结果；不会重新请求模型', False, 'unknown'))
    return budget - elapsed


def process(job, workspace, store, prior, check=None):
    args = db.decode(job["payload"])
    cid = job["conversation_id"]
    kind = job["kind"]
    if kind not in MEDIA | {"agent_edit"}:
        raise ValueError("该任务执行入口已移除；请交给沙箱 Agent 处理")
    if kind == "agent_edit":
        return agent_job.run(job, workspace, store, prior)
    if kind == 'reference_analyze':
        reference_analysis_remaining(job)
        import video_analysis_job
        media.progress(job,'workspace_preparing')
        return video_analysis_job.run(job,workspace,store,check)
    media.progress(job, "workspace_preparing")
    obs.event("workspace.stage.start", file_count=len(prior))
    stage_workspace(job, args, workspace, store, prior, check=check)
    obs.event("workspace.stage.end")
    inputs = {}
    wanted = []
    if kind == "video_read" and args.get("asset_id"):
        wanted = [args["asset_id"]]
    input_rows=media.inputs(cid,wanted)
    for index,row in enumerate(input_rows,1):
        media.progress(job,'processing_inputs',message=f'正在打开你选择的素材（{index}/{len(input_rows)}）')
        dest,name=staged_asset_path(workspace,kind,row)
        ref = db.decode(row["object_ref"])
        store.get(ref, dest)
        inputs[row["id"]] = dest
    command = [kind.replace("_", "-")]
    if job["run_id"] and kind in {"run_generation", "media_preprocess", "extract_qc",
                                  "video_read", "extract_style_frame", "post_assemble"}:
        command += ["--run-id", job["run_id"]]
    if kind in {"run_generation", "extract_qc", "media_preprocess"}:
        command += ["--shots", ",".join(args.get("shot_ids", []))]
    if kind == "run_generation":
        from shared.generation_scope import stage_execution
        stage_execution(job,workspace,prior)
        command += ["--phase", args["phase"], "--confirmed", "--max-concurrency",
                    str(configured("GENERATION_CONCURRENCY"))]
        project = provider.recorded_project(job)
        if project:
            command += ["--project", project]
    elif kind == "video_read":
        source = inputs.get(args.get("asset_id"))
        if args.get("path"):
            source = workspace / require_file(prior, args["path"])
        if not source and args.get("source") and job["run_id"]:
            source = checked_id(args["source"])
        if not source:
            raise ValueError("当前对话不存在该素材")
        command += ["--source", str(source)] + options(args, {"mode": "--mode","expected_character_count":"--expected-character-count"})
    elif kind=='reference_discover':
        command += options(args,{key:'--'+key.replace('_','-') for key in ('query','url','scope','context_hint','max_candidates','task_type','preferred_sites','page')})
    elif kind == 'image_search':
        command += options(args, {key: '--' + key.replace('_', '-') for key in (
            'query', 'task_type', 'aspect_hint', 'style_hint', 'preferred_sites', 'page', 'exclude_tokens', 'exclude_keywords',
            'limit', 'enable_site_guided', 'enable_vlm_filter')})
    elif kind=='extract_style_frame':
        command += options(args,{key:'--'+key.replace('_','-') for key in ('source','timestamp_sec','ratio','frame_id','label')})
    elif kind == "post_assemble":
        command += options(args, {"editing_preset": "--editing-preset", "resolution": "--resolution",
                                  "hook_title": "--hook-title"})
        if args.get("fallback_source"):
            command.append("--fallback-source")
    media.phase(job, "recover_provider" if job.get("recovery_only") else "executing")
    media.progress(job, "processing_inputs")
    timeout = 3600
    if kind in {'image_search', 'reference_discover'}:
        from shared.discovery_staging import remaining
        timeout = remaining(job)
    return run_cli(command, workspace, editing=True, job=job, timeout=timeout, check=check)


def execute(job):
    with obs.bind(trace_id=job.get("trace_id") or job["id"], conversation_id=job["conversation_id"],
                  job_id=job["id"],turn_id=job["turn_id"],root_turn_id=job.get("root_turn_id"),root_queued_at=job.get("root_queued_at")):
        obs.event("job.start",kind=job["kind"],phase=job["phase"],queue_wait_ms=job.get("queue_wait_ms"),processing_started_at=job.get("processing_started_at"),queued_at=job.get("queued_at"))
        media.started(job)
        if job.get("recovering"):
            media.progress(job, "recovering")
        started = time.monotonic()
        if job.get('queue_wait_ms') is not None:obs.event('job.queue_wait',queue_wait_ms=job['queue_wait_ms'])
        try:
            return execute_job(job)
        finally:
            obs.event("job.execution_elapsed",phase=job["phase"],timing_scope="worker_attempt",
                      duration_ms=round((time.monotonic()-started)*1000),queue_wait_ms=job.get("queue_wait_ms"),processing_elapsed_ms=job.get("processing_elapsed_ms"),workflow_elapsed_ms=job.get("workflow_elapsed_ms"))


def execute_job(job):
    if recover_expired_preparation(job):
        return
    return execute_pinned_job(job)


def generation_recovery_only(job, value, pending):
    """Persist the stop decision across Worker leases, even if a pending item finished first."""
    if (job.get('recovery_only') or job.get('cancel_requested') or pending.get('unknown')
            or pending.get('submitting') or not isinstance(value, dict)):
        return True
    error = value.get('error')
    if error and (not isinstance(error, dict) or error.get('code') not in
                  ('PROVIDER_PENDING','COLLECTION_FAILED','PROVIDER_CAPACITY','GENERATION_NOT_SUBMITTED')):
        return True
    capacity = stopped = waiting = False
    for key in ('design_results', 'video_results'):
        rows = value.get(key, [])
        if not isinstance(rows, list):
            return True
        for row in rows:
            if not isinstance(row, dict):
                return True
            if row.get('status') == 'completed':
                continue
            if row.get('status') == 'download_failed':
                # Recollect existing receipts only. A transfer failure cannot authorize a new route.
                return True
            error = row.get('error')
            if not isinstance(error, dict):
                return True
            code = error.get('code')
            if code == 'PROVIDER_CAPACITY':
                capacity = True
            elif code == 'GENERATION_NOT_SUBMITTED':
                # Local capacity can also close this wave before an intent exists.
                stopped = True
            elif code in ('PROVIDER_PENDING', 'COLLECTION_FAILED') and (
                    row.get('task_id') or isinstance(error.get('data'), dict) and error['data'].get('task_id')):
                waiting = True
            else:
                return True
    if capacity:
        return False
    return stopped or (not waiting and value.get('ok') is not True)


def legacy_download_is_untracked(job, value):
    """A workspace ID alone cannot be recovered by the SQL-only drain."""
    for group, kind, key in (('design_results', 'image', 'design_id'), ('video_results', 'video', 'shot_id')):
        items = value.get(group)
        legacy = [(row.get(key), row.get('task_id')) for row in items
                  if isinstance(row, dict) and row.get('legacy_task_download')] if isinstance(items, list) else []
        if legacy:
            known = {(row['item_id'], row['task_id']) for row in provider.attempts(job)
                     if row['media_kind'] == kind and row['state'] == 'completed'}
            return any(pair not in known for pair in legacy)
    return False


def legacy_generation_wait(job, value, round_started):
    """Only a matching, still running pre-ledger task can request another lease."""
    started = job.get('processing_started_at')
    observed = job.get('observed_at')
    if type(started) is not int or type(observed) is not int or not 0 < started <= observed:
        return False
    elapsed = (observed - started) / 1000 + time.monotonic() - round_started
    if elapsed + configured('GENERATION_POLL_SECONDS') >= configured('GENERATION_LEGACY_POLL_TIMEOUT_SECONDS'):
        return False
    for key in ('design_results', 'video_results'):
        for row in value.get(key, []):
            if row.get('legacy_task_wait') is not True or row.get('status') != 'halted':
                continue
            error = row['error']
            data = error.get('data')
            task_id = row.get('task_id')
            if (error.get('code') == 'PROVIDER_PENDING' and isinstance(data, dict)
                    and task_id and task_id == data.get('task_id')):
                return True
    return False


def execute_pinned_job(job):
    round_started = time.monotonic()
    from shared.library_paths import pinned_task
    with heartbeat("media_jobs", job["id"], job["lease"]) as heartbeat_check, pinned_task('media',job['id'],job['conversation_id']), tempfile.TemporaryDirectory(dir=DATA / "tmp") as d:
        def check():
            heartbeat_check()
            if job["kind"] == "run_generation":
                return
            with db.tx() as cur:
                row = media.owned(cur, job)
            if row["cancel_requested"]:
                raise Cancelled()

        workspace = Path(d) / job["conversation_id"]
        workspace.mkdir()
        store = ObjectStore()
        prior = db.decode(job["draft_workspace"]) or {}
        publication_step = None
        failure = None
        value = {}
        try:
            with db.tx() as cur:
                cur.execute("SELECT workspace FROM conversations WHERE id=%s AND is_deleted=0", (job["conversation_id"],))
                visible = db.decode(cur.fetchone()["workspace"]) or {}
            if job["phase"] == "cancel_cleanup":
                try:
                    done = retire(job)
                except Exception as error:
                    obs.event("sandbox.cancel_retry", level=logging.WARNING, error_type=type(error).__name__, **exception_details(error))
                    done = False
                if not done:
                    media.pause(job, configured("MEDIA_RETRY_SECONDS"))
                else:
                    obs.event("job.end", status=media.finish(job, result={}, clean=True))
                return
            if job["cancel_requested"] and job["phase"] == "queued":
                raise Cancelled()
            if job["kind"] == "run_generation" and job["phase"] in {"executing", "await_provider", "recover_provider"}:
                job["recovery_only"] = job["phase"] in {"executing", "recover_provider"} or bool(job["cancel_requested"])
                if job["phase"] == "executing" and not provider.recorded_project(job):
                    failure = PROVIDER["SUBMISSION_UNKNOWN"]
                    obs.event("job.end", status=media.finish(job, result={"message": failure.message,
                                                                        "error": failure.public()}, failed=True),
                              error_code=failure.code,error_phase=failure.phase,retryable=failure.retryable,
                              side_effect_state=failure.side_effect_state)
                    return
            check()
            obs.capture("job", "input", db.decode(job["payload"]))
            value = process(job, workspace, store, prior, check)
            check()
            failure = media_failure(value or None, job["kind"])
            if not isinstance(value, dict):
                value = {}
            publication_step = '整理执行结果'
            if job["kind"] == "agent_edit" and not failure:
                expected = set(value.get("expected_artifacts", db.decode(job["payload"]).get("expected_artifacts", [])))
                actual = {item["name"] for item in value.get("artifacts", [])}
                missing = expected - actual
                if missing:
                    failure = Failure("edit_artifacts_incomplete", "脚本未产出全部约定文件",
                                      "sandbox_collection", "缺少：" + "、".join(sorted(missing))[:320])
                    for item in value.get("artifacts", []):
                        Path(item["path"]).unlink(missing_ok=True)
            generation_pending = provider.pending_attempts(job) if job["kind"] == "run_generation" else {}
            if job["kind"] != "run_generation" or workflow.generation_publish_ready(
                    generation_pending, failure.code if failure else None):
                media.progress(job, "publishing")
                progress = file_progress(job, "publishing", "正在整理保存结果文件")
            else:
                progress = None
            if job['kind']=='run_generation':
                from shared.generation_scope import clear_execution
                clear_execution(workspace,job['run_id'])
            snapshot_options = {}
            if job['kind'] in media.media_workspace.KINDS:
                snapshot_options = {'max_changes':configured('MEDIA_WORKSPACE_WRITE_LIMIT'), 'check':check,
                    'change_base':media.media_workspace.original(
                        (db.decode(job['payload']) or {}).get('_workspace'),job['id'],job['conversation_id'])}
            publication_step = '保存工作区'
            manifest = prior | store.snapshot(workspace, portable=True, previous=prior,progress=progress,**snapshot_options)
            if job["kind"] == "run_generation":
                pending = generation_pending
                drain_only = generation_recovery_only(job, value, pending)
                if failure and failure.code == "provider_capacity" and not drain_only:
                    raise media.AwaitRemote("await_provider", configured("QUEUE_RETRY_SECONDS"), workspace=manifest)
                collect_retry = bool(failure and failure.code == "artifact_collection_failed")
                if collect_retry and legacy_download_is_untracked(job, value):
                    failure = replace(failure, retryable=False,
                        guidance="原任务没有匹配的生成记录，请保留排查编号核对产物，避免重复生成")
                    collect_retry = False
                retry_allowed = collect_retry and job["collection_retries"] < configured("MEDIA_COLLECTION_RETRIES")
                legacy_wait = not drain_only and legacy_generation_wait(job, value, round_started)
                if legacy_wait or pending.get("accepted") or retry_allowed:
                    raise media.AwaitRemote("recover_provider" if drain_only else "await_provider",
                                            configured("MEDIA_COLLECTION_RETRY_SECONDS" if retry_allowed else "GENERATION_POLL_SECONDS"),
                                            workspace=manifest, collection_retry=retry_allowed)
                if pending.get("unknown") or pending.get("submitting"):
                    failure = PROVIDER["SUBMISSION_UNKNOWN"]
                elif collect_retry:
                    failure = replace(failure, retryable=False,
                        guidance="自动回收次数已用完。请保留排查编号核对原任务，避免重复生成")
            publication_step = '归档交付文件'
            outputs = []
            deliveries = ObjectStore.attachments()
            publication_base = visible
            if job['kind'] in media.media_workspace.KINDS:
                publication_base = media.media_workspace.original(
                    (db.decode(job['payload']) or {}).get('_workspace'), job['id'], job['conversation_id'])
            files = {}
            if job["kind"] == "agent_edit" and not failure:
                files = {str(Path(item["path"]).relative_to(workspace)): item["name"]
                         for item in value.get("artifacts", [])}
                for field in ("output_path", "contact_sheet"):
                    if value.get(field):
                        path = Path(value[field]).relative_to(workspace)
                        files[path.as_posix()] = path.name
            for name, ref in manifest.items():
                path = Path(name)
                media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                if job["kind"] == "agent_edit":
                    if name in files:
                        if deliveries.profile and ref.get("storage") != deliveries.profile:
                            ref = manifest[name] = deliveries.put(workspace / name)
                        outputs.append((f"{job['id'][:8]}-{len(outputs)}-{files[name]}", media_type, ref))
                elif not name.startswith(("incoming/", "uploads/")) and ref != publication_base.get(name):
                    if job['kind']=='reference_analyze' and not name.startswith('runs/_scratch/style_frames/'):
                        continue
                    if media_type.startswith(("video/", "audio/", "image/")):
                        if deliveries.profile and (workspace / name).is_file() and ref.get("storage") != deliveries.profile:
                            ref = manifest[name] = deliveries.put(workspace / name)
                        outputs.append((f"{job['id'][:8]}-{len(outputs)}-{path.name[:120]}", media_type, ref))
            publication_step = '整理交付回执'
            result = completion_result(value, job['kind'], workspace, failure)
            if job['kind'] == 'agent_edit' and failure and value.get('task_status'):
                result.update(task_status=value['task_status'], missing_inputs=value.get('missing_inputs', []))
            if job["kind"] == "run_generation":
                result["provider_attempts"] = provider.attempts(job)
            obs.capture("job", "output", result)
            plan_metadata=None
            if job['kind'] not in media.media_workspace.KINDS and job['run_id'] and (workspace/'runs'/job['run_id']/'run_state.json').is_file():
                from shared import script_confirmation, generation_scope
                from shared.workspace import read_state
                final_state=read_state(workspace,job['run_id'])
                plan_metadata=(script_confirmation.prepare(final_state) if final_state.get('script_doc') else None,
                               generation_scope.prepare(final_state,manifest,workspace,retained=bool(job.get('recovery_only'))))
            publication_step = '提交任务结果'
            status = media.finish(job, result=result, manifest=manifest, outputs=outputs, failed=bool(failure),
                                  revision=value.get("revision"),plan_metadata=plan_metadata,
                                  analysis_result=job.get('_analysis_result'))
            if status == "revision_pending":
                media.pause(job, 0)
                return
            obs.event("job.end", status=status, asset_count=len(outputs),
                      error_code=failure.code if failure else None, error_phase=failure.phase if failure else None,
                      **(dict(retryable=failure.retryable,side_effect_state=failure.side_effect_state) if failure else {}))
        except media.AwaitRemote as pending:
            media.pause(job, pending.delay, pending.phase, pending.workspace,
                        collection_retry=pending.collection_retry, event_stage=pending.event_stage)
            obs.event("job.deferred", phase=pending.phase, poll_after_s=pending.delay)
        except Cancelled:
            obs.event("job.end", status=media.finish(job, result={},analysis_result=job.get('_analysis_result')))
        except db.LeaseLost:
            return
        except Exception as error:
            original = failure if publication_step else None
            failure = from_exception(error)
            if publication_step:
                failure = publication_failure(error, failure, publication_step,
                    completed=original is None and value.get('ok') is True)
                obs.event('job.publication_failed', error_code=failure.code, error_phase=failure.phase,
                          original_error_code=original.code if original else None, step=publication_step,
                          error_type=type(error).__name__, **exception_details(error))
            if (job.get('_analysis_result') or {}).get('artifact_ref') is not None and failure.side_effect_state=='none':
                failure = replace(failure,side_effect_state='completed',retryable=False)
            if job['kind'] == 'reference_analyze':
                from shared import video_analysis
                try:
                    deferred = video_analysis.defer_collection(job, failure)
                except db.LeaseLost:
                    return
                if deferred:
                    obs.event('job.deferred', phase='recover_analysis', error_code=failure.code,
                              side_effect_state=failure.side_effect_state)
                    return
            if (job['kind'] in {'image_search', 'reference_discover'}
                    and failure.code in {'discovery_model_busy', 'discovery_model_rate_limit'}
                    and failure.side_effect_state == 'none' and not job.get('cancel_requested')):
                started = job.get('processing_started_at')
                elapsed = max(0, time.time() - started / 1000) if started is not None else 0
                delay = min(15, configured('QUEUE_RETRY_SECONDS'))
                if elapsed + delay < configured('DISCOVERY_TIMEOUT_SECONDS'):
                    media.pause(job, delay, 'discovery_wait_model', event_stage='reference_searching')
                    return
            obs.capture("job.failure", "output", {"detail": str(error), "error": failure.public()})
            if not original and job["kind"] == "agent_edit" and failure.phase in {"sandbox_collection", "storage_write"} and failure.retryable:
                with db.tx() as cur:
                    current = media.owned(cur, job, lock=True)
                if current["collection_retries"] < configured("MEDIA_COLLECTION_RETRIES") and not current["cancel_requested"]:
                    media.pause(job, configured("MEDIA_COLLECTION_RETRY_SECONDS"), "await_sandbox", collection_retry=True, event_stage="sandbox_collecting")
                    obs.event("job.deferred", phase="sandbox_collection", error_code=failure.code)
                    return
            cause = error.__cause__ if isinstance(error, OperationError) else error
            if not publication_step and job["kind"] == "agent_edit" and agent_job.retryable_observation(cause):
                if media.retry_remote(job, "sandbox_observation_retry"):
                    obs.event("job.deferred", phase="sandbox_observation", error_type=type(cause).__name__,
                              error_code=failure.code, error_phase=failure.phase, **exception_details(error))
                    return
            if job["kind"] == "agent_edit" and failure.code == "sandbox_allocation_pending":
                if media.retry_remote(job, "sandbox_allocation_checking"):
                    obs.event("job.deferred", error_code=failure.code, error_phase=failure.phase)
                    return
                failure = Failure("sandbox_allocation_unconfirmed", "阿里云沙箱创建状态未能确认",
                                  "sandbox_allocation", "使用排查编号核对沙箱状态", False, "unknown")
            if not publication_step and recover_failed_preparation(job, failure):
                obs.event("job.deferred", phase="sandbox_preparation_retry", error_code=failure.code,
                          error_phase=failure.phase)
                return
            primary = original
            if job["kind"] == "run_generation":
                pending = provider.pending_attempts(job)
                if pending.get("accepted"):
                    # A failed CLI or snapshot cannot prove which siblings were safe to start.
                    media.pause(job, configured("GENERATION_POLL_SECONDS"), "recover_provider")
                    obs.event("job.deferred", phase="recover_provider", error_code=failure.code,
                              error_phase=failure.phase, error_type=type(error).__name__, **exception_details(error))
                    return
                if pending.get("unknown") or pending.get("submitting"):
                    primary = PROVIDER["SUBMISSION_UNKNOWN"]
                elif (failure.code == "provider_capacity" and failure.side_effect_state == "none"
                      and not job.get("recovery_only") and not job.get("cancel_requested")):
                    # An exception carries no per-item results. Only a clean capacity wait may resume.
                    media.pause(job, configured("QUEUE_RETRY_SECONDS"), "await_provider")
                    return
            secondary = replace(failure, retryable=False) if publication_step and primary else None
            failure = primary or failure
            if publication_step:
                failure = replace(failure, retryable=False)
            terminal = {"code": failure.code, "message": failure.message, "error": failure.public()}
            if secondary:
                terminal['publication_error'] = secondary.public()
            if publication_step and job['kind'] == 'agent_edit' and value.get('task_status'):
                terminal.update(task_status=value['task_status'], missing_inputs=value.get('missing_inputs', []))
            if not publication_step and failure.code == 'sandbox_input_missing':
                terminal.update(task_status='blocked', missing_inputs=getattr(error, 'missing_inputs', []))
            status = media.finish(job, result=terminal, failed=True, analysis_result=job.get('_analysis_result'),
                                  revision=value.get('revision') if publication_step else None)
            if status == 'revision_pending':
                media.pause(job, 0)
                return
            obs.event("job.end", level=logging.WARNING, status=status, error_code=failure.code,
                      retryable=failure.retryable,side_effect_state=failure.side_effect_state,
                      error_phase=failure.phase, error_type=type(error).__name__, **exception_details(error))


class Reconciliation:
    """Each worker shares existing reconciliation capacity, never a second scheduler."""
    def __init__(self):
        from threading import Lock
        self.lock = Lock()
        self.after = None

    def __call__(self):
        from shared import credit_expiry, external_reconciliation
        if self.lock.acquire(blocking=False):
            try:
                page = credit_expiry.run_once(after=self.after)
                self.after = page['next_cursor']
                if page['failures'] or page['released']:
                    obs.event('credit.expiry',level=logging.ERROR if page['failures'] else logging.INFO,
                              released=page['released'],skipped=page['skipped'],failures=page['failures'])
            except Exception as error:
                obs.event('credit.expiry_failed',level=logging.ERROR,error_type=type(error).__name__,
                          **exception_details(error))
            finally:
                self.lock.release()
        external_reconciliation.run_once()


def main():
    from shared.bili_search import environment
    if environment():
        from discovery import client, config, log  # fail before claiming any work
    from shared.priority_schema import require_ready
    from shared.storage_budget import require_shared_object_store
    require_shared_object_store()
    require_ready()
    from shared.material_exports import require_ready as require_exports_ready
    require_exports_ready()
    from shared.material_sync import Synchronizer
    from shared.media_queue import CATEGORIES
    from scheduler import reap, run_category
    from direct_loop import DirectLoop
    from shared.direct_runtime import load_runtime
    from shared.runtime_config import direct_slots, validate_direct_slots
    runtime = load_runtime()
    slots = validate_direct_slots() if runtime is not None else direct_slots()
    from shared import direct_channel, direct_runtime
    offers = direct_channel.configure(runtime or direct_runtime.load_catalog())
    if runtime is None and direct_channel.current() is not None:
        raise ValueError('直连生成缺少执行配置')
    if runtime is not None:
        runtime = runtime.with_access(offers.access)
    library_sync=Synchronizer().start()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    validate()
    stopping = Event()
    from shared.material_export_worker import start as start_exports
    export_threads = start_exports(stopping)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    obs.event("media.worker.ready", categories=list(CATEGORIES))
    reconcile_external = Reconciliation()
    obs.event('media.direct.ready',routes=len(runtime.routes) if runtime else 0,
              active=len(runtime.active_refs) if runtime else 0, direct_slots=slots)
    reconcile_slots=allocation('CLUSTER_EXTERNAL_RECONCILE_SLOTS','MEDIA_WORKER_COUNT')
    with (DirectLoop(runtime) as direct_loop,
          ThreadPoolExecutor(max_workers=len(CATEGORIES), thread_name_prefix='media-scheduler') as schedulers,
          ThreadPoolExecutor(max_workers=1) as cleaner,
          ThreadPoolExecutor(max_workers=max(1,reconcile_slots),thread_name_prefix='external-reconcile') as reconciler):
        categories = {role: schedulers.submit(run_category, role, stopping, execute, direct_loop=direct_loop) for role in CATEGORIES}
        cleaning = set()
        next_cleanup = 0.0
        reconciling=set()
        next_reconcile=0.0
        try:
            while not stopping.is_set():
                reap(cleaning,'sandbox_cleanup')
                reap(reconciling,'external_reconcile')
                for role, future in categories.items():
                    if future.done():
                        future.result()
                        raise RuntimeError('Media category scheduler exited unexpectedly: ' + role)
                if not cleaning and time.monotonic() >= next_cleanup:
                    cleaning.add(cleaner.submit(cleanup))
                    next_cleanup = time.monotonic() + configured("SANDBOX_CLEANUP_POLL_SECONDS")
                if reconcile_slots and len(reconciling)<reconcile_slots and time.monotonic()>=next_reconcile:
                    reconciling.add(reconciler.submit(reconcile_external))
                    next_reconcile=time.monotonic()+configured('EXTERNAL_RECONCILE_POLL_SECONDS')
                stopping.wait(0.5)
        finally:
            stopping.set()
            for thread in export_threads:
                thread.join(timeout=15)

if __name__ == "__main__":
    main()
