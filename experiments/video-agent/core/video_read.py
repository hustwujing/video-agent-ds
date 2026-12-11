"""Review video with the configured VLM; check audio separately with FFmpeg."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from shared import telemetry as obs
from shared.errors import Failure, OperationError,from_exception
from shared.vision import complete as vision_complete
from shared.runtime_config import value as configured

from .media_ops import probe_media
from .orchestrator import _BINDING_HEADER, _active_take, _now_iso, audit_ref_sources, _run_state_lock, load_run_state, run_dir_of, save_run_state
from .uploads import get_upload

VIDEO_MODEL=os.getenv("XIAOBAI_VIDEO_REVIEW_MODEL",os.getenv("XIAOBAI_VISION_MODEL","qwen3.8-flash"))
VIDEO_ENGINE = f"bilibili-gateway/{VIDEO_MODEL}"
MAX_INLINE_VIDEO_BYTES = 12 * 1024 * 1024
GATEWAY_ENDPOINT=os.getenv("XIAOBAI_VIDEO_REVIEW_ENDPOINT","https://"+os.getenv("XIAOBAI_VISION_HOST","llmapi.bilibili.co")+"/v1/chat/completions")

ModelInvoker = Callable[[dict[str, Any]], dict[str, Any]]


def _run_ffmpeg_capture(args: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise OperationError(Failure("video_probe_timeout", "视频验收时读取媒体超时", "video_probe",
                                     "缩短视频或使用排查编号检查原文件")) from error


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "0"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 2) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 2)
    except ValueError:
        return 0.0


def run_tech_audit(video_path: Path, target_duration_sec: float | None = None, expect_audio: bool | None = None) -> dict[str, Any]:
    """Layer 0 deterministic FFmpeg/FFprobe video + audio technical health checks."""
    if not video_path.exists():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    p = _run_ffmpeg_capture(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,sample_rate,channels",
            "-of",
            "json",
            str(video_path),
        ],
        timeout=20.0,
    )
    if p.returncode != 0:
        obs.capture("video.probe", "output", {"stderr": p.stderr[-400:]})
        raise OperationError(Failure("video_probe_failed", "视频验收无法解析文件或编码", "video_probe",
                                     "检查原文件是否可播放，或转成 MP4 后重试"))
    raw = json.loads(p.stdout or "{}")
    streams = raw.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = raw.get("format", {}) or {}

    dur = round(float(fmt.get("duration") or 0.0), 3)
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    fps = _parse_fps(v_stream.get("avg_frame_rate")) or _parse_fps(v_stream.get("r_frame_rate"))
    size_bytes = int(fmt.get("size") or video_path.stat().st_size)
    has_audio = a_stream is not None

    # 1. Audio loudness check (detect silent/clipped tracks)
    mean_vol: float | None = None
    max_vol: float | None = None
    is_silent = False
    is_clipped = False
    if has_audio:
        ap = _run_ffmpeg_capture(
            ["ffmpeg", "-v", "info", "-i", str(video_path), "-af", "volumedetect", "-vn", "-f", "null", "-"],
            timeout=30.0,
        )
        m_mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", ap.stderr)
        m_max = re.search(r"max_volume:\s*([-\d.]+)\s*dB", ap.stderr)
        if m_mean:
            mean_vol = round(float(m_mean.group(1)), 1)
        if m_max:
            max_vol = round(float(m_max.group(1)), 1)
        if mean_vol is not None and mean_vol <= -55.0:
            is_silent = True
        if max_vol is not None and max_vol >= -0.1:
            is_clipped = True

    # 2. Black & freeze detection (fast single pass on video stream)
    black_segments: list[dict[str, float]] = []
    freeze_segments: list[dict[str, float]] = []
    vp = _run_ffmpeg_capture(
        [
            "ffmpeg",
            "-v",
            "info",
            "-i",
            str(video_path),
            "-vf",
            "blackdetect=d=0.35:pix_th=0.10,freezedetect=n=-60dB:d=0.8",
            "-an",
            "-f",
            "null",
            "-",
        ],
        timeout=45.0,
    )
    for m in re.finditer(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)", vp.stderr):
        black_segments.append(
            {
                "start_sec": round(float(m.group(1)), 2),
                "end_sec": round(float(m.group(2)), 2),
                "duration_sec": round(float(m.group(3)), 2),
            }
        )
    cur_f_start: float | None = None
    for line in vp.stderr.splitlines():
        ms = re.search(r"freeze_start:\s*([\d.]+)", line)
        if ms:
            cur_f_start = float(ms.group(1))
        me = re.search(r"freeze_end:\s*([\d.]+)", line)
        md = re.search(r"freeze_duration:\s*([\d.]+)", line)
        if me and md and cur_f_start is not None:
            freeze_segments.append(
                {
                    "start_sec": round(cur_f_start, 2),
                    "end_sec": round(float(me.group(1)), 2),
                    "duration_sec": round(float(md.group(1)), 2),
                }
            )
            cur_f_start = None
    if cur_f_start is not None and dur > cur_f_start + 0.8:
        freeze_segments.append(
            {
                "start_sec": round(cur_f_start, 2),
                "end_sec": round(dur, 2),
                "duration_sec": round(dur - cur_f_start, 2),
            }
        )

    warnings: list[str] = []
    blockers: list[str] = []
    if dur <= 0.2 or width <= 0 or height <= 0:
        blockers.append("视频流损坏或时长/分辨率异常")
    dur_delta: float | None = None
    if target_duration_sec is not None and target_duration_sec > 0:
        dur_delta = round(dur - float(target_duration_sec), 2)
        if abs(dur_delta) > max(2.0, float(target_duration_sec) * 0.45):
            warnings.append(f"实际时长 {dur:.2f}s 与目标 {target_duration_sec:.2f}s 偏差较大 ({dur_delta:+.2f}s)")
    if expect_audio is True:
        if not has_audio:
            blockers.append("预期包含配音/音轨，但成片缺少音频流")
        elif is_silent:
            blockers.append(f"预期包含配音，但音频轨近似全静音（平均响度 {mean_vol} dB）")
    if is_clipped:
        warnings.append(f"音轨峰值接近削波爆音（max={max_vol} dB）")
    if black_segments:
        total_black = round(sum(b["duration_sec"] for b in black_segments), 2)
        if total_black >= 0.8:
            blockers.append(f"检测到明显黑屏段（累计 {total_black}s）")
        else:
            warnings.append(f"检测到短暂黑帧（累计 {total_black}s）")
    if freeze_segments:
        longest_freeze = max(f["duration_sec"] for f in freeze_segments)
        if longest_freeze >= 1.5:
            blockers.append(f"检测到画面长时间定格冻结（最长 {longest_freeze}s）")
        else:
            warnings.append(f"检测到轻微画面停滞（最长 {longest_freeze}s）")

    return {
        "duration_sec": dur,
        "target_duration_sec": round(float(target_duration_sec), 2) if target_duration_sec is not None else None,
        "duration_delta_sec": dur_delta,
        "width": width,
        "height": height,
        "fps": fps,
        "file_size_bytes": size_bytes,
        "video_codec": v_stream.get("codec_name"),
        "has_audio": has_audio,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "mean_volume_db": mean_vol,
        "max_volume_db": max_vol,
        "is_silent_audio": is_silent,
        "is_clipped_audio": is_clipped,
        "black_segments": black_segments,
        "freeze_segments": freeze_segments,
        "blockers": blockers,
        "warnings": warnings,
    }


def _build_hd_keyframe_grid(video_path: Path, out_jpg: Path, max_frames: int = 9) -> dict[str, Any]:
    """Generate a high-resolution (640x360/tile) multi-frame temporal contact sheet for fallback visual review."""
    info = probe_media(video_path)
    dur = max(0.3, float(info.get("duration_sec") or 0.3))
    n_frames = max(3, min(max_frames, int(round(dur)) + 1))
    cols = 3
    rows = (n_frames + cols - 1) // cols
    out_jpg.parent.mkdir(parents=True, exist_ok=True)

    timestamps = [
        round(max(0.05, min(dur - 0.05, dur * (i + 0.5) / n_frames)), 2)
        for i in range(n_frames)
    ]
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        tiles: list[Path] = []
        sampled_times = []
        for idx, ts in enumerate(timestamps):
            fp = tdir / f"f_{idx:02d}.jpg"
            r = _run_ffmpeg_capture(
                [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2:color=black",
                    "-q:v",
                    "3",
                    str(fp),
                ],
                timeout=30.0,
            )
            if r.returncode == 0 and fp.exists():
                tiles.append(fp)
                sampled_times.append(ts)
        if not tiles:
            raise RuntimeError("Failed to extract keyframes for fallback inspection")
        # Pad final row with black tile if needed
        while len(tiles) < rows * cols:
            pad_fp = tdir / f"pad_{len(tiles)}.jpg"
            _run_ffmpeg_capture(
                ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=640x360", "-frames:v", "1", str(pad_fp)],
                timeout=15.0,
            )
            tiles.append(pad_fp)
        cmd = ["ffmpeg", "-y"]
        for t in tiles:
            cmd += ["-i", str(t)]
        row_exprs = []
        for r_i in range(rows):
            ins = "".join(f"[{r_i * cols + c_i}:v]" for c_i in range(cols))
            row_exprs.append(f"{ins}hstack=inputs={cols}[r{r_i}]")
        if rows == 1:
            fc = row_exprs[0].replace("[r0]", "[vout]")
        else:
            v_ins = "".join(f"[r{r_i}]" for r_i in range(rows))
            fc = ";".join(row_exprs) + f";{v_ins}vstack=inputs={rows}[vout]"
        cmd += ["-filter_complex", fc, "-map", "[vout]", "-q:v", "3", str(out_jpg)]
        r_grid = _run_ffmpeg_capture(cmd, timeout=45.0)
        if r_grid.returncode != 0:
            raise RuntimeError(f"Failed to build keyframe grid: {r_grid.stderr[-300:]}")
    return {
        "grid_path": str(out_jpg.resolve()),
        "frame_count": len(sampled_times),
        "timestamps_sec": sampled_times,
    }


def _strip_json_fence(raw: str) -> str:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def _parse_json_lenient(raw: str) -> dict[str, Any]:
    cleaned = _strip_json_fence(raw)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Attempt extracting outermost JSON object
    s = cleaned.find("{")
    e = cleaned.rfind("}")
    if s >= 0 and e > s:
        try:
            parsed = json.loads(cleaned[s : e + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {"verdict": "warn", "summary": cleaned[:400], "raw_text": cleaned[:2000]}


def _build_audit_prompt(mode: str, context: dict[str, Any], tech: dict[str, Any], focus: str | None) -> str:
    mode_desc = {
        "qc_audit": "对照镜头要求和参考图验收视频画面。",
        "understand": "按时间顺序描述视频画面和可见的视觉变化。",
        "compare": "将视频画面中的人物和场景与参考素材对照。",
    }.get(mode, "描述视频画面。")
    mode_desc += " 音轨仅做 FFmpeg 技术检查。台词内容和口型与声音的同步情况标为未听验，请勿从画面或剧本推断。"

    ctx_lines = []
    if context.get("title"):
        ctx_lines.append(f"- 镜头/视频标题：{context['title']}")
    if context.get("expected_visual"):
        ctx_lines.append(f"- 预期画面与动作：{context['expected_visual']}")
    if context.get("expected_dialogue"):
        ctx_lines.append(f"- 预期台词：{context['expected_dialogue']}")
    if context.get("speakers"):
        ctx_lines.append(f"- 预期说话人：{', '.join(context['speakers'])}")
    if context.get("expect_audio") is not None:
        ctx_lines.append(f"- 是否预期含角色开口配音：{'是' if context['expect_audio'] else '否（纯视觉/后期贴音乐）'}")
    if context.get("ref_labels"):
        ctx_lines.append(f"- 附带参考图对照（按顺序）：{'; '.join(context['ref_labels'])}")
        if mode == "qc_audit":
            ctx_lines.append("- 群像按本镜出场安排核对人数、前后排身份与重复人物，并检查群演和场景画风。")
    if focus:
        ctx_lines.append(f"- 本次专项检查重点：{focus}")

    ctx_lines.append(
        f"- FFmpeg 技术体检摘要：时长={tech['duration_sec']}s"
        + (f"（目标 {tech['target_duration_sec']}s）" if tech.get("target_duration_sec") else "")
        + f"，分辨率={tech['width']}x{tech['height']}@{tech['fps']}fps，"
        + f"含音轨={tech['has_audio']}"
        + (f"，平均响度={tech['mean_volume_db']}dB" if tech.get("mean_volume_db") is not None else "")
        + (f"，技术阻断告警={tech['blockers']}" if tech.get("blockers") else "")
    )

    schema_hint = """
请严格只输出合法 JSON（不要 Markdown 代码块外的多余文字），结构如下：
{
  "verdict": "pass" | "warn" | "fail",
  "summary": "一句简洁直观的中文总结（<=60字）",
  "overall_description": "对整段视频画面、画风与运镜的客观描述",
  "visual_consistency": {
    "score": 1到10整数,
    "character_match": "角色五官/发型/服饰/头身比是否与参考图一致",
    "style_match": "画风与光影是否统一",
    "text_or_watermark_glitches": "是否出现乱码文字、多余字幕或水印（无则写 无）"
  },
  "motion_and_camera": {
    "score": 1到10整数,
    "camera_movement": "实际看到的运镜方式",
    "continuity": "动作是否自然连贯，有无闪烁/穿模/多手多脚/画面崩坏/定格"
  },
  "audio_and_lipsync": {
    "has_speech": null,
    "heard_transcript": "",
    "matches_expected_dialogue": null,
    "lipsync_quality": "未听验台词及口型同步"
  },
  "timeline_notes": [
    {"time_range": "0.0s-2.5s", "visual": "该时段画面与动作", "audio": "未听验"}
  ],
  "issues": [
    {"time_range": "2.0s-3.5s", "category": "visual|motion|audio|lipsync|text|tech", "severity": "blocker|warn", "description": "具体缺陷描述"}
  ],
  "repair_suggestion": "如果 verdict 不是 pass，给出可直接用于返修重拍的一句精准修改建议；通过则写 空字符串"
}
判定标准：
- 若出现角色严重串脸/崩坏、明显乱码文字/水印、物理穿模/闪烁、或 FFmpeg 检出预期有声却缺失音轨，verdict 必须为 "fail"；
- 若整体可用但有轻微瑕疵，verdict 为 "warn"；
- 画面、动作、音画均达标则为 "pass"。
""".strip()

    return f"{mode_desc}\n\n## 待核验上下文\n" + "\n".join(ctx_lines) + "\n\n" + schema_hint


def _prepare_audit_images(sources: list[tuple[str, str]], directory: Path,
                          errors: list[str]) -> list[tuple[str, Path]]:
    images = []
    # A group shot needs every cast member plus its stage. Bound by bytes as
    # well as count so a full-film audit cannot exhaust the inline payload.
    remaining = 12 * 1024 * 1024
    deadline = time.monotonic() + 30
    for i, (label, source) in enumerate(sources):
        limit = min(4 * 1024 * 1024, remaining)
        if len(images) >= 16 or limit <= 0:
            errors.append(f"参考图未附带（请求容量）：{label}")
            continue
        try:
            if source.startswith("https://"):
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError("下载超时")
                path = directory / f"ref_{i}"
                with urllib.request.urlopen(source, timeout=min(6, timeout)) as resp, path.open("wb") as output:
                    while chunk := resp.read(128 * 1024):
                        if output.tell() + len(chunk) > 32 * 1024 * 1024 or time.monotonic() > deadline:
                            raise ValueError("下载超出大小或时间限制")
                        output.write(chunk)
                with path.open("rb") as stream:
                    header = stream.read(12)
                if header.startswith(b"\x89PNG\r\n\x1a\n"):
                    ext = ".png"
                elif header.startswith(b"\xff\xd8\xff"):
                    ext = ".jpg"
                elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
                    ext = ".webp"
                else:
                    raise ValueError("无法识别图片格式")
                path = path.rename(path.with_suffix(ext))
            else:
                path = Path(source)
            size = path.stat().st_size
            if size > min(limit, 1024 * 1024):
                preview = directory / f"preview_{i}.jpg"
                subprocess.run([
                    "ffmpeg", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", str(path),
                    "-frames:v", "1", "-vf", "scale=1280:1280:force_original_aspect_ratio=decrease",
                    "-q:v", "3", "-y", str(preview),
                ], check=True, timeout=10, capture_output=True)
                path = preview
                size = path.stat().st_size
            if not 0 < size <= limit:
                raise ValueError("图片为空或超出图片大小限制")
            remaining -= size
            images.append((label, path))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            errors.append(f"参考图未附带：{label}（{exc}）")
    return images


def _inline_image(path: Path) -> dict[str, str]:
    mime = {".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
    return {"mime_type": mime, "data": base64.b64encode(path.read_bytes()).decode("ascii")}


def _inline_video_url(video: Path, work: Path, duration_sec: float) -> str:
    if video.suffix.lower() != ".mp4" or video.stat().st_size > MAX_INLINE_VIDEO_BYTES:
        target = work / "review.mp4"
        # Leave space for audio and container overhead while retaining the full timeline.
        bitrate = max(32, min(1500, int(MAX_INLINE_VIDEO_BYTES * 0.8 * 8 / max(1, duration_sec) / 1000) - 64))
        subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(video), "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", "fps=12,scale='min(854,iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-b:v", f"{bitrate}k", "-c:a", "aac", "-b:a", "64k",
            "-movflags", "+faststart", "-y", str(target),
        ], check=True, timeout=120, capture_output=True)
        video = target
    if not 0 < video.stat().st_size <= MAX_INLINE_VIDEO_BYTES:
        raise ValueError("完整视频超出网关内联请求大小")
    return "data:video/mp4;base64," + base64.b64encode(video.read_bytes()).decode("ascii")


def _call_video_understand(video_url: str, prompt: str, ref_images: list[tuple[str, Path]]) -> dict[str, Any]:
    content = [{"type": "text", "text": prompt}]
    for label, path in ref_images:
        img = _inline_image(path)
        url = f"data:{img['mime_type']};base64,{img['data']}"
        content.extend([{"type": "text", "text": label}, {"type": "image_url", "image_url": {"url": url}}])
    content.append({"type": "video_url", "video_url": {"url": video_url}})
    reported=None
    def report(stage,**details):
        nonlocal reported
        job_id=os.getenv('XIAOBAI_MEDIA_JOB_ID');lease=os.getenv('XIAOBAI_MEDIA_JOB_LEASE')
        if not job_id or not lease:return
        phase='video_preparing' if stage in {'preparing','connecting','uploading'} else 'video_reviewing' if stage in {'responding','reviewing','completed'} else 'video_inference' if stage=='inference' else 'video_analyzing'
        if reported==phase:return
        reported=phase
        from shared import media
        labels={'video_preparing':'正在准备视频画面检查','video_analyzing':'正在查看视频内容和细节','video_inference':'推理中，正在分析视频画面','video_reviewing':'正在整理视频检查结果'}
        media.progress({'id':job_id,'lease':lease},phase,message=labels[phase])
    answer=vision_complete([{'role':'user','content':content}],model=VIDEO_MODEL,
                           max_tokens=configured('VIDEO_REVIEW_MAX_OUTPUT_TOKENS'),timeout=configured('VIDEO_REVIEW_TIMEOUT_SECONDS'),
                           progress=report,endpoint=GATEWAY_ENDPOINT)
    return _parse_json_lenient(answer)


def _resolve_video_target(
    run_id: str | None,
    source: str,
    source_kind: str = "auto",
) -> tuple[Path, dict[str, Any]]:
    """Resolve shot_id / post_output / upload:<id> / local path into (Path, audit_context)."""
    src_s = (source or "").strip()
    state: dict[str, Any] | None = None
    if run_id:
        try:
            state = load_run_state(run_id)
        except FileNotFoundError:
            state = None

    ctx: dict[str, Any] = {
        "run_id": run_id,
        "source": src_s,
        "target_kind": "file",
        "shot_id": None,
        "title": "",
        "expected_visual": "",
        "expected_dialogue": "",
        "speakers": [],
        "expect_audio": None,
        "target_duration_sec": None,
        "remote_url": None,
        "ref_images": [],  # list of (label, Path)
    }

    # 1. Post-assembled output
    if state and src_s in ("post", "post_output", "final", "latest_post"):
        outs = state.get("post_outputs") or []
        if not outs:
            raise FileNotFoundError(f"Run '{run_id}' has no post_assemble output video yet")
        latest = outs[-1]
        lp = Path(str(latest.get("output_video") or ""))
        if not lp.exists():
            raise FileNotFoundError(f"Post output video missing on disk: {lp}")
        ctx["target_kind"] = "post_output"
        ctx["title"] = f"{state.get('blueprint_title', '')} · 成片 ({latest.get('preset_name') or latest.get('preset_id')})"
        ctx["target_duration_sec"] = latest.get("duration_sec")
        ctx["expect_audio"] = True
        if "audit_refs" in latest:
            ctx["ref_images"] = latest["audit_refs"]
        else:
            ctx["ref_images"] = audit_ref_sources([s for s in state.get("video_shots", []) if s.get("shot_state") == "generate"])
        return lp, ctx

    # 2. Shot in active run
    if state:
        shot = next((s for s in state.get("video_shots", []) if s.get("shot_id") == src_s), None)
        if shot is not None:
            cand_keys = (
                ("source_clip_local",)
                if source_kind == "source"
                else ("generated_local_path", "source_clip_local")
            )
            chosen: Path | None = None
            chosen_key: str | None = None
            for k in cand_keys:
                lp_raw = shot.get(k)
                if lp_raw and Path(str(lp_raw)).exists():
                    chosen = Path(str(lp_raw))
                    chosen_key = k
                    break
            if chosen is None:
                raise FileNotFoundError(f"Shot '{src_s}' has no local video file yet (source_kind={source_kind})")

            ctx["target_kind"] = "shot_source" if chosen_key == "source_clip_local" else "shot_generated"
            ctx["shot_id"] = shot["shot_id"]
            ctx["title"] = shot.get("title") or shot["shot_id"]
            ctx["target_duration_sec"] = shot.get("duration_sec")
            ctx["remote_url"] = shot.get("result_url") if chosen_key == "generated_local_path" else shot.get("uploaded_clip_url")
            ctx["speakers"] = list(shot.get("speakers") or [])
            sound_param = ((shot.get("adapter_routes") or {}).get("primary") or {}).get("params", {}).get("sound")
            ctx["expect_audio"] = bool(sound_param) if chosen_key == "generated_local_path" else None

            # Expected dialogue & visual from structured fields or subtitles/prompt
            sub = next((x for x in (state.get("subtitles") or []) if x.get("shot_id") == shot["shot_id"] and x.get("text")), None)
            ctx["expected_dialogue"] = str(shot.get("dialogue_text") or (sub.get("text") if sub else "") or "").strip()
            expected = _active_take(shot).get("prompt") or shot.get("visual_summary") or shot.get("prompt") or ""
            ctx["expected_visual"] = _BINDING_HEADER.sub("", expected).strip()[:900]

            ctx["ref_images"] = audit_ref_sources([shot])
            if "ref_images" not in _active_take(shot) and not shot.get("ref_images"):
                # Old runs without per-shot bindings stored only the cast lock.
                refs = [{"owner_name": c.get("canonical_name"), "local_path": c.get("selected_view_local"),
                         "uploaded_url": c.get("selected_view_url")} for c in state.get("bound_characters", [])]
                ctx["ref_images"] = audit_ref_sources([{"ref_images": refs}])
            return chosen, ctx

    # 3. User uploaded video
    if src_s.startswith("upload:"):
        uid = src_s.removeprefix("upload:").strip()
        u = get_upload(uid)
        lp = Path(str(u.get("local_path") or ""))
        if not lp.exists():
            raise FileNotFoundError(f"Uploaded video not found on disk: {uid}")
        ctx["target_kind"] = "upload"
        ctx["title"] = u.get("filename") or uid
        return lp, ctx

    # 4. Direct local file path
    p = Path(src_s)
    if p.exists() and p.is_file():
        ctx["title"] = p.name
        return p.resolve(), ctx

    raise FileNotFoundError(f"Could not resolve video source for video_read: {source}")


def read_video(
    source: str,
    run_id: str | None = None,
    mode: str = "qc_audit",
    focus: str | None = None,
    include_refs: bool = True,
    source_kind: str = "auto",
    provider: str = "auto",
    offline_fallback: bool = False,
    invoker: ModelInvoker | None = None,
) -> dict[str, Any]:
    """Inspect a video end-to-end with L0 FFmpeg technical audit + L1 multimodal video+audio analysis."""
    if provider not in ("auto", "", VIDEO_MODEL, VIDEO_ENGINE):
        raise ValueError(f"VideoRead 仅支持 {VIDEO_ENGINE}")
    t0 = time.time()
    video_path, ctx = _resolve_video_target(run_id=run_id, source=source, source_kind=source_kind)
    tech = run_tech_audit(
        video_path,
        target_duration_sec=ctx.get("target_duration_sec"),
        expect_audio=ctx.get("expect_audio"),
    )

    sources = ctx["ref_images"] if include_refs else []

    analysis: dict[str, Any] | None = None
    engine_used = "fallback_keyframes"
    engine_errors: list[str] = []
    fallback_grid_path: str | None = None

    # Allow dependency injection for deterministic tests
    if invoker is not None:
        ctx["ref_labels"] = [label for label, _ in sources]
        analysis = invoker(
            {
                "video_path": str(video_path),
                "mode": mode,
                "prompt": _build_audit_prompt(mode, ctx, tech, focus),
                "tech_checks": tech,
                "ref_images": [source for _, source in sources],
            }
        )
        engine_used = "custom_invoker"
    elif not offline_fallback:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_images = _prepare_audit_images(sources, tdir, engine_errors)
            ctx["ref_labels"] = [label for label, _ in ref_images]
            prompt_text = _build_audit_prompt(mode, ctx, tech, focus)
            if engine_errors:
                prompt_text += "\n" + "\n".join(engine_errors) + "。请说明缺失对照的素材。"
            try:
                video_url = _inline_video_url(video_path, tdir, tech["duration_sec"])
                analysis = _call_video_understand(video_url,prompt_text,ref_images)
                engine_used = VIDEO_ENGINE
                analysis["audio_and_lipsync"] = {
                    "has_speech": None, "heard_transcript": "", "matches_expected_dialogue": None,
                    "lipsync_quality": "未听验台词及口型同步，仅检查音轨技术指标",
                }
                for note in analysis.get("timeline_notes") or []:
                    if isinstance(note, dict):
                        note["audio"] = "未听验"
            except Exception as exc:
                obs.event("vision.video_failed",vision_model=VIDEO_MODEL,error_type=type(exc).__name__,error_code=from_exception(exc).code)
                engine_errors.append(f"{VIDEO_ENGINE}: {exc}")

    # Fallback: high-res 1fps keyframe grid so vision-capable director can still inspect visually
    if analysis is None:
        rdir = run_dir_of(run_id) if run_id else video_path.parent
        grid_dir = rdir / "qc"
        safe_tag = re.sub(r"[^0-9A-Za-z_-]+", "_", ctx.get("shot_id") or video_path.stem)[:40]
        grid_dst = grid_dir / f"vread_{safe_tag}_{int(time.time())}.jpg"
        grid_meta = _build_hd_keyframe_grid(video_path, grid_dst, max_frames=9)
        fallback_grid_path = grid_meta["grid_path"]
        tech_verdict = "fail" if tech["blockers"] else ("warn" if tech["warnings"] else "warn")
        analysis = {
            "verdict": tech_verdict,
            "summary": (
                f"技术体检完成（{'存在阻断项' if tech['blockers'] else '已提取高清关键帧待看图复核'}）"
            ),
            "overall_description": (
                "当前明确使用离线检查，已完成 FFmpeg 技术体检并提取 1fps 高清关键帧序列供导演看图验收。"
                if offline_fallback else
                "外部视频理解请求未能完成，已自动回退为 FFmpeg 技术体检 + 1fps 高清关键帧序列供导演亲自看图验收。"
            ),
            "visual_consistency": {"score": None, "character_match": "待导演结合关键帧图复核", "style_match": "待复核", "text_or_watermark_glitches": "待复核"},
            "motion_and_camera": {"score": None, "camera_movement": "待复核", "continuity": "待复核"},
            "audio_and_lipsync": {
                "has_speech": None,
                "heard_transcript": "",
                "matches_expected_dialogue": None,
                "lipsync_quality": "音频轨正常有声" if (tech["has_audio"] and not tech["is_silent_audio"]) else "无音轨或静音",
            },
            "timeline_notes": [{"time_range": f"{ts}s", "visual": "见高清关键帧网格对应格子", "audio": "-"} for ts in grid_meta["timestamps_sec"]],
            "issues": [
                {"time_range": "full", "category": "tech", "severity": "blocker", "description": b}
                for b in tech["blockers"]
            ]
            + [
                {"time_range": "full", "category": "tech", "severity": "warn", "description": w}
                for w in tech["warnings"]
            ],
            "repair_suggestion": "；".join(tech["blockers"]) if tech["blockers"] else "",
        }
    else:
        # Merge deterministic L0 blockers into L1 verdict so silent/black/frozen defects are never missed
        issues = list(analysis.get("issues") or [])
        for b in tech["blockers"]:
            issues.append({"time_range": "full", "category": "tech", "severity": "blocker", "description": b})
        for w in tech["warnings"]:
            issues.append({"time_range": "full", "category": "tech", "severity": "warn", "description": w})
        analysis["issues"] = issues
        if tech["blockers"] and analysis.get("verdict") == "pass":
            analysis["verdict"] = "fail"
            analysis["summary"] = f"技术体检未通过：{tech['blockers'][0]}"
            if not analysis.get("repair_suggestion"):
                analysis["repair_suggestion"] = "；".join(tech["blockers"])

    verdict = str(analysis.get("verdict") or "warn").lower()
    if verdict not in ("pass", "warn", "fail"):
        verdict = "warn"

    report: dict[str, Any] = {
        "report_id": f"vqc_{time.time_ns()}_{re.sub(r'[^0-9A-Za-z_-]+', '_', ctx.get('shot_id') or video_path.stem)[:24]}",
        "created_at": _now_iso(),
        "run_id": run_id,
        "source": source,
        "target_kind": ctx["target_kind"],
        "shot_id": ctx["shot_id"],
        "title": ctx["title"],
        "video_path": str(video_path.resolve()),
        "mode": mode,
        "engine": engine_used,
        "elapsed_sec": round(time.time() - t0, 2),
        "verdict": verdict,
        "passed": verdict == "pass",
        "summary": str(analysis.get("summary") or ""),
        "overall_description": str(analysis.get("overall_description") or ""),
        "visual_consistency": analysis.get("visual_consistency") or {},
        "motion_and_camera": analysis.get("motion_and_camera") or {},
        "audio_and_lipsync": analysis.get("audio_and_lipsync") or {},
        "timeline_notes": analysis.get("timeline_notes") or [],
        "issues": analysis.get("issues") or [],
        "repair_suggestion": str(analysis.get("repair_suggestion") or ""),
        "tech_checks": tech,
        "fallback_grid_path": fallback_grid_path,
        "engine_errors": engine_errors,
    }

    if engine_used == VIDEO_ENGINE:
        report["audit_scope"] = "整段视频视觉验收与 FFmpeg 音轨技术检查，未听验台词及口型同步"

    # Persist into run_state under exclusive lock (incremental merge, never clobbers concurrent edits)
    if run_id:
        try:
            with _run_state_lock(run_id):
                live = load_run_state(run_id)
                reports = list(live.get("qc_reports") or [])
                reports.append(report)
                live["qc_reports"] = reports[-40:]
                if ctx["shot_id"]:
                    for sh in live.get("video_shots") or []:
                        if sh.get("shot_id") == ctx["shot_id"]:
                            summary = {
                                "video_path": report["video_path"],
                                "report_id": report["report_id"],
                                "created_at": report["created_at"],
                                "engine": report["engine"],
                                "verdict": report["verdict"],
                                "passed": report["passed"],
                                "summary": report["summary"],
                                "issues": report["issues"][:8],
                                "repair_suggestion": report["repair_suggestion"],
                                "audio_and_lipsync": report["audio_and_lipsync"],
                                "tech_checks": {
                                    "duration_sec": tech["duration_sec"],
                                    "width": tech["width"],
                                    "height": tech["height"],
                                    "has_audio": tech["has_audio"],
                                    "is_silent_audio": tech["is_silent_audio"],
                                    "blockers": tech["blockers"],
                                    "warnings": tech["warnings"],
                                },
                            }
                            for take in sh.get("takes") or []:
                                path = take.get("local_path")
                                if path and str(Path(path).resolve()) == report["video_path"]:
                                    take["qc_report"] = summary
                            active = sh.get("generated_local_path") or sh.get("source_clip_local")
                            if active and str(Path(active).resolve()) == report["video_path"]:
                                sh["latest_qc_report"] = summary
                            break
                live["updated_at"] = _now_iso()
                save_run_state(live)
        except FileNotFoundError:
            pass

    return report
