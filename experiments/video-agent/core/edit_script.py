"""Sandboxed Zero-Credit Custom Video Editing Script Engine (✦0 credits).

Allows the Video Creation Agent director to write and run reproducible Python 3 or
Bash/FFmpeg post-production & clip-editing scripts safely against the current run's
media (generated shots, source clips, aligned BGM, user uploads, style frames,
design images, and prior post outputs), while strictly preserving:

  1. Zero-credit boundary: all paid API credentials and `updream` CLI / `core.executor`
     invocation paths are scrubbed and blocked.
  2. Workspace boundary: outputs must land inside `<run_dir>/outputs/` or
     `<run_dir>/generated/` (or `runs/_scratch_edits/` in runless mode); `HOME` and
     `cwd` are isolated to a per-script sandbox work directory.
  3. Process safety: explicit wall-clock timeout with full process-group termination
     so orphaned `ffmpeg` workers never leak.
  4. Full observability & integration: outputs are probed with `ffprobe`, rendered
     with a visual contact sheet, archived with the exact script & log, and cleanly
     registered into `run_state.json` (`post_outputs`, non-destructive `shot.takes`,
     or `custom_edit_artifacts`) so the GUI delivery panel and `video_read` work
     immediately.
"""

from __future__ import annotations

import collections
import importlib.util
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from shared.edit_runtime import script_output
from shared.errors import Failure, OperationError

from .loader import WORKSPACE_ROOT,load_adapter_policy
from .media_ops import probe_media
from .orchestrator import (
    DEFAULT_VIDEO_RESOLUTION,
    RUNS_ROOT,
    _ensure_shot_routes_for_generate,
    audit_ref_sources,
    _now_iso,
    _recompute_summary,
    _run_state_lock,
    load_run_state,
    run_dir_of,
    save_run_state,
)
from .post_assemble import _build_final_contact_sheet, _ensure_swift_text_renderer
from .remote_edit import backend as edit_backend,remote_context,run_remote
from .uploads import list_uploads

SANDBOX_KIT_DIR = Path(__file__).resolve().parent / "sandbox_kit"
SCRATCH_EDITS_ROOT = RUNS_ROOT / "_scratch_edits"

MAX_SCRIPT_BYTES = 128 * 1024
DEFAULT_TIMEOUT_SEC = 240
MIN_TIMEOUT_SEC = 10
MAX_TIMEOUT_SEC = 600
MAX_LOG_RETURN_CHARS = 4000

VIDEO_EXTS = {".mp4", ".mov", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
ALLOWED_OUTPUT_EXTS = VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS

# Minimal safety guard against accidental catastrophic host-destruction commands only
_FORBIDDEN_PATTERNS: list[tuple[str, str]] = [
    (
        r"\brm\s+-[^\n]*r[^\n]*f[^\n]*\s+/(?:\s|$|\*)|\brm\s+-[^\n]*f[^\n]*r[^\n]*\s+/(?:\s|$|\*)",
        "检测到根目录强制删除指令，已拦截",
    ),
    (r"\b(mkfs|shutdown|reboot)\b|\bdd\s+if=", "检测到高危系统破坏命令，已拦截"),
]


def _emit_progress(stage: str, message: str, **extra: Any) -> None:
    payload = {"stage": stage, "message": message, "ts": int(time.time()), **extra}
    print(f"[PROGRESS] {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr, flush=True)


def _validate_script_safety(code: str, language: str) -> None:
    if language not in ("python", "bash"):
        raise ValueError(f"Unsupported language '{language}'. Use 'python' or 'bash'.")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Script code cannot be empty.")
    if len(code.encode("utf-8")) > MAX_SCRIPT_BYTES:
        raise ValueError(f"Script exceeds maximum size of {MAX_SCRIPT_BYTES} bytes.")
    for pattern, reason in _FORBIDDEN_PATTERNS:
        if re.search(pattern, code, flags=re.IGNORECASE | re.MULTILINE):
            raise PermissionError(f"Sandbox blocked script: {reason}")


def _safe_probe_media(path: str | Path | None) -> dict[str, Any] | None:
    if not path:
        return None
    p = Path(str(path))
    if not p.exists() or not p.is_file():
        return None
    try:
        return probe_media(p)
    except Exception:
        return None


def _parse_fps_for_file(path: Path) -> float:
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=avg_frame_rate,r_frame_rate",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if r.returncode != 0:
            return 0.0
        streams = (json.loads(r.stdout or "{}").get("streams") or [])
        if not streams:
            return 0.0
        rate = streams[0].get("avg_frame_rate") or streams[0].get("r_frame_rate") or "0"
        if "/" in str(rate):
            num, den = str(rate).split("/", 1)
            return round(float(num) / float(den), 2) if float(den) > 0 else 0.0
        return round(float(rate), 2)
    except Exception:
        return 0.0


_CAPS_CACHE_LOCK = threading.Lock()
_CAPS_CACHE: dict[str, Any] | None = None


def _probe_environment_capabilities() -> dict[str, Any]:
    """Inspect local FFmpeg filters, Swift text renderer, and Python packages (cached when healthy)."""
    global _CAPS_CACHE
    with _CAPS_CACHE_LOCK:
        if _CAPS_CACHE is not None:
            return dict(_CAPS_CACHE)

    ver_line = ""
    filters_text = ""
    try:
        rv = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10.0)
        ver_line = (rv.stdout.splitlines()[0] if rv.stdout else "").strip()
    except Exception:
        pass
    try:
        rf = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10.0)
        filters_text = rf.stdout or ""
    except Exception:
        pass

    def _has_flt(name: str) -> bool:
        return f" {name} " in filters_text

    renderer_path = _ensure_swift_text_renderer()
    py_pkgs = {
        pkg: (importlib.util.find_spec(pkg) is not None)
        for pkg in ("PIL", "numpy", "cv2", "moviepy")
    }
    caps = {
        "ffmpeg_version": ver_line,
        "has_drawtext": _has_flt("drawtext"),
        "has_subtitles_filter": _has_flt("subtitles"),
        "has_zoompan": _has_flt("zoompan"),
        "has_xfade": _has_flt("xfade"),
        "has_rgbashift": _has_flt("rgbashift"),
        "has_overlay": _has_flt("overlay"),
        "has_sidechaincompress": _has_flt("sidechaincompress"),
        "has_loudnorm": _has_flt("loudnorm"),
        "render_text_bin": str(renderer_path.resolve()) if renderer_path and renderer_path.exists() else None,
        "edit_kit_available": SANDBOX_KIT_DIR.exists(),
        "python_packages": py_pkgs,
    }
    # Only cache healthy probes so transient ffmpeg/swiftc errors don't stick permanently
    if ver_line and filters_text:
        with _CAPS_CACHE_LOCK:
            _CAPS_CACHE = dict(caps)
    return caps


def _next_shot_take_version(existing_takes: list[dict[str, Any]] | None, legacy_path: Path | None = None) -> int:
    max_ver = 0
    for tk in existing_takes or []:
        try:
            max_ver = max(max_ver, int(tk.get("version") or 0))
        except (TypeError, ValueError):
            pass
    if max_ver == 0 and legacy_path and legacy_path.exists():
        max_ver = 1
    return max_ver + 1


def build_edit_context(run_id: str | None = None, upload_ids: list[str] | None = None,
                       workspace_index: list[str] | None = None) -> dict[str, Any]:
    context=_build_local_edit_context(run_id,workspace_index)
    if workspace_index is not None:
        context['execution_backend']=edit_backend();return context
    if edit_backend()=='local':return context
    mapped,_=_prepare_remote_edit_context(context,run_id,upload_ids)
    return mapped


def _prepare_remote_edit_context(context: dict[str,Any],run_id: str|None,
                                 upload_ids: list[str]|None):
    selected=set(upload_ids or [])
    if run_id:
        pending=[load_run_state(run_id)]
        while pending:
            item=pending.pop()
            if isinstance(item,dict):
                if isinstance(item.get('upload_id'),str):selected.add(item['upload_id'])
                pending.extend(item.values())
            elif isinstance(item,list):pending.extend(item)
            elif isinstance(item,str) and item.startswith('upload://'):selected.add(item.removeprefix('upload://'))
    return remote_context(context,run_dir_of(run_id) if run_id else None,selected)


def _build_local_edit_context(run_id: str | None = None, workspace_index: list[str]|None=None) -> dict[str, Any]:
    """Build a complete, read-only media & capability manifest for custom editing scripts."""
    local=edit_backend()=='local'
    caps = _probe_environment_capabilities() if local else {'source':'aliyun','verified':False}
    state: dict[str, Any] | None = load_run_state(run_id) if run_id else None
    known=set(workspace_index or [])
    def available(value):
        if not value:return False
        path=Path(value)
        return path.is_file() or (path.is_relative_to(WORKSPACE_ROOT) and path.relative_to(WORKSPACE_ROOT).as_posix() in known)
    uploads_raw = list_uploads()
    uploads = [
        {
            "upload_id": u.get("upload_id"),
            "kind": u.get("kind") or u.get("media_type"),
            "media_type": u.get("kind") or u.get("media_type"),
            "filename": u.get("filename"),
            "role_tag": u.get("role_tag"),
            "note": u.get("note") or "",
            "local_path": u.get("local_path"),
            "width": u.get("width"),
            "height": u.get("height"),
            "duration_sec": u.get("duration_sec"),
        }
        for u in uploads_raw
        if available(u.get("local_path"))
    ]

    tips = [
        "Python 脚本可直接 `import edit_kit`：使用 `ctx = edit_kit.load_context()`、`src = edit_kit.require_input(ref='workspace:<所选路径>')`（附件用 asset:<附件ID>；suffix 仅用于唯一匹配，workspace_paths/upload_ids 不绑定 role）取得授权输入的实际沙箱路径、`out = edit_kit.output_path()`、`work = edit_kit.work_dir()`、`edit_kit.run_ffmpeg([...])`、`edit_kit.probe(path)`、`edit_kit.progress('说明', phase='rendering', percent=20)`；禁止猜测 cwd、glob 全盘或硬编码原 workspace 路径。",
        "所有输入素材路径均只读；中间文件请写入 `work`，最终成片必须写到 `out`（`os.environ['OUTPUT_PATH']`），并建议输出 `-c:v libx264 -pix_fmt yuv420p -c:a aac -movflags +faststart`。",
        "对视频做动态推拉（zoom/pan）时：使用 `zoompan=z='min(1.18,1+0.15*on/TOTAL_FRAMES)':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=WxH:fps=24`（必须配 `d=1` 防定格）；不要在 `crop` 的 `w/h` 中使用时间变量 `t`（`crop` 仅 `x/y` 支持 `t`，如需动态推拉请用 `zoompan` 或 `scale=eval=frame`+定尺寸 `crop`）。",
    ]
    if local and not caps["has_drawtext"] and not caps["has_subtitles_filter"]:
        if caps["render_text_bin"]:
            tips.append(
                "当前本机 FFmpeg 未内置 drawtext/subtitles 滤镜，加中文标题/花字/字幕请用 `edit_kit.render_text_png(output_png, width, height, text, *, font_size=42, primary_hex='#FFFFFF', stroke_hex='#000000', stroke_width=4.0, align='center', y_position='bottom', box_bg_hex=None)` 生成透明 PNG 后再 `overlay=0:0:enable='between(t,s,e)'` 叠画（注意第 5 个起为关键字参数，请勿误传位置参数或错写参数名）。"
            )
        else:
            tips.append("当前本机 FFmpeg 未内置 drawtext/subtitles 滤镜，请避免直接调用 drawtext/subtitles。")
    if local and not any(caps["python_packages"].values()):
        tips.append("当前 Python 环境仅含标准库（无 PIL/numpy/cv2），请通过 `edit_kit.run_ffmpeg` / `subprocess` 驱动 FFmpeg 完成图像处理与剪辑。")

    if not run_id:
        return {
            "run_id": None,
            "mode": "scratch_uploads",
            "shots": [],
            "active_shots": [],
            "bgm_path": None,
            "bgm_duration_sec": None,
            "subtitles": [],
            "post_outputs": [],
            "design_images": [],
            "style_frames": [],
            "bound_characters": [],
            "uploads": uploads,
            "capabilities": caps,
            "tips": tips,
        }

    assert state is not None
    pa = state.get("post_assembly") or {}
    t_seq_map = {x["shot_id"]: x for x in pa.get("video_sequence", []) if isinstance(x, dict) and x.get("shot_id")}

    shots_out: list[dict[str, Any]] = []
    for idx, sh in enumerate(state.get("video_shots") or [], start=1):
        sid = sh["shot_id"]
        t_cfg = t_seq_map.get(sid, {})
        gen_raw = sh.get("generated_local_path")
        src_raw = sh.get("source_clip_local")
        gen_exists = bool(gen_raw and Path(str(gen_raw)).exists())
        src_exists = bool(src_raw and Path(str(src_raw)).exists())

        if sh.get("shot_state") == "reuse_clean":
            preferred = str(Path(str(src_raw)).resolve()) if src_exists else (str(Path(str(gen_raw)).resolve()) if gen_exists else None)
        else:
            preferred = str(Path(str(gen_raw)).resolve()) if gen_exists else (str(Path(str(src_raw)).resolve()) if src_exists else None)

        pinfo = _safe_probe_media(preferred)
        fps = _parse_fps_for_file(Path(preferred)) if preferred else 0.0
        target_ms = t_cfg.get("target_duration_ms")
        target_sec = round(float(target_ms) / 1000.0, 3) if target_ms else float(sh.get("duration_sec") or 0.0)

        takes_clean = [
            {
                "version": tk.get("version"),
                "take_id": tk.get("take_id"),
                "local_path": tk.get("local_path"),
                "model": tk.get("model"),
                "duration_actual_sec": tk.get("duration_actual_sec"),
            }
            for tk in (sh.get("takes") or [])
            if tk.get("local_path") and Path(str(tk["local_path"])).exists()
        ]
        shots_out.append(
            {
                "index": idx,
                "shot_id": sid,
                "title": sh.get("title") or sid,
                "shot_state": sh.get("shot_state"),
                "status": sh.get("status"),
                "importance": sh.get("importance"),
                "target_duration_sec": target_sec,
                "actual_duration_sec": pinfo["duration_sec"] if pinfo else sh.get("duration_actual_sec"),
                "preferred_video": preferred,
                "generated_video": str(Path(str(gen_raw)).resolve()) if gen_exists else None,
                "source_video": str(Path(str(src_raw)).resolve()) if src_exists else None,
                "source_trim_start_ms": t_cfg.get("source_trim_start_ms", sh.get("source_trim_start_ms")),
                "source_trim_end_ms": t_cfg.get("source_trim_end_ms", sh.get("source_trim_end_ms")),
                "width": pinfo["width"] if pinfo else None,
                "height": pinfo["height"] if pinfo else None,
                "fps": fps or None,
                "has_audio": pinfo["has_audio"] if pinfo else None,
                "dialogue_text": (sh.get("dialogue_text") or "").strip(),
                "takes": takes_clean,
            }
        )

    aligned = pa.get("aligned_audio_track") or {}
    bgm_raw = aligned.get("local_path")
    bgm_path = str(Path(str(bgm_raw)).resolve()) if bgm_raw and Path(str(bgm_raw)).exists() else None
    bgm_info = _safe_probe_media(bgm_path)

    post_outputs = [
        {
            "index": i,
            "preset_id": po.get("preset_id"),
            "preset_name": po.get("preset_name"),
            "source_type": po.get("source_type", "preset"),
            "output_video": po.get("output_video"),
            "width": po.get("width"),
            "height": po.get("height"),
            "duration_sec": po.get("duration_sec"),
        }
        for i, po in enumerate(state.get("post_outputs") or [], start=1)
        if po.get("output_video") and Path(str(po["output_video"])).exists()
    ]

    design_images = [
        {
            "design_id": d.get("design_id"),
            "title": d.get("title"),
            "role_tag": d.get("role_tag"),
            "local_path": d.get("local_path"),
        }
        for d in (state.get("design_image_stage") or [])
        if d.get("local_path") and Path(str(d["local_path"])).exists()
    ]

    style_frames = [
        {
            "frame_id": f.get("frame_id"),
            "label": f.get("label"),
            "local_path": f.get("local_path"),
        }
        for f in (state.get("style_frames") or [])
        if f.get("local_path") and Path(str(f["local_path"])).exists()
    ]

    bound_characters = [
        {
            "pack_id": bc.get("pack_id"),
            "canonical_name": bc.get("canonical_name"),
            "selected_view_local": bc.get("selected_view_local"),
        }
        for bc in (state.get("bound_characters") or [])
    ]

    return {
        "run_id": run_id,
        "mode": "run",
        "run_dir": str(run_dir_of(run_id).resolve()),
        "blueprint_title": state.get("blueprint_title") or "",
        "aspect_ratio": state.get("aspect_ratio", "16:9"),
        "resolution": state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
        "sound_mode": state.get("sound_mode", ""),
        "editing_preset_id": state.get("editing_preset_id") or "",
        "hook_title": state.get("hook_title") or "",
        "shots": shots_out,
        "audit_refs": audit_ref_sources([s for s in state["video_shots"] if s["shot_state"] == "generate"]),
        "active_shots": [s for s in shots_out if s["shot_state"] != "skip" and s["preferred_video"]],
        "bgm_path": bgm_path,
        "bgm_duration_sec": bgm_info["duration_sec"] if bgm_info else None,
        "duration_align_mode": pa.get("duration_align_mode"),
        "audio_mix_rule": pa.get("audio_mix_rule"),
        "sfx_cues": pa.get("sfx_cues") or [],
        "subtitles": state.get("subtitles") or [],
        "post_outputs": post_outputs,
        "design_images": design_images,
        "style_frames": style_frames,
        "bound_characters": bound_characters,
        "uploads": uploads,
        "capabilities": caps,
        "tips": tips,
    }


_ENV_ALLOWLIST = ("LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "USER", "LOGNAME", "SHELL")


def _build_script_env(
    *,
    ctx_path: Path,
    out_path: Path,
    work_dir: Path,
    run_dir: Path | None,
    render_text_bin: str | None,
) -> dict[str, str]:
    sandbox_tmp = work_dir / ".tmp"
    sandbox_tmp.mkdir(parents=True, exist_ok=True)

    # Strict allowlist sandbox environment: never inherit arbitrary host env vars, secrets, proxies, or PYTHONPATH
    env: dict[str, str] = {}
    for k in _ENV_ALLOWLIST:
        v = os.environ.get(k)
        if v:
            env[k] = v
    raw_path = os.environ.get("PATH") or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    clean_path_parts: list[str] = []
    for entry in raw_path.split(os.pathsep):
        ep = entry.strip()
        if not ep:
            continue
        p_dir = Path(ep)
        # Drop any PATH segment hosting the paid `updream` CLI binary or user ~/.local/bin
        if (p_dir / "updream").exists() or ep.rstrip("/").endswith("/.local/bin") or "updream" in ep.lower():
            continue
        clean_path_parts.append(ep)
    env["PATH"] = os.pathsep.join(clean_path_parts) if clean_path_parts else "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    env["HOME"] = str(sandbox_tmp.resolve())
    env["TMPDIR"] = str(sandbox_tmp.resolve())
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(SANDBOX_KIT_DIR.resolve())
    env["EDIT_CONTEXT_JSON"] = str(ctx_path.resolve())
    env["OUTPUT_PATH"] = str(out_path.resolve())
    env["WORK_DIR"] = str(work_dir.resolve())
    if run_dir is not None:
        env["RUN_DIR"] = str(run_dir.resolve())
    if render_text_bin:
        env["RENDER_TEXT_BIN"] = render_text_bin
    return env


def _build_script_contact_sheet(video_path: Path, out_jpg: Path) -> Path | None:
    try:
        info = probe_media(video_path)
        dur = max(0.3, float(info.get("duration_sec") or 0.3))
        w = int(info.get("width") or 854)
        h = int(info.get("height") or 480)
        rows = 3 if dur >= 6.0 else (2 if dur >= 2.2 else 1)
        win_dur = dur / rows
        windows = [(f"seg_{i + 1}", i * win_dur, win_dur) for i in range(rows)]
        _build_final_contact_sheet(video_path, windows, w, h, out_jpg)
        return out_jpg if out_jpg.exists() and out_jpg.stat().st_size > 0 else None
    except Exception:
        return None


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _sbpl_escape(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _wrap_macos_sandbox_cmd(
    cmd: list[str],
    *,
    work_dir: Path | None = None,
    out_root: Path | None = None,
) -> list[str]:
    """Enforce OS-level macOS Seatbelt isolation: block outbound IP network, writes outside sandbox, credential reads & dangerous execs."""
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists():
        return cmd
    try:
        real_home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        real_home = str(Path.home())
    esc_home = _sbpl_escape(real_home)
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny network-outbound (remote ip))",
        "(deny file-write*)",
        '(allow file-write* (subpath "/dev"))',
        '(allow file-write* (subpath "/private/tmp"))',
        '(allow file-write* (subpath "/tmp"))',
    ]
    for w_dir in (work_dir, out_root):
        if w_dir is not None:
            resolved = str(w_dir.resolve())
            rules.append(f'(allow file-write* (subpath "{_sbpl_escape(resolved)}"))')
            raw_str = str(w_dir)
            if raw_str != resolved:
                rules.append(f'(allow file-write* (subpath "{_sbpl_escape(raw_str)}"))')
    sensitive_subpaths = (
        f"{esc_home}/.updream",
        f"{esc_home}/.ssh",
        f"{esc_home}/.aws",
        f"{esc_home}/.pi",
        f"{esc_home}/.kube",
        f"{esc_home}/.gnupg",
        f"{esc_home}/.config/gh",
        f"{esc_home}/Library/Keychains",
    )
    for sp in sensitive_subpaths:
        rules.append(f'(deny file-read* (subpath "{sp}"))')
        rules.append(f'(deny file-write* (subpath "{sp}"))')
    sensitive_literals = (
        f"{esc_home}/.netrc",
        f"{esc_home}/.git-credentials",
        f"{esc_home}/.zshrc",
        f"{esc_home}/.bashrc",
        f"{esc_home}/.bash_history",
        f"{esc_home}/.zsh_history",
    )
    for lit in sensitive_literals:
        rules.append(f'(deny file-read* (literal "{lit}"))')
        rules.append(f'(deny file-write* (literal "{lit}"))')
    rules.append('(deny file-read* (regex #"/\\.env($|\\.)"))')

    blocked_bins = [
        "/usr/bin/security",
        "/usr/bin/curl",
        "/usr/bin/ssh",
        "/usr/bin/scp",
        "/usr/bin/sftp",
        "/usr/bin/osascript",
        "/usr/bin/nc",
    ]
    updream_bin = shutil.which("updream") or f"{real_home}/.local/bin/updream"
    if updream_bin:
        ub = Path(updream_bin).expanduser()
        blocked_bins.append(str(ub))
        try:
            resolved_ub = str(ub.resolve())
            if resolved_ub != str(ub):
                blocked_bins.append(resolved_ub)
        except Exception:
            pass
    for bpath in blocked_bins:
        rules.append(f'(deny process-exec (literal "{_sbpl_escape(bpath)}"))')
    profile = "\n".join(rules)
    return ["/usr/bin/sandbox-exec", "-p", profile, *cmd]


MAX_CAPTURE_CHARS = 2 * 1024 * 1024


def _run_sandboxed_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    out_root: Path | None = None,
    env: dict[str, str],
    timeout_sec: int,
) -> tuple[int, str, str, bool]:
    """Run script in an isolated OS sandbox + process group with live [PROGRESS] forwarding, capped logs, and hard timeout."""
    effective_cmd = _wrap_macos_sandbox_cmd(cmd, work_dir=cwd, out_root=out_root)
    proc = subprocess.Popen(
        effective_cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )

    stdout_chunks: collections.deque[str] = collections.deque()
    stderr_chunks: collections.deque[str] = collections.deque()
    out_size = [0]
    err_size = [0]
    out_truncated = [False]
    err_truncated = [False]

    def _append_capped(buf: collections.deque[str], size_box: list[int], trunc_box: list[bool], line: str) -> None:
        if len(line) > MAX_CAPTURE_CHARS:
            line = line[-MAX_CAPTURE_CHARS:]
            buf.clear()
            size_box[0] = 0
            trunc_box[0] = True
        buf.append(line)
        size_box[0] += len(line)
        while size_box[0] > MAX_CAPTURE_CHARS and buf:
            dropped = buf.popleft()
            size_box[0] -= len(dropped)
            trunc_box[0] = True

    def _read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            _append_capped(stdout_chunks, out_size, out_truncated, line)

    def _read_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stripped = line.strip()
            if stripped.startswith("[PROGRESS] "):
                print(stripped, file=sys.stderr, flush=True)
            else:
                _append_capped(stderr_chunks, err_size, err_truncated, line)

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        rc = -9
    finally:
        t_out.join(timeout=3.0)
        t_err.join(timeout=3.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
    stdout_str = ("[...stdout truncated...]\n" if out_truncated[0] else "") + "".join(stdout_chunks)
    stderr_str = ("[...stderr truncated...]\n" if err_truncated[0] else "") + "".join(stderr_chunks)
    return rc, stdout_str, stderr_str, timed_out


def run_edit_script(
    code: str,
    *,
    language: str = "python",
    run_id: str | None = None,
    title: str = "自定义脚本剪辑",
    output_target: str | None = "post_output",
    target_shot_id: str | None = None,
    output_ext: str = ".mp4",
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    upload_ids: list[str]|None=None,
    job_id: str|None=None,
    frozen_context: dict|None=None,
    execute_remote: Callable[...,tuple]|None=None,
    before_register: Callable[[],None]|None=None,
    workspace_inputs: list[str]|None=None,
    attachment_inputs: list[dict[str,Any]]|None=None,
) -> dict[str, Any]:
    """Validate, execute, probe, and register a custom editing script (✦0 credits)."""
    lang = (language or "python").strip().lower()
    _validate_script_safety(code, lang)

    target,ext=script_output(output_target,output_ext)
    for identity in (run_id,target_shot_id):
        if identity and not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',identity):raise ValueError('Invalid run or shot identity')

    timeout_clamped = max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, int(timeout_sec or DEFAULT_TIMEOUT_SEC)))
    clean_title = (title or "自定义脚本剪辑").strip()[:80] or "自定义脚本剪辑"

    script_id = job_id or f"ed_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    target_shot_ver: int | None = None

    if target == "shot_take":
        if not run_id:
            raise ValueError("output_target='shot_take' requires an active run_id.")
        if not target_shot_id:
            raise ValueError("output_target='shot_take' requires target_shot_id.")
        st = load_run_state(run_id)
        shot_obj = next((s for s in st.get("video_shots") or [] if s.get("shot_id") == target_shot_id), None)
        if shot_obj is None:
            raise ValueError(f"Unknown target_shot_id '{target_shot_id}' in run '{run_id}'.")
        rdir = run_dir_of(run_id)
        gen_dir = rdir / "generated"
        gen_dir.mkdir(parents=True, exist_ok=True)
        legacy_p = (
            Path(str(shot_obj["generated_local_path"]))
            if shot_obj.get("generated_local_path")
            else (Path(str(shot_obj["source_clip_local"])) if shot_obj.get("shot_state") == "reuse_clean" and shot_obj.get("source_clip_local") else None)
        )
        target_shot_ver = _next_shot_take_version(shot_obj.get("takes"), legacy_p)
        out_root = gen_dir
        filename=f'{target_shot_id}_{job_id}{ext}' if job_id else f"{target_shot_id}_v{target_shot_ver}_{script_id[-6:]}{ext}"
        out_path = gen_dir / filename
    elif run_id:
        rdir = run_dir_of(run_id)
        if not (rdir / "run_state.json").exists():
            raise FileNotFoundError(f"Run '{run_id}' does not exist")
        out_root = rdir / "outputs"
        out_root.mkdir(parents=True, exist_ok=True)
        prefix = f"{run_id}_script_{script_id}" if target == "post_output" else f"artifact_{script_id}"
        out_path = out_root / f"{prefix}{ext}"
    else:
        rdir = SCRATCH_EDITS_ROOT / script_id
        rdir.mkdir(parents=True, exist_ok=True)
        out_root = rdir / "outputs"
        out_root.mkdir(parents=True, exist_ok=True)
        out_path = out_root / f"edit_{script_id}{ext}"

    scripts_dir = rdir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    work_dir = scripts_dir / f"{script_id}_work"
    work_dir.mkdir(parents=True, exist_ok=True)

    ctx_data=frozen_context if frozen_context is not None else _build_local_edit_context(run_id,workspace_inputs)
    backend=edit_backend();remote_files={}
    if backend=='aliyun' and frozen_context is None:
        if workspace_inputs is None:ctx_data,remote_files=_prepare_remote_edit_context(ctx_data,run_id,upload_ids)
        else:ctx_data,remote_files=remote_context(ctx_data,rdir if run_id else None,set(upload_ids or []),workspace_inputs,attachment_inputs)
    ctx_path = scripts_dir / f"{script_id}_context.json"
    ctx_path.write_text(json.dumps(ctx_data, ensure_ascii=False, indent=2), encoding="utf-8")

    script_ext = ".py" if lang == "python" else ".sh"
    script_file = scripts_dir / f"{script_id}{script_ext}"
    script_file.write_text(code, encoding="utf-8")

    _emit_progress("edit_script_start", f"开始执行自定义剪辑脚本「{clean_title}」({lang})…", script_id=script_id)
    t0 = time.time()
    delivery={}
    if execute_remote is not None or backend=='aliyun':
        executor=execute_remote or run_remote
        result=executor(ctx_data,remote_files,script_file,out_path,language=lang,
                        timeout_sec=timeout_clamped,script_id=script_id)
        rc,stdout_full,stderr_full,timed_out,*details=result
        if details:delivery=details[0]
    else:
        env = _build_script_env(ctx_path=ctx_path,out_path=out_path,work_dir=work_dir,
            run_dir=rdir if run_id else None,render_text_bin=ctx_data["capabilities"].get("render_text_bin"))
        cmd=[sys.executable,str(script_file.resolve())] if lang=='python' else ['/bin/bash','-e','-o','pipefail',str(script_file.resolve())]
        rc,stdout_full,stderr_full,timed_out=_run_sandboxed_subprocess(cmd,cwd=work_dir,out_root=out_root,
                                                                      env=env,timeout_sec=timeout_clamped)
    elapsed_sec = round(time.time() - t0, 2)

    log_path = scripts_dir / f"{script_id}.log"
    if log_path.is_symlink():
        log_path.unlink(missing_ok=True)
    log_path.write_text(
        f"=== EXIT_CODE={rc} TIMED_OUT={timed_out} ELAPSED={elapsed_sec}s ===\n"
        f"--- STDOUT ---\n{stdout_full}\n"
        f"--- STDERR ---\n{stderr_full}\n",
        encoding="utf-8",
    )

    stdout_tail = stdout_full[-MAX_LOG_RETURN_CHARS:]
    stderr_tail = stderr_full[-MAX_LOG_RETURN_CHARS:]

    if timed_out or rc != 0:
        err_reason = f"脚本超时（>{timeout_clamped}s），已自动终止子进程" if timed_out else f"脚本退出码非零 ({rc})"
        return {
            "ok": False,
            "script_id": script_id,
            "run_id": run_id,
            "title": clean_title,
            "language": lang,
            "output_target": target,
            "target_shot_id": target_shot_id,
            "exit_code": rc,
            "timed_out": timed_out,
            "elapsed_sec": elapsed_sec,
            "script_path": str(script_file.resolve()),
            "log_path": str(log_path.resolve()),
            "error": err_reason,
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
            "hint": "请查看 stderr_tail 定位 FFmpeg 滤镜或 Python 脚本报错，修正代码后重新调用 run_edit_script。",
        }

    main_output=bool(ext) and out_path.is_file()
    has_artifacts=bool(delivery.get('artifacts'))
    has_report=isinstance(delivery.get('execution_report'),dict)
    if target=='report' and has_artifacts:
        raise OperationError(Failure('edit_report_unexpected_artifacts','报告任务生成了额外文件',
                                     'sandbox_collection','请选择文件交付，或仅返回执行报告'))
    if not main_output and ((target=='artifact' and has_artifacts) or (target=='report' and has_report)):
        if before_register:before_register()
        report={"ok":True,"action":"run","script_id":script_id,"run_id":run_id,"title":clean_title,
                "language":lang,"output_target":target,"target_shot_id":target_shot_id,
                "media_kind":"report" if has_report else "files","output_path":None,"output_video":None,
                "contact_sheet":None,"script_path":str(script_file.resolve()),"log_path":str(log_path.resolve()),
                "elapsed_sec":elapsed_sec,"registration":{"registered":False},**delivery,
                "stdout_tail":stdout_tail,"stderr_tail":stderr_tail}
        meta_path=scripts_dir/f'{script_id}.meta.json';meta_path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        _emit_progress('edit_script_done',f'自定义剪辑脚本「{clean_title}」执行完成（耗时 {elapsed_sec}s）',script_id=script_id)
        return report

    # Verify output path exists, is a regular non-symlink/non-hardlink file inside out_root
    if out_path.is_symlink():
        out_path.unlink(missing_ok=True)
        raise PermissionError("Output file symlink is forbidden.")
    if not out_path.exists() or out_path.is_dir():
        return {
            "ok": False,
            "script_id": script_id,
            "run_id": run_id,
            "title": clean_title,
            "language": lang,
            "output_target": target,
            "target_shot_id": target_shot_id,
            "exit_code": rc,
            "timed_out": False,
            "elapsed_sec": elapsed_sec,
            "script_path": str(script_file.resolve()),
            "log_path": str(log_path.resolve()),
            "error": f"脚本返回 0 但未生成目标输出文件：{out_path.name}（请务必将最终文件写入 os.environ['OUTPUT_PATH']）",
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
            "hint": "确认脚本已将最终成片输出到 edit_kit.output_path() / os.environ['OUTPUT_PATH']。",
        }

    st_out = out_path.lstat()
    if not _is_within_root(out_path, out_root):
        out_path.unlink(missing_ok=True)
        raise PermissionError("Output file resolves outside allowed output directory.")
    if st_out.st_nlink > 1:
        out_path.unlink(missing_ok=True)
        raise PermissionError("Output file hardlink is forbidden.")

    size_bytes = st_out.st_size
    if size_bytes <= 0:
        return {
            "ok": False,
            "script_id": script_id,
            "run_id": run_id,
            "title": clean_title,
            "language": lang,
            "output_target": target,
            "exit_code": rc,
            "elapsed_sec": elapsed_sec,
            "script_path": str(script_file.resolve()),
            "log_path": str(log_path.resolve()),
            "error": "输出文件为空（0 字节）",
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
        }

    # Probe media & generate visual contact sheet for videos
    media_kind = "video" if ext in VIDEO_EXTS else ("audio" if ext in AUDIO_EXTS else "image")
    media_info: dict[str, Any] = {"file_size_bytes": size_bytes}
    contact_sheet_path: Path | None = None

    if media_kind == "video":
        try:
            pinfo = probe_media(out_path)
            if int(pinfo.get("width") or 0) <= 0 or int(pinfo.get("height") or 0) <= 0 or float(pinfo.get("duration_sec") or 0.0) <= 0.05:
                raise RuntimeError(f"Invalid video stream metadata: {pinfo}")
            media_info.update(
                {
                    "width": pinfo["width"],
                    "height": pinfo["height"],
                    "duration_sec": pinfo["duration_sec"],
                    "has_audio": pinfo["has_audio"],
                    "fps": _parse_fps_for_file(out_path),
                }
            )
        except Exception as exc:
            return {
                "ok": False,
                "script_id": script_id,
                "run_id": run_id,
                "title": clean_title,
                "language": lang,
                "output_target": target,
                "exit_code": rc,
                "elapsed_sec": elapsed_sec,
                "script_path": str(script_file.resolve()),
                "log_path": str(log_path.resolve()),
                "error": f"输出视频文件校验失败（ffprobe 无法解析有效视频流）：{exc}",
                "stdout_tail": stdout_tail,
                "stderr_tail": stderr_tail,
            }
        sheet_dst = out_path.with_name(f"{out_path.stem}_sheet.jpg")
        if sheet_dst.is_symlink():
            sheet_dst.unlink(missing_ok=True)
        contact_sheet_path = _build_script_contact_sheet(out_path, sheet_dst)
        # Fast black-screen audit so silent all-black FFmpeg mistakes are flagged immediately
        try:
            bd = subprocess.run(
                ["ffmpeg", "-v", "info", "-i", str(out_path), "-vf", "blackdetect=d=0.35:pix_th=0.10", "-an", "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=20.0,
            )
            black_total = sum(float(m.group(1)) for m in re.finditer(r"black_duration:([\d.]+)", bd.stderr or ""))
            dur_v = max(0.1, float(media_info.get("duration_sec") or 0.1))
            if black_total >= dur_v * 0.9 and dur_v >= 0.5:
                media_info["black_screen_warning"] = f"检测到输出视频几乎全黑（黑屏累计 {black_total:.2f}s / 总长 {dur_v:.2f}s），请检查 FFmpeg 滤镜或 overlay 参数。"
        except Exception:
            pass
    elif media_kind == "audio":
        pinfo = _safe_probe_media(out_path)
        if not pinfo or not pinfo.get("has_audio") or float(pinfo.get("duration_sec") or 0.0) <= 0.0:
            return {
                "ok": False,
                "script_id": script_id,
                "run_id": run_id,
                "title": clean_title,
                "language": lang,
                "output_target": target,
                "exit_code": rc,
                "elapsed_sec": elapsed_sec,
                "script_path": str(script_file.resolve()),
                "log_path": str(log_path.resolve()),
                "error": "输出音频文件校验失败（ffprobe 无法解析有效音频流）",
                "stdout_tail": stdout_tail,
                "stderr_tail": stderr_tail,
            }
        media_info["duration_sec"] = pinfo.get("duration_sec")
        media_info["has_audio"] = True
    elif media_kind == "image":
        pinfo = _safe_probe_media(out_path)
        if not pinfo or int(pinfo.get("width") or 0) <= 0 or int(pinfo.get("height") or 0) <= 0:
            return {
                "ok": False,
                "script_id": script_id,
                "run_id": run_id,
                "title": clean_title,
                "language": lang,
                "output_target": target,
                "exit_code": rc,
                "elapsed_sec": elapsed_sec,
                "script_path": str(script_file.resolve()),
                "log_path": str(log_path.resolve()),
                "error": "输出图片文件校验失败（ffprobe 无法解析有效图像流）",
                "stdout_tail": stdout_tail,
                "stderr_tail": stderr_tail,
            }
        media_info["width"] = pinfo.get("width")
        media_info["height"] = pinfo.get("height")

    # Register output cleanly in run_state.json (under lock; NEVER changes phase or spends credits)
    registered_as: dict[str, Any] = {"registered": False}
    if before_register:before_register()
    if run_id:
        with _run_state_lock(run_id):
            live = load_run_state(run_id)
            if before_register:before_register()
            if target == "post_output":
                entry = {
                    "preset_id": f"custom_script:{script_id}",
                    "preset_name": clean_title,
                    "source_type": "custom_script",
                    "audit_refs": ctx_data.get("audit_refs", []),
                    "script_id": script_id,
                    "script_path": str(script_file.resolve()),
                    "output_video": str(out_path.resolve()),
                    "contact_sheet": str(contact_sheet_path.resolve()) if contact_sheet_path else None,
                    "width": media_info.get("width"),
                    "height": media_info.get("height"),
                    "duration_sec": media_info.get("duration_sec"),
                    "created_at": _now_iso(),
                }
                live.setdefault("post_outputs", []).append(entry)
                _recompute_summary(live)
                save_run_state(live)
                registered_as = {
                    "registered": True,
                    "target": "post_output",
                    "post_output_index": len(live["post_outputs"]),
                }
            elif target == "shot_take" and target_shot_id:
                sh = next((s for s in live.get("video_shots") or [] if s.get("shot_id") == target_shot_id), None)
                if sh is not None:
                    takes = list(sh.get("takes") or [])
                    prev_local = sh.get("generated_local_path")
                    was_reuse_clean = sh.get("shot_state") == "reuse_clean"
                    src_local = sh.get("source_clip_local")
                    if not takes and prev_local and Path(str(prev_local)).exists() and Path(str(prev_local)).resolve() != out_path.resolve():
                        takes.append(
                            {
                                "take_id": f"{target_shot_id}_v1",
                                "version": 1,
                                "local_path": str(Path(str(prev_local)).resolve()),
                                "result_url": sh.get("result_url"),
                                "model": sh.get("model_used"),
                                "route_used": sh.get("route_used"),
                                "task_id": sh.get("task_id"),
                                "duration_actual_sec": sh.get("duration_actual_sec") or sh.get("duration_sec"),
                                "created_at": sh.get("updated_at") or live.get("updated_at") or _now_iso(),
                            }
                        )
                    elif not takes and was_reuse_clean and src_local and Path(str(src_local)).exists() and Path(str(src_local)).resolve() != out_path.resolve():
                        # Preserve original clean template clip as v1 so select_take can revert cleanly!
                        takes.append(
                            {
                                "take_id": f"{target_shot_id}_v1",
                                "version": 1,
                                "local_path": str(Path(str(src_local)).resolve()),
                                "result_url": None,
                                "model": "original_source",
                                "route_used": "reuse_clean_source",
                                "is_original_source": True,
                                "task_id": None,
                                "duration_actual_sec": sh.get("duration_sec"),
                                "created_at": live.get("created_at") or _now_iso(),
                            }
                        )
                    ver_num = max(target_shot_ver or 1, _next_shot_take_version(takes))
                    take_entry = {
                        "take_id": f"{target_shot_id}_v{ver_num}",
                        "version": ver_num,
                        "local_path": str(out_path.resolve()),
                        "result_url": None,
                        "model": "custom_script",
                        "route_used": "custom_edit_script",
                        "task_id": None,
                        "duration_actual_sec": media_info.get("duration_sec"),
                        "script_id": script_id,
                        "script_path": str(script_file.resolve()),
                        "note": clean_title,
                        "created_at": _now_iso(),
                    }
                    takes.append(take_entry)
                    sh["takes"] = takes
                    sh.pop("latest_qc_report", None)
                    sh["active_take_index"] = len(takes) - 1
                    sh["generated_local_path"] = str(out_path.resolve())
                    sh["duration_actual_sec"] = media_info.get("duration_sec")
                    sh["status"] = "completed"
                    sh["model_used"] = "custom_script"
                    sh["route_used"] = "custom_edit_script"
                    if was_reuse_clean:
                        sh["shot_state"] = "generate"
                        _ensure_shot_routes_for_generate(sh, live, load_adapter_policy())
                    _recompute_summary(live)
                    save_run_state(live)
                    registered_as = {
                        "registered": True,
                        "target": "shot_take",
                        "shot_id": target_shot_id,
                        "take_id": take_entry["take_id"],
                        "version": ver_num,
                        "active_take_index": sh["active_take_index"],
                    }
            elif target == "artifact":
                art_entry = {
                    "artifact_id": script_id,
                    "title": clean_title,
                    "kind": media_kind,
                    "local_path": str(out_path.resolve()),
                    "contact_sheet": str(contact_sheet_path.resolve()) if contact_sheet_path else None,
                    "script_path": str(script_file.resolve()),
                    "width": media_info.get("width"),
                    "height": media_info.get("height"),
                    "duration_sec": media_info.get("duration_sec"),
                    "created_at": _now_iso(),
                }
                live.setdefault("custom_edit_artifacts", []).append(art_entry)
                save_run_state(live)
                registered_as = {
                    "registered": True,
                    "target": "artifact",
                    "artifact_id": script_id,
                }

    report = {
        "ok": True,
        "action": "run",
        "script_id": script_id,
        "run_id": run_id,
        "title": clean_title,
        "language": lang,
        "output_target": target,
        "target_shot_id": target_shot_id,
        "media_kind": media_kind,
        "output_path": str(out_path.resolve()),
        "output_video": str(out_path.resolve()) if media_kind == "video" else None,
        "contact_sheet": str(contact_sheet_path.resolve()) if contact_sheet_path else None,
        "script_path": str(script_file.resolve()),
        "log_path": str(log_path.resolve()),
        "elapsed_sec": elapsed_sec,
        **media_info,
        "registration": registered_as,
        **delivery,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }
    meta_path = scripts_dir / f"{script_id}.meta.json"
    if meta_path.is_symlink():
        meta_path.unlink(missing_ok=True)
    meta_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _emit_progress("edit_script_done", f"自定义剪辑脚本「{clean_title}」执行完成（耗时 {elapsed_sec}s）", script_id=script_id)
    return report
