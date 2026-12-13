from concurrent.futures import ThreadPoolExecutor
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
from shared.business import checked_id, options, run_cli
from shared.lease import heartbeat
from shared.runtime_config import validate, value as configured
from shared.errors import Cancelled, Failure, OperationError, PROVIDER, from_exception, media_failure
from shared.objects import ObjectStore, public
from shared.settings import BUSINESS, DATA
from shared.workspace import asset_filename, hydrate_named, metadata, read_state, references, require_file, video_names

import sys
sys.path.append(str(BUSINESS))
from aliyun import cleanup, recover_expired_preparation, recover_failed_preparation, retire
import agent_job

log = logging.getLogger("xiaobai.edit")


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


def stage_workspace(job, args, workspace, store, manifest):
    progress=file_progress(job,'workspace_preparing','正在准备本次需要的素材') if job.get('phase')=='queued' else None
    if job["kind"] == "edit_script":
        names = list(args.get("workspace_paths", []))
        if job["run_id"]:
            state_file = f"runs/{checked_id(job['run_id'])}/run_state.json"
            if state_file in manifest:
                names.append(state_file)
        hydrate_named(store, manifest, workspace, names,progress=progress)
        return
    store.hydrate(metadata(manifest), workspace, portable=True)
    if job['kind'] in {'reference_discover','reference_analyze'}:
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
        names = set(references(generation_inputs(state) if job['kind']=='run_generation' else state, workspace, manifest))
    hydrate_named(store, manifest, workspace, names,progress=progress)


def process(job, workspace, store, prior, check=None):
    args = db.decode(job["payload"])
    cid = job["conversation_id"]
    kind = job["kind"]
    if kind == "agent_edit":
        return agent_job.run(job, workspace, store, prior)
    media.progress(job, "workspace_preparing")
    obs.event("workspace.stage.start", file_count=len(prior))
    stage_workspace(job, args, workspace, store, prior)
    obs.event("workspace.stage.end")
    inputs = {}
    attachments = []
    wanted = []
    if kind == "edit_script":
        wanted = list(dict.fromkeys(args.get("upload_ids", [])))
    elif kind in {"video_read","reference_analyze"} and args.get("asset_id"):
        wanted = [args["asset_id"]]
    input_rows=media.inputs(cid,wanted)
    for index,row in enumerate(input_rows,1):
        media.progress(job,'processing_inputs',message=f'正在打开你选择的素材（{index}/{len(input_rows)}）')
        dest,name=staged_asset_path(workspace,kind,row)
        ref = db.decode(row["object_ref"])
        store.get(ref, dest)
        inputs[row["id"]] = dest
        if kind == "edit_script":
            attachments.append({"asset_id": row["id"], "upload_id": row["id"], "filename": name,
                                "media_type": row["media_type"], "size_bytes": ref["size"],
                                "local_path": str(dest)})
    command = [kind.replace("_", "-")]
    if job["run_id"]:
        command += ["--run-id", job["run_id"]]
    if kind in {"run_generation", "extract_qc", "media_preprocess"}:
        command += ["--shots", ",".join(args.get("shot_ids", []))]
    if kind == "run_generation":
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
        command += options(args,{key:'--'+key.replace('_','-') for key in ('query','url','scope','context_hint','max_candidates')})
    elif kind=='reference_analyze':
        command += options(args,{key:'--'+key.replace('_','-') for key in ('ref_id','creative_goal','max_shots','start_sec','end_sec')})
        if args.get('asset_id'):
            source=inputs.get(args['asset_id'])
            if not source:raise ValueError('当前对话不存在该视频附件')
            command += ['--asset-path',str(source),'--conversation-id',job['conversation_id']]
        if args.get('user_confirmed'):command.append('--user-confirmed')
    elif kind=='extract_style_frame':
        command += options(args,{key:'--'+key.replace('_','-') for key in ('source','timestamp_sec','ratio','frame_id','label')})
    elif kind == "post_assemble":
        command += options(args, {"editing_preset": "--editing-preset", "resolution": "--resolution",
                                  "hook_title": "--hook-title"})
        if args.get("fallback_source"):
            command.append("--fallback-source")
    elif kind == "edit_script":
        selection = workspace / ".workspace-inputs.json"
        selection.write_text(db.encode(list(dict.fromkeys(args.get("workspace_paths", [])))))
        attachment_index = workspace / ".attachments.json"
        attachment_index.write_text(db.encode(attachments))
        command += ["--workspace-inputs-file", str(selection), "--attachments-file", str(attachment_index)]
        script = workspace / ".editor-script"
        script.write_text(args["code"])
        command += ["--code-file", str(script)]
        command += options(args, {key: "--" + key.replace("_", "-") for key in (
            "language", "title", "output_target", "target_shot_id", "output_ext", "timeout_sec")})
    if kind != "edit_script":
        media.phase(job, "recover_provider" if job.get("recovery_only") else "executing")
    if kind != "edit_script":
        media.progress(job, "processing_inputs")
    return run_cli(command, workspace, editing=True, job=job, timeout=3600, check=check)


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


def execute_pinned_job(job):
    from shared.library_paths import pinned_task
    with heartbeat("media_jobs", job["id"], job["lease"]) as heartbeat_check, pinned_task('media',job['id'],job['conversation_id']), tempfile.TemporaryDirectory(dir=DATA / "tmp") as d:
        def check():
            heartbeat_check()
            if job["kind"] in {"edit_script", "run_generation"}:
                return
            with db.tx() as cur:
                row = media.owned(cur, job)
            if row["cancel_requested"]:
                raise Cancelled()

        workspace = Path(d) / job["conversation_id"]
        workspace.mkdir()
        store = ObjectStore()
        prior = db.decode(job["draft_workspace"]) or {}
        try:
            with db.tx() as cur:
                cur.execute("SELECT workspace FROM conversations WHERE id=%s AND is_deleted=0", (job["conversation_id"],))
                visible = db.decode(cur.fetchone()["workspace"]) or {}
            if job["phase"] == "cancel_cleanup":
                try:
                    done = retire(job)
                except Exception as error:
                    obs.event("sandbox.cancel_retry", level=logging.WARNING, error_type=type(error).__name__)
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
                                                                        "error": failure.public()}, failed=True))
                    return
            check()
            obs.capture("job", "input", db.decode(job["payload"]))
            value = process(job, workspace, store, prior, check)
            check()
            failure = media_failure(value, job["kind"])
            if job["kind"] == "agent_edit" and value.get("failure_reason"):
                reason = value["failure_reason"]
                failure = Failure(reason["code"], reason["message"], reason["phase"],
                                  "使用排查编号查看任务阶段和失败信息")
            if job["kind"] in {"agent_edit", "edit_script"} and not failure:
                expected = set(value.get("expected_artifacts", db.decode(job["payload"]).get("expected_artifacts", [])))
                actual = {item["name"] for item in value.get("artifacts", [])}
                missing = expected - actual
                if missing:
                    failure = Failure("edit_artifacts_incomplete", "脚本未产出全部约定文件",
                                      "sandbox_collection", "缺少：" + "、".join(sorted(missing))[:320])
                    if job["kind"] == "edit_script":
                        raise OperationError(failure)
                    for item in value.get("artifacts", []):
                        Path(item["path"]).unlink(missing_ok=True)
            generation_pending = provider.pending_attempts(job) if job["kind"] == "run_generation" else {}
            if job["kind"] != "run_generation" or workflow.generation_publish_ready(
                    generation_pending, failure.code if failure else None):
                media.progress(job, "publishing")
                progress = file_progress(job, "publishing", "正在整理保存结果文件")
            else:
                progress = None
            manifest = prior | store.snapshot(workspace, portable=True, previous=prior,progress=progress)
            if job["kind"] == "run_generation":
                pending = generation_pending
                if failure and failure.code == "provider_capacity" and not job.get("cancel_requested"):
                    raise media.AwaitRemote("await_provider", configured("QUEUE_RETRY_SECONDS"), workspace=manifest)
                collect_retry = bool(failure and failure.code == "artifact_collection_failed")
                if pending.get("accepted") or (collect_retry and job["collection_retries"] < configured("MEDIA_COLLECTION_RETRIES")):
                    raise media.AwaitRemote("recover_provider" if job.get("recovery_only") else "await_provider",
                                            configured("MEDIA_COLLECTION_RETRY_SECONDS" if collect_retry else "GENERATION_POLL_SECONDS"),
                                            workspace=manifest, collection_retry=collect_retry)
                if pending.get("unknown") or pending.get("submitting"):
                    failure = PROVIDER["SUBMISSION_UNKNOWN"]
            outputs = []
            deliveries = ObjectStore.attachments()
            files = {}
            if job["kind"] in {"agent_edit", "edit_script"} and not failure:
                files = {str(Path(item["path"]).relative_to(workspace)): item["name"]
                         for item in value.get("artifacts", [])}
                for field in ("output_path", "contact_sheet"):
                    if value.get(field):
                        path = Path(value[field]).relative_to(workspace)
                        files[path.as_posix()] = path.name
            for name, ref in manifest.items():
                path = Path(name)
                media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                if job["kind"] in {"agent_edit", "edit_script"}:
                    if name in files:
                        if deliveries.profile and ref.get("storage") != deliveries.profile:
                            ref = manifest[name] = deliveries.put(workspace / name)
                        outputs.append((f"{job['id'][:8]}-{len(outputs)}-{files[name]}", media_type, ref))
                elif not name.startswith(("incoming/", "uploads/")) and ref != visible.get(name):
                    if media_type.startswith(("video/", "audio/", "image/")):
                        if deliveries.profile and (workspace / name).is_file() and ref.get("storage") != deliveries.profile:
                            ref = manifest[name] = deliveries.put(workspace / name)
                        outputs.append((f"{job['id'][:8]}-{len(outputs)}-{path.name[:120]}", media_type, ref))
            result = public(value, workspace) if not failure else {
                "code": failure.code, "message": failure.message, "error": failure.public(),
            }
            if job['kind'] == 'agent_edit' and failure and value.get('task_status'):
                result.update(task_status=value['task_status'], missing_inputs=value.get('missing_inputs', []))
            if job["kind"] == "run_generation":
                result["provider_attempts"] = provider.attempts(job)
            obs.capture("job", "output", result)
            script_diagnostic = value if job['kind'] == 'edit_script' and failure else None
            status = media.finish(job, result=result, manifest=manifest, outputs=outputs, failed=bool(failure),
                                  revision=value.get("revision"), script_diagnostic=script_diagnostic)
            if status == "revision_pending":
                media.pause(job, 0)
                return
            obs.event("job.end", status=status, asset_count=len(outputs),
                      error_code=failure.code if failure else None, error_phase=failure.phase if failure else None)
        except media.AwaitRemote as pending:
            media.pause(job, pending.delay, pending.phase, pending.workspace,
                        collection_retry=pending.collection_retry, event_stage=pending.event_stage)
            obs.event("job.deferred", phase=pending.phase, poll_after_s=pending.delay)
        except Cancelled:
            obs.event("job.end", status=media.finish(job, result={}))
        except db.LeaseLost:
            return
        except Exception as error:
            failure = from_exception(error)
            if job["kind"] == "run_generation" and failure.code == "provider_capacity" and not job.get("cancel_requested"):
                media.pause(job, configured("QUEUE_RETRY_SECONDS"), "await_provider")
                return
            obs.capture("job.failure", "output", {"detail": str(error), "error": failure.public()})
            if job["kind"] == "agent_edit" and failure.phase in {"sandbox_collection", "storage_write"} and failure.retryable:
                with db.tx() as cur:
                    current = media.owned(cur, job, lock=True)
                if current["collection_retries"] < configured("MEDIA_COLLECTION_RETRIES") and not current["cancel_requested"]:
                    media.pause(job, configured("MEDIA_COLLECTION_RETRY_SECONDS"), "await_sandbox", collection_retry=True, event_stage="sandbox_collecting")
                    obs.event("job.deferred", phase="sandbox_collection", error_code=failure.code)
                    return
            cause = error.__cause__ if isinstance(error, OperationError) else error
            if job["kind"] == "agent_edit" and agent_job.retryable_observation(cause):
                if media.retry_remote(job, "sandbox_observation_retry"):
                    obs.event("job.deferred", phase="sandbox_observation", error_type=type(cause).__name__)
                    return
            if job["kind"] == "agent_edit" and failure.code == "sandbox_allocation_pending":
                if media.retry_remote(job, "sandbox_allocation_checking"):
                    obs.event("job.deferred", error_code=failure.code, error_phase=failure.phase)
                    return
                failure = Failure("sandbox_allocation_unconfirmed", "阿里云沙箱创建状态未能确认",
                                  "sandbox_allocation", "使用排查编号核对沙箱状态", False, "unknown")
            if recover_failed_preparation(job, failure):
                obs.event("job.deferred", phase="sandbox_preparation_retry", error_code=failure.code,
                          error_phase=failure.phase)
                return
            if job["kind"] == "edit_script" and failure.retryable:
                if media.retry_remote(job, "archive_retry" if failure.phase == "storage_write" else None):
                    obs.event("job.deferred", error_code=failure.code, error_phase=failure.phase)
                    return
            if job["kind"] == "run_generation":
                pending = provider.pending_attempts(job)
                if pending.get("accepted"):
                    media.pause(job, configured("GENERATION_POLL_SECONDS"), "recover_provider" if job.get("recovery_only") else "await_provider")
                    return
                if pending.get("unknown") or pending.get("submitting"):
                    failure = PROVIDER["SUBMISSION_UNKNOWN"]
            terminal = {"code": failure.code, "message": failure.message, "error": failure.public()}
            if failure.code == 'sandbox_input_missing':
                terminal.update(task_status='blocked', missing_inputs=getattr(error, 'missing_inputs', []))
            status = media.finish(job, result=terminal, failed=True)
            obs.event("job.end", level=logging.WARNING, status=status, error_code=failure.code,
                      error_phase=failure.phase, error_type=type(error).__name__)


def reap(active):
    for task in tuple(active):
        if not task.done():
            continue
        active.remove(task)
        try:
            task.result()
        except Exception:
            log.exception("Background worker attempt failed")


def main():
    from shared.priority_schema import require_ready
    from shared.storage_budget import require_shared_object_store
    require_shared_object_store()
    require_ready()
    from shared.material_sync import Synchronizer
    from shared.media_ready import Waiter
    library_sync=Synchronizer().start()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    validate()
    role = os.getenv("XIAOBAI_MEDIA_WORKER_ROLE", "editing")
    if role not in {"generation", "editing"}:
        raise ValueError("Invalid media worker role")
    from shared.runtime_config import media_slots
    admission_slots, poll_slots = media_slots(role)
    stopping = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    obs.event("media.worker.ready", role=role, admission_slots=admission_slots, poll_slots=poll_slots)
    with (ThreadPoolExecutor(max_workers=max(1, admission_slots)) as admission,
          ThreadPoolExecutor(max_workers=max(1, poll_slots)) as poll,
          ThreadPoolExecutor(max_workers=1) as cleaner):
        starting, observing, cleaning = set(), set(), set()
        wakeups = Waiter()
        next_cleanup = 0.0
        try:
            while not stopping.is_set():
                reap(starting)
                reap(observing)
                reap(cleaning)
                if role == "editing" and not cleaning and time.monotonic() >= next_cleanup:
                    cleaning.add(cleaner.submit(cleanup))
                    next_cleanup = time.monotonic() + configured("SANDBOX_CLEANUP_POLL_SECONDS")
                claimed = False
                try:
                    for pool, active, limit, is_admission in (
                        (poll, observing, poll_slots, False), (admission, starting, admission_slots, True)
                    ):
                        while len(active) < limit and not stopping.is_set():
                            job = media.claim(role, admission=is_admission)
                            if not job:
                                break
                            claimed = True
                            active.add(pool.submit(execute, job))
                except Exception as error:
                    log.warning("Media queue unavailable: %s", type(error).__name__)
                if not claimed:
                    notified=wakeups.wait()
                    if notified and role == 'editing':next_cleanup=0.0
        finally:
            wakeups.close()

if __name__ == "__main__":
    main()
