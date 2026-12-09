"""Fault-tolerant updream CLI execution adapter with idempotency, fallback routing, takes & recovery.

Key invariants enforced in code:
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

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .loader import load_adapter_policy
from shared.generation_receipts import committed_result,reuse_completion,reconcile_receipts
from .media_ops import preprocess_run_media, probe_media
from .orchestrator import (
    _BINDING_HEADER,
    _IMAGE_TAG,
    _align_named_image_tags,
    _is_concrete_ref,
    _sync_shot_ref_index_block,
    _collect_shot_design_deps,
    _recompute_summary,
    _run_state_lock,
    estimate_plan_credits,
    load_run_state,
    patch_run_stage,
    run_dir_of,
    save_run_state,
)

CommandRunner = Callable[[list[str]], dict[str, Any]]


def _emit_progress(stage: str, message: str, **extra: Any) -> None:
    """Emit a structured single-line progress event to stderr for live UI/SSE streaming."""
    payload = {"stage": stage, "message": message, "ts": int(time.time()), **extra}
    try:
        sys.stderr.write("[PROGRESS] " + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def default_updream_runner(cmd: list[str]) -> dict[str, Any]:
    from shared import telemetry as obs
    observed = obs.debug_enabled()
    if observed:
        obs.capture("updream.cli", "input", cmd)
        if "--params-json" in cmd:
            try:
                parameters = json.loads(Path(cmd[cmd.index("--params-json") + 1]).read_text())
                obs.capture("updream.cli.params", "input", parameters)
            except (OSError, ValueError):
                pass
    proc = subprocess.run(cmd, capture_output=True, text=True)
    raw = proc.stdout.strip()
    if observed:
        try:
            detail = json.loads(raw)
        except ValueError:
            detail = {"stdout": raw[:16384]}
        obs.capture("updream.cli", "output", {"returncode": proc.returncode, "body": detail, "stderr": proc.stderr[-8192:]})
    if not raw:
        return {
            "ok": False,
            "error": {"code": "NETWORK_ERROR", "message": proc.stderr.strip() or f"exit={proc.returncode}"},
        }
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


def _submit_media(cmd, item_id, tier, runner):
    if os.environ.get("XIAOBAI_MEDIA_JOB_ID") and runner is default_updream_runner:
        from shared.provider import submit_and_wait
        return submit_and_wait(cmd, item_id, tier, runner)
    return runner(cmd)


_TASK_ID_PATTERNS = (
    re.compile(r"等待任务\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"),
    re.compile(r"task[_\s-]*id[=:\s]+([0-9a-fA-F-]{8,64})", re.IGNORECASE),
    re.compile(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b"),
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
        if wresp.get("ok"):
            return "completed", wresp.get("data", {})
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


def _download_url(url: str, dst: Path, timeout_sec: int = 60, max_retries: int = 2) -> Path:
    """Timeout-bounded streaming download with atomic replace so stalled downloads never hang workers."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.part")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "UpDream-VideoAgent/2.0"})
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                with tmp.open("wb") as fh:
                    while True:
                        chunk = resp.read(1 << 18)
                        if not chunk:
                            break
                        fh.write(chunk)
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise RuntimeError(f"Downloaded file is empty: {dst}")
            os.replace(tmp, dst)
            return dst
        except Exception as exc:
            last_err = exc
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to download {url} -> {dst}: {last_err}")


def _next_take_version(existing_takes: list[dict[str, Any]] | None, fallback_path: Path | None = None) -> int:
    mx = 0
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
    task_id: str | None,
    model: str | None = None,
    route: str | None = None,
) -> None:
    """Persist or clear in-flight cloud task_id under lock so restarts/timeouts can recover without double-billing."""
    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        items = live.get("design_image_stage", []) if media_kind == "design" else live.get("video_shots", [])
        key = "design_id" if media_kind == "design" else "shot_id"
        for it in items:
            if it.get(key) == item_id:
                if task_id:
                    it["active_task_id"] = str(task_id)
                    it["active_task_model"] = model
                    it["active_task_route"] = route
                    it["active_task_started_at"] = _now_iso()
                else:
                    it.pop("active_task_id", None)
                    it.pop("active_task_model", None)
                    it.pop("active_task_route", None)
                    it.pop("active_task_started_at", None)
                break
        save_run_state(live)


def _try_recover_inflight_task(
    run_id: str,
    run_dir: Path,
    media_kind: str,
    item: dict[str, Any],
    project_id: str | None,
    runner: CommandRunner,
) -> dict[str, Any] | None:
    """If a previous run left an in-flight cloud task_id, check/wait and reclaim it before submitting anew."""
    tid = str(item.get("active_task_id") or "").strip()
    if not tid:
        return None
    item_id = item["design_id"] if media_kind == "design" else item["shot_id"]
    model = str(item.get("active_task_model") or item.get("model_used") or "wan-3.0")
    tier = str(item.get("active_task_route") or item.get("route_used") or "primary")
    _emit_progress(
        f"{media_kind}_recover",
        f"{item_id} 检测到上次未回收的云端任务 {tid[:8]}…，优先尝试续查回收（不重复提交）…",
        shot_id=item_id if media_kind == "video" else None,
        design_id=item_id if media_kind == "design" else None,
        model=model,
        route=tier,
        task_id=tid,
    )
    tcmd = ["updream"]
    if project_id:
        tcmd += ["--project", project_id]
    tcmd += ["task", "get", tid]
    tresp = runner(tcmd)
    if not tresp.get("ok"):
        _persist_active_task_locked(run_id, media_kind, item_id, None)
        return None
    tdata = tresp.get("data") or {}
    task_obj = tdata.get("task") if isinstance(tdata.get("task"), dict) else tdata
    t_status = str(task_obj.get("status") or "").lower()
    if t_status in ("failed", "error", "cancelled", "canceled"):
        _persist_active_task_locked(run_id, media_kind, item_id, None)
        return None
    if t_status not in ("completed", "succeeded", "success", "done"):
        outcome, wpayload = _continue_waiting_task(
            task_id=tid,
            media_kind=media_kind,
            item_id=item_id,
            model=model,
            tier=tier,
            project_id=project_id,
            runner=runner,
            max_wait_rounds=2,
            wait_timeout="8m",
        )
        if outcome != "completed":
            if outcome == "failed":
                _persist_active_task_locked(run_id, media_kind, item_id, None)
            return None
        tdata = wpayload

    res_url, resolved_tid, node_id = _resolve_task_result_url(tdata, media_kind, project_id, runner)
    if not res_url:
        _persist_active_task_locked(run_id, media_kind, item_id, None)
        return None

    ver = _next_take_version(item.get("takes"), run_dir / "generated" / f"{item_id}.{'png' if media_kind == 'design' else 'mp4'}")
    ext = "png" if media_kind == "design" else "mp4"
    local_out = run_dir / "generated" / f"{item_id}_v{ver}.{ext}"
    downloaded_path: Path | None = None
    dur_actual = float(item.get("duration_sec") or 0) if media_kind == "video" else None
    try:
        downloaded_path = _download_url(res_url, local_out)
        if media_kind == "video":
            dur_actual = probe_media(downloaded_path)["duration_sec"]
    except Exception:
        downloaded_path = None
    _persist_active_task_locked(run_id, media_kind, item_id, None)
    if media_kind == "design":
        return {
            "design_id": item_id,
            "status": "completed",
            "model": model,
            "task_id": resolved_tid or tid,
            "node_id": node_id or item.get("node_id"),
            "result_url": res_url,
            "local_path": str(downloaded_path) if downloaded_path else None,
            "version": ver,
            "recovered": True,
            "attempts": [{"route": tier, "model": model, "task_id": resolved_tid or tid, "status": "recovered"}],
        }
    return {
        "shot_id": item_id,
        "status": "completed",
        "route_used": tier,
        "model": model,
        "task_id": resolved_tid or tid,
        "node_id": node_id or item.get("node_id"),
        "result_url": res_url,
        "local_path": str(downloaded_path) if downloaded_path else None,
        "duration_actual_sec": dur_actual,
        "version": ver,
        "recovered": True,
        "attempts": [{"route": tier, "model": model, "task_id": resolved_tid or tid, "status": "recovered"}],
    }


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
    task_id = data.get("task_id") or task_obj.get("task_id")
    node_id = data.get("node_id") or (data.get("node") or {}).get("id")
    res_url = _extract_result_url(data, media_kind=media_kind)
    if not res_url and task_id:
        tcmd = ["updream"]
        if project_id:
            tcmd += ["--project", project_id]
        tcmd += ["task", "get", str(task_id)]
        try:
            tresp = runner(tcmd)
            if tresp.get("ok") and isinstance(tresp.get("data"), dict):
                res_url = _extract_result_url(tresp["data"], media_kind=media_kind)
        except Exception:
            pass
    return res_url, str(task_id) if task_id else None, node_id


def _classify_error(err_obj: dict[str, Any], policy: dict[str, Any]) -> str:
    ep = policy.get("error_handling_policy", {})
    code = str(err_obj.get("code") or "")
    if code in {"SUBMISSION_UNKNOWN", "PROVIDER_PENDING", "GENERATION_NOT_SUBMITTED", "COLLECTION_FAILED"}:
        return "halt"
    backend_code = str((err_obj.get("details") or {}).get("backend_code") or "")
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
    if "CONTENT_POLICY" in msg or "敏感" in msg:
        return "switch_fallback"
    for cand in (backend_code, code):
        if cand and cand in replay_codes:
            return "replay_same_key"
        if cand and cand in switch_codes:
            return "switch_fallback"
    return "switch_fallback"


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
    live_ops = policy.get("live_operation_constraints", {}).get(model, {})
    op_cfg = dict(live_ops.get(gen_type) or {})
    if "aspect_ratios" in live_ops:
        op_cfg["aspect_ratios"] = live_ops["aspect_ratios"]
    if not op_cfg:
        base = policy.get("updream_field_map", {}).get("model_reference_limits", {}).get(model, {})
        op_cfg = dict(base)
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
) -> dict[str, Any]:
    did = design["design_id"]
    if not dry_run:
        committed=committed_result(design,'image')
        if committed:return committed
    img_aliases = policy.get("image_model_frontend_aliases", {})
    ver = _next_take_version(design.get("takes"), run_dir / "generated" / f"{did}.png")
    if dry_run:
        m_raw = design["adapter_routes"]["primary"]["model"]
        return {
            "design_id": did,
            "status": "completed",
            "dry_run": True,
            "model": img_aliases.get(m_raw, m_raw),
            "result_url": f"https://dry-run.local/design/{did}_v{ver}.png",
            "local_path": None,
            "version": ver,
            "attempts": [{"route": "primary", "status": "dry_run_ok"}],
        }

    if not is_repair and design.get("active_task_id"):
        recovered = _try_recover_inflight_task(run_id, run_dir, "design", design, project_id, runner)
        if recovered is not None:
            return recovered

    field_map = policy.get("updream_field_map", {}).get("image", {})
    ref_urls = [_resolve_ref_https_url(r) for r in _selected_image_refs(design.get("ref_images", []))]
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
    attempts: list[dict[str, Any]] = []
    max_attempts = _retry_limit(policy) + 1
    reuse_node_id = design.get("node_id")

    for tier in ("primary", "fallback_1", "fallback_2"):
        rc = design["adapter_routes"].get(tier)
        if not rc:
            continue
        raw_model = rc["model"]
        model = img_aliases.get(raw_model, raw_model)
        rc_fmap = rc.get("updream_field_map") or field_map
        params: dict[str, Any] = {
            **rc.get("params", {}),
            rc_fmap.get("aspect_ratio") or rc_fmap.get("aspect_ratio_field", "ratio"): aspect_ratio,
        }
        res_key = rc_fmap.get("resolution") or rc_fmap.get("resolution_field", "image_resolution")
        # A resumed run can still contain a saved 1K route. Apply the current generation size on submit.
        params[res_key] = "2K"
        if ref_urls:
            ref_key = rc_fmap.get("ref_images") or rc_fmap.get("ref_images_field", "reference_images")
            params[ref_key] = ref_urls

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
                design["prompt"],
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
                res_url, task_id, node_id = _resolve_task_result_url(data, "image", project_id, runner)
                _emit_progress("design_done", f"参考图 {did} 生成完成（{model} · v{ver}）", design_id=did, model=model, task_id=task_id)
                local_out = run_dir / "generated" / f"{did}_v{ver}.png"
                downloaded_path: Path | None = None
                if res_url:
                    try:
                        downloaded_path = _download_url(res_url, local_out)
                    except Exception:
                        downloaded_path = None
                if os.environ.get("XIAOBAI_MEDIA_JOB_ID") and downloaded_path is None:
                    return {"design_id": did, "status": "halted",
                            "error": {"code": "COLLECTION_FAILED", "data": {"task_id": task_id}}}
                _persist_active_task_locked(run_id, "design", did, None)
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
                }
            err = resp.get("error", {})
            err_data = err.get("data") or {}
            if err_data.get("node_id"):
                reuse_node_id = str(err_data["node_id"])
            action = _classify_error(err, policy)
            attempts.append({"route": tier, "model": model, "status": "failed", "error": err, "action": action, "idempotency_key": idem_key})
            if action == "halt":
                _persist_active_task_locked(run_id, "design", did, None)
                return {"design_id": did, "status": "halted", "error": err, "attempts": attempts}
            if action == "replay_same_key" and retry_idx + 1 < max_attempts:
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
                        final_tid = resolved_tid or timeout_tid
                        _emit_progress("design_done", f"参考图 {did} 生成完成（{model} · v{ver}）", design_id=did, model=model, task_id=final_tid)
                        local_out = run_dir / "generated" / f"{did}_v{ver}.png"
                        downloaded_path = None
                        if res_url:
                            try:
                                downloaded_path = _download_url(res_url, local_out)
                            except Exception:
                                downloaded_path = None
                        _persist_active_task_locked(run_id, "design", did, None)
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
                        }
                    if outcome == "halted":
                        attempts.append({"route": tier, "model": model, "task_id": timeout_tid, "status": "halted_verify_task", "error": wpayload})
                        return {"design_id": did, "status": "halted", "error": wpayload, "attempts": attempts}
                    _persist_active_task_locked(run_id, "design", did, None)
                    attempts.append({"route": tier, "model": model, "task_id": timeout_tid, "status": "failed_after_wait", "error": wpayload})
                    break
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

    return {"design_id": did, "status": "failed", "attempts": attempts}


_SEEDANCE_MODELS = {"sed2-5", "sed2-5-flash", "sed2", "sed2-fast", "sed2-mini", "seedance2.0", "seedance-2.0", "seedance2.5", "seedance-2.5"}
_SEEDANCE25_EDIT_PREFIX_MODELS = {"sed2-5", "sed2-5-flash"}
_WAN30_MODELS = {"wan-3.0", "wan-3.0-enhanced"}
_HAILUO_H3_MODELS = {"hailuo-h3", "minimax-h3"}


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
    return text


def _submission_prompt(shot: dict[str, Any], images: list[dict[str, Any]]) -> str:
    """Render image numbers from exactly the references submitted on this route."""
    original = [r for r in shot.get("ref_images", []) if _is_concrete_ref(r)]
    body = _align_named_image_tags(_BINDING_HEADER.sub("", shot.get("prompt", "")), original)
    by_url = {_resolve_ref_https_url(r): i for i, r in enumerate(images, 1)}
    by_pack = {r["pack_id"]: i for i, r in enumerate(images, 1) if r.get("pack_id")}

    def wire_index(match: re.Match[str]) -> str:
        number = int(match[1])
        ref = original[number - 1] if 1 <= number <= len(original) else {}
        index = by_url.get(_resolve_ref_https_url(ref)) or by_pack.get(ref.get("pack_id"))
        if index is None:
            raise ValueError(f"本路由未绑定正文引用的[参考图{number}]")
        return f"[参考图{index}]"

    wire = {**shot, "ref_images": images, "prompt": _IMAGE_TAG.sub(wire_index, body)}
    _sync_shot_ref_index_block(wire)
    return wire["prompt"]


def _execute_single_video_shot(
    run_id: str,
    run_dir: Path,
    shot: dict[str, Any],
    policy: dict[str, Any],
    project_id: str | None,
    dry_run: bool,
    runner: CommandRunner,
    is_repair: bool = False,
) -> dict[str, Any]:
    sid = shot["shot_id"]
    if not dry_run:
        committed=committed_result(shot,'video')
        if committed:return committed
    routes = shot.get("adapter_routes", {})
    tier_order = ["primary", "fallback_1", "fallback_2"]
    if shot.get("prefer_route") in routes:
        pref = shot["prefer_route"]
        tier_order = [pref] + [t for t in tier_order if t != pref]

    ver = _next_take_version(shot.get("takes"), run_dir / "generated" / f"{sid}.mp4")

    if dry_run:
        rc = routes[tier_order[0]]
        return {
            "shot_id": sid,
            "status": "completed",
            "dry_run": True,
            "route_used": tier_order[0],
            "model": rc["model"],
            "params": rc["params"],
            "local_path": shot.get("source_clip_local"),
            "version": ver,
            "attempts": [{"route": tier_order[0], "model": rc["model"], "status": "dry_run_ok"}],
        }

    if not is_repair and shot.get("active_task_id"):
        recovered = _try_recover_inflight_task(run_id, run_dir, "video", shot, project_id, runner)
        if recovered is not None:
            return recovered

    field_map = policy.get("updream_field_map", {}).get("video", {})
    selected_images = _selected_image_refs(shot.get("ref_images", []))
    ref_img_urls = [_resolve_ref_https_url(r) for r in selected_images]
    ref_aud_urls = [
        u
        for a in shot.get("ref_audios", [])
        if not a.get("inactive_for_shot") and (u := _resolve_ref_https_url(a))
    ]
    clip_url = shot.get("uploaded_clip_url")
    max_attempts = _retry_limit(policy) + 1
    # canvas_sync_policy: qc_repair_attempt reuses existing shot node_id
    reuse_node_id = str(shot["node_id"]) if (is_repair and shot.get("node_id")) else None

    attempts: list[dict[str, Any]] = []
    for tier in tier_order:
        rc = routes.get(tier)
        if not rc:
            continue
        model = rc["model"]
        params = dict(rc["params"])
        gen_type = str(params.get("generate_type") or "ref2v")
        eff_videos = [clip_url] if clip_url else []

        # Live Wan 3.0 modality guard:
        # - Never submit video_edit without a video, or ref2v with 0 references
        # - Never silently drop ref_images into t2v when reference images exist on a reference-driven mode!
        if model == "wan-3.0":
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

        # Enforce live operation_constraints (aspect_ratio, conditional_max ref_images, audio support)
        allowed_ar = op_limits.get("aspect_ratios")
        if allowed_ar and params.get("aspect_ratio") and params["aspect_ratio"] not in allowed_ar:
            params["aspect_ratio"] = "16:9" if "16:9" in allowed_ar else allowed_ar[0]

        max_v = int(op_limits.get("max_ref_videos", 10))
        if eff_videos and max_v > 0:
            eff_videos = eff_videos[:max_v]
            params[rc_fmap.get("ref_videos") or rc_fmap.get("ref_videos_field", "ref_videos")] = eff_videos

        wire_images = []
        if ref_img_urls:
            max_i = int(
                op_limits.get("max_ref_images_with_video", op_limits.get("max_ref_images", 10))
                if (eff_videos and max_v > 0)
                else op_limits.get("max_ref_images", 10)
            )
            if max_i > 0:
                wire_images = selected_images[:max_i]
                params[rc_fmap.get("ref_images") or rc_fmap.get("ref_images_field", "ref_images")] = ref_img_urls[:max_i]

        if ref_aud_urls and op_limits.get("supports_audio_url", True) and int(op_limits.get("max_ref_audios", 0)) > 0:
            max_a = int(op_limits.get("max_ref_audios", 3))
            params[rc_fmap.get("ref_audios") or rc_fmap.get("ref_audios_field", "audio_urls")] = ref_aud_urls[:max_a]

        try:
            canonical_prompt = _submission_prompt(shot, wire_images)
        except ValueError as exc:
            attempts.append({"route": tier, "model": model, "status": "failed",
                             "error": {"code": "REFERENCE_MISMATCH", "message": str(exc)}})
            continue
        effective_prompt = _format_prompt_for_video_model(canonical_prompt, model, gen_type)

        params_file = run_dir / "params" / f"{sid}_{tier}.json"
        params_file.parent.mkdir(parents=True, exist_ok=True)
        params_file.write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")

        idem_key = f"vid-{sid}-{tier}-{uuid.uuid4().hex[:10]}"
        for retry_idx in range(max_attempts):
            _emit_progress(
                "video_submit",
                f"{sid} 已提交至 {model}（{tier}，第 {retry_idx + 1} 次），云端视频渲染中（通常需 1~5 分钟）…",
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
            resp = _submit_media(cmd, sid, tier, runner)
            if resp.get("ok"):
                data = resp.get("data", {})
                res_url, task_id, node_id = _resolve_task_result_url(data, "video", project_id, runner)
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
                    except Exception:
                        downloaded_path = None
                if os.environ.get("XIAOBAI_MEDIA_JOB_ID") and downloaded_path is None:
                    return {"shot_id": sid, "status": "halted",
                            "error": {"code": "COLLECTION_FAILED", "data": {"task_id": task_id}}}
                _persist_active_task_locked(run_id, "video", sid, None)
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
                }

            err = resp.get("error", {})
            err_data = err.get("data") or {}
            if err_data.get("node_id"):
                reuse_node_id = str(err_data["node_id"])
            action = _classify_error(err, policy)
            attempts.append(
                {
                    "route": tier,
                    "model": model,
                    "status": "failed",
                    "error": err,
                    "action": action,
                    "idempotency_key": idem_key,
                }
            )
            if action == "halt":
                _persist_active_task_locked(run_id, "video", sid, None)
                _emit_progress(
                    "video_halted",
                    f"{sid} 在 {model} 中止：{str(err.get('message') or err.get('code') or '')[:120]}",
                    shot_id=sid,
                    model=model,
                    route=tier,
                )
                return {"shot_id": sid, "status": "halted", "error": err, "attempts": attempts}
            if action == "replay_same_key" and retry_idx + 1 < max_attempts:
                timeout_tid = _extract_task_id_from_error(err)
                # CRITICAL: When updream CLI reports TASK_TIMEOUT with a task_id (in data OR message),
                # ALWAYS persist task_id immediately and continue polling via `updream task wait <task_id>`
                # instead of re-calling `generate` (which triggers duplicate spend).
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
                            except Exception:
                                downloaded_path = None
                        _persist_active_task_locked(run_id, "video", sid, None)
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
                        }
                    if outcome == "halted":
                        attempts.append({"route": tier, "model": model, "task_id": timeout_tid, "status": "halted_verify_task", "error": wpayload})
                        return {"shot_id": sid, "status": "halted", "error": wpayload, "attempts": attempts}
                    _persist_active_task_locked(run_id, "video", sid, None)
                    w_action = _classify_error(wpayload, policy)
                    attempts.append({"route": tier, "model": model, "task_id": timeout_tid, "status": "failed_after_wait", "error": wpayload, "action": w_action})
                    if w_action == "halt":
                        _emit_progress(
                            "video_halted",
                            f"{sid} 在 {model} 中止：{str(wpayload.get('message') or wpayload.get('code') or '')[:120]}",
                            shot_id=sid,
                            model=model,
                            route=tier,
                        )
                        return {"shot_id": sid, "status": "halted", "error": wpayload, "attempts": attempts}
                    short_err = str(wpayload.get("message") or wpayload.get("code") or "续等失败")[:100]
                    _emit_progress(
                        "video_fallback",
                        f"{sid} 在 {model}（{tier}）续等后失败：{short_err}，准备切换备选路由重试…",
                        shot_id=sid,
                        model=model,
                        route=tier,
                    )
                    break

                _emit_progress(
                    "video_retry",
                    f"{sid} 遇到 {err.get('code') or '超时/网络抖动'}，保持幂等键继续等待/重试 {model}…",
                    shot_id=sid,
                    model=model,
                    route=tier,
                )
                idem_key = err_data.get("idempotency_key") or idem_key
                continue
            short_err = str(err.get("message") or err.get("code") or "未知错误")[:100]
            _emit_progress(
                "video_fallback",
                f"{sid} 在 {model}（{tier}）失败：{short_err}，准备切换备选路由重试…",
                shot_id=sid,
                model=model,
                route=tier,
            )
            break

    return {"shot_id": sid, "status": "failed", "attempts": attempts}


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
    """Execute design images and/or video shots with auto fallback, takes archiving & locked merges.

    Demo-stage policy: budget_cap / credit pre-estimation blocking is disabled so the end-to-end
    workflow never stalls on heuristic credit ceilings; workflow confirmation gates live at the
    phase transition level.

    phase:
      - ``design``: run pending non-optional design_image_stage tasks
      - ``smoke``: run hero smoke shot (and its dependent design image if needed)
      - ``batch``: run remaining pending video shots concurrently
      - ``repair``: re-run specified shot_ids (or pending_repair shots)
    """
    _ = confirmed  # Kept in signature for CLI/API backward compatibility (flow confirmation lives in Extension gates)
    state = load_run_state(run_id)
    policy = load_adapter_policy()
    rdir = run_dir_of(run_id)
    if not dry_run:
        with _run_state_lock(run_id):
            state=load_run_state(run_id)
            old_basis=state.get('credits_spent_basis')
            reconciliation=reconcile_receipts(state,policy)
            if reconciliation['duplicate_receipts'] or old_basis!='local_estimate':save_run_state(state)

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
    if not dry_run and not effective_project_id and should_auto_create:
        proj_title = state.get("blueprint_title") or state.get("topic") or run_id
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
    elif effective_project_id and not state.get("updream_project_id"):
        with _run_state_lock(run_id):
            live = load_run_state(run_id)
            live["updream_project_id"] = effective_project_id
            save_run_state(live)
            state = live

    # Select target video shots & required design/ref image tasks
    all_gen_shots = [s for s in state["video_shots"] if s["shot_state"] == "generate"]
    all_designs = list(state.get("design_image_stage", []))
    if phase == "design":
        target_shots = []
        if shot_ids:
            req_dids = set(shot_ids)
            target_designs = [d for d in all_designs if d["design_id"] in req_dids]
        else:
            target_designs = [d for d in all_designs if d.get("status") != "completed" and (not d.get("optional") or d.get("enabled"))]
    elif phase == "smoke":
        hero_id = state["summary"].get("hero_smoke_shot_id")
        if shot_ids:
            target_shots = [s for s in all_gen_shots if s["shot_id"] in set(shot_ids)]
        else:
            hero = next((s for s in all_gen_shots if s["shot_id"] == hero_id), all_gen_shots[0] if all_gen_shots else None)
            target_shots = [hero] if hero else []
        dep_ids: set[str] = set()
        for s in target_shots:
            dep_ids.update(_collect_shot_design_deps(s))
        target_designs = [d for d in all_designs if d["design_id"] in dep_ids and d.get("status") != "completed"]
    elif phase == "repair":
        if shot_ids:
            req_set = set(shot_ids)
            target_designs = [d for d in all_designs if d["design_id"] in req_set]
            target_shots = [s for s in state["video_shots"] if s["shot_id"] in req_set]
        else:
            target_designs = [d for d in all_designs if d.get("status") == "pending_repair"]
            target_shots = [s for s in state["video_shots"] if s.get("status") == "pending_repair"]
        # Also run any pending/pending_repair designs depended upon by the repaired video shots
        dep_ids_rep: set[str] = set()
        for s in target_shots:
            dep_ids_rep.update(_collect_shot_design_deps(s))
        seen_td = {d["design_id"] for d in target_designs}
        for d in all_designs:
            if d["design_id"] in dep_ids_rep and d["design_id"] not in seen_td and d.get("status") != "completed":
                target_designs.append(d)
                seen_td.add(d["design_id"])
    else:  # batch
        if shot_ids:
            target_shots = [s for s in all_gen_shots if s["shot_id"] in set(shot_ids)]
        else:
            target_shots = [s for s in all_gen_shots if s.get("status") != "completed"]
        dep_ids_b: set[str] = set()
        for s in target_shots:
            dep_ids_b.update(_collect_shot_design_deps(s))
        target_designs = [d for d in all_designs if (d["design_id"] in dep_ids_b or not d.get("optional")) and d.get("status") != "completed"]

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
    prep_report = preprocess_run_media(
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
    state = load_run_state(run_id)  # reload preprocessed URLs

    # Guard against placeholder-only原片视觉换角 runs missing required source video before hitting paid API.
    if not dry_run and prep_report.get("missing_local_assets"):
        target_shot_set = {s["shot_id"] for s in target_shots}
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
                "message": f"镜头 {unready_shots} 需要原片参考视频，但当前缺少本地源视频。请上传参考视频，或用 shot_refs 切换为 ref2v 生成。",
                "unready_shots": unready_shots,
                "missing_local_assets": blocking_missing,
            }

    # 1. Run design/reference images first and merge each completed image under exclusive lock
    design_results: list[dict[str, Any]] = []
    if target_designs:
        for d in target_designs:
            d_live_snap = next((x for x in load_run_state(run_id).get("design_image_stage", []) if x["design_id"] == d["design_id"]), d)
            dres = _execute_single_design_image(
                run_id,
                rdir,
                d_live_snap,
                state["aspect_ratio"],
                policy,
                effective_project_id,
                dry_run,
                runner,
                is_repair=(phase == "repair" or d_live_snap.get("status") == "pending_repair"),
            )
            design_results.append(dres)
            with _run_state_lock(run_id):
                live = load_run_state(run_id)
                d_live = next((x for x in live.get("design_image_stage", []) if x["design_id"] == dres["design_id"]), None)
                if d_live is not None:
                    if dres['status']=='completed':reuse_completion(d_live,dres)
                    d_live["status"] = dres["status"]
                    d_live.setdefault("attempts", []).extend(dres.get("attempts", []))
                    if dres.get("node_id"):
                        d_live["node_id"] = dres["node_id"]
                    if dres["status"] == "completed":
                        d_live["model_used"] = dres.get("model")
                        d_live["result_url"] = dres.get("result_url")
                        d_live["local_path"] = dres.get("local_path")
                        d_live.pop("repair_note", None)
                        d_live.pop("active_task_id", None)
                        if not dry_run and not dres.get('reused'):
                            takes = list(d_live.get("takes") or [])
                            ver_num = int(dres.get("version") or (len(takes) + 1))
                            takes.append(
                                {
                                    "take_id": f"{dres['design_id']}_v{ver_num}",
                                    "version": ver_num,
                                    "local_path": dres.get("local_path"),
                                    "result_url": dres.get("result_url"),
                                    "model": dres.get("model"),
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
                state = live

            if dres["status"] == "halted":
                return {
                    "ok": False,
                    "halted": True,
                    "stage": "design",
                    "design_results": design_results,
                    "video_results": [],
                    "results": design_results,
                    "error": dres.get("error"),
                }

    # 2. Run video shots concurrently and merge each completed shot under exclusive lock
    video_results: list[dict[str, Any]] = []
    if target_shots:
        state = load_run_state(run_id)
        s_map = {s["shot_id"]: s for s in state["video_shots"]}
        live_targets = [s_map[s["shot_id"]] for s in target_shots if s["shot_id"] in s_map]
        total_targets = len(live_targets)
        workers = 1 if total_targets == 1 else max(1, min(max_concurrency, total_targets))
        done_so_far = 0
        failed_so_far = 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(_execute_single_video_shot, run_id, rdir, sh, policy, effective_project_id, dry_run, runner, phase == "repair"): sh["shot_id"]
                for sh in live_targets
            }
            for fut in as_completed(futs):
                vres = fut.result()
                video_results.append(vres)
                with _run_state_lock(run_id):
                    live = load_run_state(run_id)
                    sh = next((x for x in live.get("video_shots", []) if x["shot_id"] == vres["shot_id"]), None)
                    if sh is not None:
                        if vres['status']=='completed':reuse_completion(sh,vres)
                        sh.setdefault("attempts", []).extend(vres.get("attempts", []))
                        sh["status"] = vres["status"]
                        if vres.get("node_id"):
                            sh["node_id"] = vres["node_id"]
                        if vres["status"] == "completed":
                            done_so_far += 1
                            sh["model_used"] = vres.get("model")
                            sh["route_used"] = vres.get("route_used")
                            sh["task_id"] = vres.get("task_id")
                            sh["result_url"] = vres.get("result_url")
                            sh.pop("active_task_id", None)
                            sh.pop("repair_note", None)
                            if vres.get("duration_actual_sec") is not None:
                                sh["duration_actual_sec"] = vres["duration_actual_sec"]
                            if vres.get("local_path"):
                                sh["generated_local_path"] = vres["local_path"]
                            if not dry_run and not vres.get('reused'):
                                takes = list(sh.get("takes") or [])
                                ver_num = int(vres.get("version") or (len(takes) + 1))
                                takes.append(
                                    {
                                        **{k: vres[k] for k in ("prompt", "ref_images") if k in vres},
                                        "take_id": f"{vres['shot_id']}_v{ver_num}",
                                        "version": ver_num,
                                        "local_path": vres.get("local_path"),
                                        "result_url": vres.get("result_url"),
                                        "model": vres.get("model"),
                                        "route_used": vres.get("route_used"),
                                        "task_id": vres.get("task_id"),
                                        "media_job_id": os.getenv('XIAOBAI_MEDIA_JOB_ID'),
                                        "estimated_credits": int(round(float(sh['duration_sec'])*rate)),
                                        "duration_actual_sec": vres.get("duration_actual_sec"),
                                        "created_at": _now_iso(),
                                    }
                                )
                                sh.pop("latest_qc_report", None)
                                sh["takes"] = takes
                                sh["active_take_index"] = len(takes) - 1
                                live["credits_spent"] = int(live.get("credits_spent", 0)) + int(round(float(sh["duration_sec"]) * rate))
                        else:
                            failed_so_far += 1
                    _recompute_summary(live)
                    save_run_state(live)
                    state = live

                _emit_progress(
                    "batch_progress",
                    f"已完成 {done_so_far}/{total_targets} 镜" + (f"（失败/中止 {failed_so_far}）" if failed_so_far else "") + f" · 最新：{vres['shot_id']} ({vres['status']})",
                    shot_id=vres["shot_id"],
                    shot_status=vres["status"],
                    completed=done_so_far,
                    failed=failed_so_far,
                    total=total_targets,
                    model=vres.get("model"),
                    route=vres.get("route_used"),
                    task_id=vres.get("task_id"),
                )

    halted = any(r.get("status") == "halted" for r in video_results) or any(r.get("status") == "halted" for r in design_results)
    failed = any(r.get("status") == "failed" for r in video_results) or any(r.get("status") == "failed" for r in design_results)
    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        if phase == "smoke" and not halted and not failed:
            live["phase"] = "SMOKE"
        elif phase in ("batch", "repair") and not halted and not failed:
            live["phase"] = "BATCH"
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
        "budget": state["budget"],
        "summary": state["summary"],
    }
