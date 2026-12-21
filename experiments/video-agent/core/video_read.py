"""Distributed video review through Xiaobai's bounded shared vision gateway."""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import functools
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from shared import telemetry as obs
from shared.errors import Failure,OperationError,safe_reason
from shared.runtime_config import value as configured
from shared.vision import complete as vision_complete

from .loader import LIBRARY_ROOT, TEMPLATES_ROOT,allowed_local_media_path
from .media_ops import probe_media, sha256_file
from .orchestrator import RUNS_ROOT, _BINDING_HEADER, _active_take, _now_iso, audit_ref_sources, _run_state_lock, load_run_state, run_dir_of, save_run_state
from .uploads import get_upload
from .shot_compiler import build_qc_rubric

VIDEO_MODEL=os.getenv("XIAOBAI_VIDEO_REVIEW_MODEL",os.getenv("XIAOBAI_VISION_MODEL","qwen3.8-flash"))
VIDEO_ENGINE = f"bilibili-gateway/{VIDEO_MODEL}"
DECISION_MODEL = "gemini-decision-1"
DECISION_ENGINE = f"google/{DECISION_MODEL}"
MAX_INLINE_VIDEO_BYTES = 12 * 1024 * 1024
GATEWAY_ENDPOINT=os.getenv("XIAOBAI_VIDEO_REVIEW_ENDPOINT","https://"+os.getenv("XIAOBAI_VISION_HOST","llmapi.bilibili.co")+"/v1/chat/completions")

ModelInvoker = Callable[[dict[str, Any]], dict[str, Any]]


def _run_ffmpeg_capture(args: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    from shared import process
    from shared.runtime_config import value
    try:
        result = process.run_child(args, timeout=timeout, output_limit=value('CLI_MAX_OUTPUT_BYTES'))
        return subprocess.CompletedProcess(args, result.returncode, result.stdout.decode(errors='replace'),
                                           result.stderr.decode(errors='replace'))
    except subprocess.TimeoutExpired as error:
        raise OperationError(Failure('video_probe_timeout','视频验收时读取媒体超时','video_probe','缩短视频或使用排查编号检查原文件')) from error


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

    before = video_path.stat()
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
        obs.capture('video.probe','output',{'stderr':p.stderr[-400:]})
        raise OperationError(Failure('video_probe_failed','视频验收无法解析文件或编码','video_probe','检查原文件是否可播放，或转成 MP4 后重试'))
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
    warnings: list[str] = []
    blockers: list[str] = []
    video_cmd = [
        "ffmpeg", "-v", "info", "-threads", "1", "-filter_threads", "1", "-i", str(video_path),
        "-vf", "blackdetect=d=0.35:pix_th=0.10,freezedetect=n=-60dB:d=0.8",
        "-an", "-f", "null", "-",
    ]
    if has_audio:
        audio_cmd = ["ffmpeg", "-v", "info", "-threads", "1", "-filter_threads", "1", "-i", str(video_path), "-af", "volumedetect", "-vn", "-f", "null", "-"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            audio_pass = pool.submit(_run_ffmpeg_capture, audio_cmd, timeout=30.0)
            video_pass = pool.submit(_run_ffmpeg_capture, video_cmd, timeout=45.0)
            ap = audio_pass.result()
            vp = video_pass.result()
        if ap.returncode != 0:
            warnings.append(f"音频技术体检执行异常（ffmpeg exit={ap.returncode}）")
        else:
            sample_counts = [int(x) for x in re.findall(r"n_samples:\s*(\d+)", ap.stderr)]
            m_mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", ap.stderr)
            m_max = re.search(r"max_volume:\s*([-\d.]+)\s*dB", ap.stderr)
            if m_mean:
                mean_vol = round(float(m_mean.group(1)), 1)
            if m_max:
                max_vol = round(float(m_max.group(1)), 1)
            if mean_vol is not None and mean_vol <= -55.0:
                is_silent = True
            elif mean_vol is None and sample_counts and max(sample_counts) == 0:
                is_silent = True
            if max_vol is not None and max_vol >= -0.1:
                is_clipped = True
    else:
        vp = _run_ffmpeg_capture(video_cmd, timeout=45.0)

    # 2. Black & freeze detection (fast single pass on video stream)
    black_segments: list[dict[str, float]] = []
    freeze_segments: list[dict[str, float]] = []
    if vp.returncode != 0:
        warnings.append(f"视频黑帧/冻结检测执行异常（ffmpeg exit={vp.returncode}）")
    else:
        for m in re.finditer(r"black_start:(-?[\d.]+)\s+black_end:(-?[\d.]+)\s+black_duration:(-?[\d.]+)", vp.stderr):
            black_segments.append(
                {
                    "start_sec": round(max(0.0, float(m.group(1))), 2),
                    "end_sec": round(max(0.0, float(m.group(2))), 2),
                    "duration_sec": round(max(0.0, float(m.group(3))), 2),
                }
            )
        # FFmpeg emits freeze_start, freeze_duration, and freeze_end across separate stderr lines
        cur_f_start: float | None = None
        cur_f_dur: float | None = None
        for line in vp.stderr.splitlines():
            ms = re.search(r"freeze_start:\s*(-?[\d.]+)", line)
            if ms:
                cur_f_start = max(0.0, float(ms.group(1)))
                cur_f_dur = None
            md = re.search(r"freeze_duration:\s*(-?[\d.]+)", line)
            if md:
                cur_f_dur = max(0.0, float(md.group(1)))
            me = re.search(r"freeze_end:\s*(-?[\d.]+)", line)
            if me and cur_f_start is not None:
                f_end = max(cur_f_start, float(me.group(1)))
                f_dur = cur_f_dur if cur_f_dur is not None else max(0.0, f_end - cur_f_start)
                freeze_segments.append(
                    {
                        "start_sec": round(cur_f_start, 2),
                        "end_sec": round(f_end, 2),
                        "duration_sec": round(f_dur, 2),
                    }
                )
                cur_f_start = None
                cur_f_dur = None
        if cur_f_start is not None and dur > cur_f_start + 0.8:
            freeze_segments.append(
                {
                    "start_sec": round(cur_f_start, 2),
                    "end_sec": round(dur, 2),
                    "duration_sec": round(dur - cur_f_start, 2),
                }
            )
    if dur <= 0.2 or width <= 0 or height <= 0:
        blockers.append("视频流损坏或时长/分辨率异常")
    dur_delta: float | None = None
    if target_duration_sec is not None and target_duration_sec > 0:
        dur_delta = round(dur - float(target_duration_sec), 2)
        if abs(dur_delta) > max(2.0, float(target_duration_sec) * 0.45):
            warnings.append(f"实际时长 {dur:.2f}s 与目标 {target_duration_sec:.2f}s 偏差较大 ({dur_delta:+.2f}s)")
    if expect_audio is True:
        if not has_audio:
            blockers.append("预期包含声音，但成片缺少音频流")
        elif is_silent:
            blockers.append(f"预期包含声音，但音频轨近似全静音（平均响度 {mean_vol} dB）")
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

    # The same Take can move to a different worker filesystem between QC and assembly.
    digest = None
    if has_audio and ap.returncode == 0 and vp.returncode == 0:
        from shared.runtime_config import value
        if before.st_size <= value("MAX_UPLOAD_BYTES"):
            digest = sha256_file(video_path)
    after = video_path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_ctime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_ctime_ns
    ):
        raise ValueError("技术检查期间视频文件发生变化，请重新核对原成片")
    return {
        "media_sha256": digest,
        "checks_complete": vp.returncode == 0 and (not has_audio or ap.returncode == 0),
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


def summarize_tech_audit(audit: dict[str, Any]) -> dict[str, Any]:
    """Keep only the L0 fields used by generation results and saved takes."""
    blockers = list(audit.get("blockers") or [])
    return {
        "tech_ok": False if blockers else True if audit.get('checks_complete') else None,
        "semantic_reviewed": False,
        "duration_sec": audit.get("duration_sec"),
        "width": audit.get("width"),
        "height": audit.get("height"),
        "fps": audit.get("fps"),
        "media_sha256": audit.get("media_sha256"),
        "file_size_bytes": audit.get("file_size_bytes"),
        "mean_volume_db": audit.get("mean_volume_db"),
        "max_volume_db": audit.get("max_volume_db"),
        "has_audio": audit.get("has_audio"),
        "is_silent_audio": audit.get("is_silent_audio"),
        "tech_blockers": blockers,
        "tech_warnings": list(audit.get("warnings") or []),
    }


def automatic_tech_check(video_path: Path, *, duration=None, expect_audio=None) -> dict[str, Any]:
    """Observe an existing output; incomplete checks never authorize regeneration."""
    try:
        return summarize_tech_audit(run_tech_audit(video_path, target_duration_sec=duration,
                                                  expect_audio=expect_audio))
    except Exception as error:
        import logging
        code = error.failure.code if isinstance(error, OperationError) else 'video_tech_check_unavailable'
        try:
            path_exists = Path(video_path).is_file()
        except OSError:
            path_exists = None
        obs.event('video.tech_check_failed', level=logging.ERROR, error_code=code,
                  error_phase=error.failure.phase if isinstance(error, OperationError) else 'technical_check',
                  reason=safe_reason(error.failure.message if isinstance(error, OperationError) else str(error)),
                  path_exists=path_exists,
                  error_type=type(error).__name__, expected_duration=duration, expect_audio=expect_audio)
        return {'tech_ok': None, 'semantic_reviewed': False, 'error_code': code,
                'tech_blockers': [], 'tech_warnings': ['技术检查未完成，原视频已保留；不能据此自动重拍']}


def generation_tech_fields(result: dict[str, Any], shot: dict[str, Any]) -> dict[str, Any]:
    """Attach local L0 observations to the original completed Take and nothing else."""
    if result.get('status') != 'completed' or result.get('l0_tech_audit'):
        return result
    dialogue = str(shot.get('dialogue_text') or '').strip()
    # A native ambience track can be requested without dialogue or music.
    routes = shot.get('adapter_routes')
    primary = routes.get('primary') if isinstance(routes, dict) else None
    params = primary.get('params') if isinstance(primary, dict) else None
    sound = isinstance(params, dict) and params.get('sound') is True
    expect_audio = True if sound or dialogue or shot.get('native_bgm') is True else None
    summary = automatic_tech_check(Path(result.get('local_path') or '__missing_video__'),
                                   duration=shot.get('duration_sec'), expect_audio=expect_audio)
    result.update(l0_tech_audit=summary, tech_ok=summary['tech_ok'],
                  tech_blockers=summary['tech_blockers'], tech_warnings=summary['tech_warnings'])
    if summary.get('duration_sec') is not None:
        result['duration_actual_sec'] = summary['duration_sec']
    return result


def _build_hd_keyframe_grid(video_path: Path, out_jpg: Path, max_frames: int = 9) -> dict[str, Any]:
    """Generate a high-resolution multi-frame temporal contact sheet preserving portrait/landscape orientation."""
    info = probe_media(video_path)
    dur = max(0.3, float(info.get("duration_sec") or 0.3))
    w0 = int(info.get("width") or 0)
    h0 = int(info.get("height") or 0)
    is_portrait = h0 > w0 and h0 > 0
    tile_w, tile_h = (360, 640) if is_portrait else (640, 360)
    n_frames = max(3, min(max_frames, int(round(dur)) + 1))
    cols = 3
    rows = (n_frames + cols - 1) // cols
    out_jpg.parent.mkdir(parents=True, exist_ok=True)

    timestamps = [
        round(max(0.05, min(dur - 0.05, dur * (i + 0.5) / n_frames)), 2)
        for i in range(n_frames)
    ]
    fit_tile = (
        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
        f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    # Match the seek path by taking the first frame at or after each timestamp.
    select = "+".join(f"eq(selected_n,{i})*gte(t,{ts})" for i, ts in enumerate(timestamps))
    filters = f"select='{select}',{fit_tile},tile={cols}x{rows}:nb_frames={n_frames}:color=black"
    try:
        previous_mtime = out_jpg.stat().st_mtime_ns if out_jpg.is_file() else None
        grid = _run_ffmpeg_capture(
            ["ffmpeg", "-y", "-i", str(video_path), "-vf", filters, "-frames:v", "1", "-q:v", "3", str(out_jpg)],
            timeout=45.0,
        )
        if grid.returncode == 0 and out_jpg.is_file():
            output = out_jpg.stat()
            if output.st_size > 0 and output.st_mtime_ns != previous_mtime:
                return {"grid_path": str(out_jpg.resolve()), "frame_count": n_frames, "timestamps_sec": timestamps}
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass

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
                    fit_tile,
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
                ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=black:s={tile_w}x{tile_h}", "-frames:v", "1", str(pad_fp)],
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
        "grid_rows": rows,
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
    # Graceful field recovery when a reasoning VLM truncates near EOF before the final closing brace
    recovered: dict[str, Any] = {"verdict": "warn", "summary": cleaned[:400], "raw_text": cleaned[:2000]}
    m_v = re.search(r'"verdict"\s*:\s*"(pass|warn|fail)"', cleaned)
    if m_v:
        recovered["verdict"] = m_v.group(1)
    m_s = re.search(r'"summary"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', cleaned)
    if m_s:
        recovered["summary"] = m_s.group(1).replace('\\"', '"')
    m_d = re.search(r'"overall_description"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', cleaned)
    if m_d:
        recovered["overall_description"] = m_d.group(1).replace('\\"', '"')
    scores = [int(x) for x in re.findall(r'"score"\s*:\s*(\d+)', cleaned)]
    if scores:
        recovered["visual_consistency"] = {"score": scores[0]}
        if len(scores) >= 2:
            recovered["motion_and_camera"] = {"score": scores[1]}
    return recovered


_WHISPER_VARIANTS = str.maketrans("請點讚訂閱轉發賞鏡與謝觀聽優獨劇場製鍵連", "请点赞订阅转发赏镜与谢观听优独剧场制键连")
_WHISPER_OUTRO = re.compile(
    r"请不吝点赞|订阅.{0,12}转发|打赏支持|明镜与点点|优优独播剧场|amaraorg"
    r"|字幕由.{0,30}提供|字幕制作|subtitlesby|字幕组出品"
    r"|(?:感谢|谢谢)(?:大家|您的|你的)?(?:观看|收看|收听)|请订阅|一键三连"
    r"|thanks?forwatching|thankyouforwatching|pleasesubscribe|likeandsubscribe"
)


def _whisper_key(text: str) -> str:
    simplified = text.lower().translate(_WHISPER_VARIANTS)
    return re.sub(r"[\W_]+", "", simplified)


def _is_whisper_hallucination(text: str, expected_dialogue: str = "") -> bool:
    """Ignore stock outro/credit lines unless they were actually scripted."""
    key = _whisper_key(text)
    expected = _whisper_key(expected_dialogue)
    return any(m.group() not in expected for m in _WHISPER_OUTRO.finditer(key))


def _sanitize_whisper_segments(
    segments: list[dict[str, Any]],
    max_duration_sec: float | None = None,
    expected_dialogue: str = "",
) -> tuple[list[dict[str, Any]], str]:
    """Filter Whisper timestamp hallucinations (backwards/out-of-bounds/runaway repetition loops)."""
    dur_cap = float(max_duration_sec) if (max_duration_sec is not None and float(max_duration_sec) > 0) else None
    valid: list[dict[str, Any]] = []
    for raw in segments or []:
        if not isinstance(raw, dict):
            continue
        txt = str(raw.get("text") or "").strip()
        if not txt or _is_whisper_hallucination(txt, expected_dialogue):
            continue
        try:
            st = float(raw.get("start", 0.0))
            en = float(raw.get("end", 0.0))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(st) and math.isfinite(en) and 0 <= st < en):
            continue
        if dur_cap is not None and st >= dur_cap + 0.5:
            continue
        if dur_cap is not None and en > dur_cap + 0.25:
            en = round(dur_cap + 0.25, 2)
            if en <= st:
                continue
        valid.append({"start": round(st, 2), "end": round(en, 2), "text": txt})

    # Drop runaway Whisper repetition loops (e.g. "I have a look." x23 or "咱们" x30 on quiet tails)
    def _norm_rep(s: str) -> str:
        return re.sub(r"[\s，,。！？!?；;：:\"'`~·\-—…]+", "", s).lower()

    deduped: list[dict[str, Any]] = []
    idx = 0
    while idx < len(valid):
        key = _norm_rep(valid[idx]["text"])
        end_idx = idx + 1
        while end_idx < len(valid) and key and _norm_rep(valid[end_idx]["text"]) == key:
            end_idx += 1
        run_len = end_idx - idx
        if run_len >= 4 and len(key) <= 24:
            # Pure hallucination loop — drop entire run
            idx = end_idx
            continue
        deduped.extend(valid[idx:end_idx])
        idx = end_idx

    # Also drop trailing single-token repetition bursts inside one merged text segment (e.g. "咱们咱们咱们咱们...")
    cleaned: list[dict[str, Any]] = []
    for seg in deduped:
        t = seg["text"]
        if re.search(r"(.{1,8}?)\1{4,}", _norm_rep(t)):
            continue
        cleaned.append(seg)

    joined = "".join(s["text"] for s in cleaned) if any(re.search(r"[\u4e00-\u9fff]", s["text"]) for s in cleaned) else " ".join(s["text"] for s in cleaned)
    return cleaned, joined.strip()


def transcribe_audio_local(
    video_path: Path,
    language: str | None = None,
    timeout_sec: float | None = None,
    max_duration_sec: float | None = None,
    expected_dialogue: str = "",
) -> dict[str, Any]:
    """Use the configured ASR deadline, or a caller's shorter remaining budget."""
    from shared.local_asr import transcribe
    duration = max_duration_sec
    if duration is None:
        try:
            duration = float(probe_media(video_path).get('duration_sec') or 0)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            obs.event('asr.probe_failed', reason=type(error).__name__)
    result = transcribe(video_path, language=language, duration=duration, timeout=timeout_sec)
    if result.get('ok'):
        segments, text = _sanitize_whisper_segments(result['segments'], max_duration_sec=duration, expected_dialogue=expected_dialogue)
        result.update(segments=segments, text=text)
    return result


_NON_SPEAKER_PREFIXES = {"记住", "注意", "提示", "警告", "比如", "例如", "说明", "重点", "总结", "结论", "条件", "规则"}

_CF_LIB: Any = None
_CF_INIT_DONE = False


def _get_macos_corefoundation() -> Any:
    """Lazily bind macOS CoreFoundation CFStringTransform for universal CJK->Pinyin romanization."""
    global _CF_LIB, _CF_INIT_DONE
    if _CF_INIT_DONE:
        return _CF_LIB
    _CF_INIT_DONE = True
    try:
        lib_path = ctypes.util.find_library("CoreFoundation")
        if not lib_path:
            return None
        cf = ctypes.CDLL(lib_path)
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateMutableCopy.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
        cf.CFStringCreateMutableCopy.restype = ctypes.c_void_p
        cf.CFStringTransform.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
        cf.CFStringTransform.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        _CF_LIB = cf
    except Exception:
        _CF_LIB = None
    return _CF_LIB


@functools.lru_cache(maxsize=16384)
def _char_to_pinyin(ch: str) -> str:
    """Convert any single CJK character to tone-stripped Mandarin pinyin (pypinyin -> macOS ICU -> fallback)."""
    if not ch or not ("\u4e00" <= ch <= "\u9fff"):
        return ch.lower()
    try:
        from pypinyin import Style, lazy_pinyin  # type: ignore

        res = lazy_pinyin(ch, style=Style.NORMAL)
        if res and res[0]:
            return re.sub(r"[^a-z]", "", res[0].lower())
    except Exception:
        pass
    cf = _get_macos_corefoundation()
    if cf is not None:
        s_ref = m_ref = t_ref = None
        try:
            k_utf8 = 0x08000100
            s_ref = cf.CFStringCreateWithCString(None, ch.encode("utf-8"), k_utf8)
            m_ref = cf.CFStringCreateMutableCopy(None, 0, s_ref)
            t_ref = cf.CFStringCreateWithCString(None, b"Any-Latin; Latin-ASCII; Lower()", k_utf8)
            cf.CFStringTransform(m_ref, None, t_ref, False)
            buf = ctypes.create_string_buffer(64)
            if cf.CFStringGetCString(m_ref, buf, len(buf), k_utf8):
                py = re.sub(r"[^a-z]", "", buf.value.decode("utf-8", errors="ignore").lower())
                if py:
                    return py
        except Exception:
            pass
        finally:
            for ref in (t_ref, m_ref, s_ref):
                if ref:
                    try:
                        cf.CFRelease(ref)
                    except Exception:
                        pass
    return ch


def _canonical_mandarin_fuzzy(py: str) -> str:
    """Normalize standard Mandarin ASR phonetic confusions (zh/z, ch/c, sh/s, n/l, in/ing, en/eng, an/ang)."""
    s = str(py or "").lower()
    if s.startswith(("zh", "ch", "sh")):
        s = s[0] + s[2:]
    elif s.startswith("l") and len(s) >= 2:
        s = "n" + s[1:]
    if s.endswith(("ing", "eng", "ang")):
        s = s[:-1]
    return s


def _levenshtein_small(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _token_phonetic_similarity(tok_a: tuple[str, str], tok_b: tuple[str, str]) -> float:
    """Return 0.0..1.0 order-aware token similarity across exact char, Mandarin homophone & near-homophone."""
    ca, pa = tok_a
    cb, pb = tok_b
    if ca == cb:
        return 1.0
    if not ("\u4e00" <= ca <= "\u9fff" and "\u4e00" <= cb <= "\u9fff"):
        return 0.0
    if not pa or not pb:
        return 0.0
    if not (pa.isascii() and pb.isascii()):
        return 0.0
    # Exact Mandarin homophone (same tone-stripped pinyin across ALL CJK vocabulary)
    if pa == pb:
        return 0.88
    # Fuzzy Mandarin phonetic equivalence (retroflex/flat, n/l, front/back nasal)
    if _canonical_mandarin_fuzzy(pa) == _canonical_mandarin_fuzzy(pb):
        return 0.78
    # Voiced/unvoiced consonant pair with identical final (e.g. te/de, bi/pi, gu/ku)
    _STOP_PAIRS = {("b", "p"), ("p", "b"), ("d", "t"), ("t", "d"), ("g", "k"), ("k", "g"), ("j", "q"), ("q", "j"), ("f", "h"), ("h", "f")}
    if len(pa) >= 2 and len(pb) >= 2 and pa[1:] == pb[1:] and (pa[0], pb[0]) in _STOP_PAIRS:
        return 0.76
    # Close single-phoneme edit distance for syllables >= 3 chars (e.g. lai/lei, wei/wui)
    if len(pa) >= 3 and len(pb) >= 3 and pa[0] == pb[0] and _levenshtein_small(pa, pb) == 1:
        return 0.72
    return 0.0


def _strip_multiline_speakers(text: str) -> str:
    cleaned_lines: list[str] = []
    for raw_ln in str(text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m = re.match(r"^([\u4e00-\u9fffA-Za-z0-9_]{1,10})\s*[：:]\s*(.+)$", ln)
        if m and m.group(1) not in _NON_SPEAKER_PREFIXES:
            cleaned_lines.append(m.group(2).strip())
        else:
            cleaned_lines.append(ln)
    return "\n".join(cleaned_lines)


_STAGE_DIRECTION_READOUT_RE = re.compile(
    r"(?:镜头升到航拍|镜头升高|镜头推进|镜头拉远|镜头跟拍|固定机位|单一运镜|俯拍视角|画外音旁白模式|内心独白模式|参考图\d)"
)
_INTERNAL_TITLE_PREFIX_RE = re.compile(r"^第[一二三四五六七八九十\d]+类[：:][^—\-–]*[—\-–]+\s*")


def _meaningful_asr_text(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt or not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", txt):
        return ""
    return txt


def _detect_stage_direction_readout(heard_txt: str, title: str, expected_dialogue: str) -> str | None:
    clean_heard = _meaningful_asr_text(heard_txt)
    if not clean_heard:
        return None
    exp_s = str(expected_dialogue or "")
    m_jargon = _STAGE_DIRECTION_READOUT_RE.search(clean_heard)
    if m_jargon and m_jargon.group(0) not in exp_s:
        return f"疑似将分镜画面/运镜说明当成台词朗读（命中「{m_jargon.group(0)}」）：实听「{clean_heard[:60]}」"
    if not exp_s.strip():
        title_cjk = re.findall(r"[\u4e00-\u9fff]", str(title or ""))
        heard_cjk = re.findall(r"[\u4e00-\u9fff]", clean_heard)
        if len(title_cjk) >= 8 and len(heard_cjk) >= 8:
            t_str = "".join(title_cjk)
            h_str = "".join(heard_cjk)
            overlap = sum(1 for ch in set(title_cjk) if ch in h_str) / max(1, len(set(title_cjk)))
            if overlap >= 0.72 and len(h_str) >= len(t_str) * 0.75:
                return f"疑似照读分镜动作标题而非角色对白：实听「{clean_heard[:60]}」"
    return None


def score_dialogue_match(expected_dialogue: str, heard_transcript: str) -> dict[str, Any]:
    """Compute order-preserving, universal Mandarin phonetic-aware alignment score between expected dialogue and ASR."""
    exp = _strip_multiline_speakers(expected_dialogue)
    exp_chars = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", exp.lower())
    heard_chars = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", str(heard_transcript or "").lower())
    if not exp_chars:
        return {"match_ratio": None, "matches": None}
    if not heard_chars:
        return {"match_ratio": 0.0, "recall": 0.0, "precision": 0.0, "matches": False}

    exp_toks = [(c, _char_to_pinyin(c)) for c in exp_chars]
    heard_toks = [(c, _char_to_pinyin(c)) for c in heard_chars]

    # Order-preserving dynamic-programming sequence alignment (prevents bag-of-chars reordering cheats)
    m, n = len(exp_toks), len(heard_toks)
    prev = [0.0] * (n + 1)
    for i in range(1, m + 1):
        curr = [0.0] * (n + 1)
        ta = exp_toks[i - 1]
        for j in range(1, n + 1):
            sim = _token_phonetic_similarity(ta, heard_toks[j - 1])
            best = prev[j] if prev[j] >= curr[j - 1] else curr[j - 1]
            if sim > 0.0:
                diag = prev[j - 1] + sim
                if diag > best:
                    best = diag
            curr[j] = best
        prev = curr

    aligned_hits = prev[n]
    recall = aligned_hits / max(1, m)
    precision = aligned_hits / max(1, n)
    f1 = (2.0 * recall * precision / (recall + precision)) if (recall + precision) > 0 else 0.0
    ratio = round(min(1.0, f1), 3)
    rec_r = round(min(1.0, recall), 3)
    prec_r = round(min(1.0, precision), 3)
    return {
        "match_ratio": ratio,
        "recall": rec_r,
        "precision": prec_r,
        "matches": ratio >= 0.60 and rec_r >= 0.55,
    }


def _build_audit_prompt(mode: str, context: dict[str, Any], tech: dict[str, Any], focus: str | None) -> str:
    mode_desc = {
        "qc_audit": "对照镜头要求、验收红线清单和参考图验收视频画面。",
        "understand": "按时间顺序描述视频画面和可见的视觉变化。",
        "compare": "将视频画面中的人物和场景与参考素材对照。",
    }.get(mode, "描述视频画面。")
    if context.get("asr_transcript"):
        mode_desc += " 本地 Whisper ASR 已提供真实语音转写，请结合画面口型与转写评估对白完整性。"
    else:
        mode_desc += " 音轨仅做 FFmpeg 技术检查。台词内容和口型与声音的同步情况标为未听验，请勿从画面或剧本推断。"

    ctx_lines = []
    if context.get("title"):
        ctx_lines.append(f"- 镜头/视频标题：{context['title']}")
    if context.get("expected_visual"):
        ctx_lines.append(f"- 预期画面与动作：{context['expected_visual']}")
    if context.get("expected_dialogue"):
        ctx_lines.append(f"- 预期台词：{context['expected_dialogue']}")
    if context.get("asr_transcript"):
        ctx_lines.append(f"- 本地 ASR 实听转写：{context['asr_transcript']}")
    if context.get("speakers"):
        ctx_lines.append(f"- 预期说话人：{', '.join(context['speakers'])}")
    if context.get("expect_speech") is not None:
        if context["expect_speech"]:
            ctx_lines.append("- 音轨预期：含角色开口对白/配音")
        elif context.get("is_post_output") and context.get("expect_audio") is False:
            ctx_lines.append("- 音轨预期：允许无声成片，不要求音乐、对白或口型同步，不以缺音轨或静音判失败。")
        elif context.get("target_kind") == "shot_generated" and context.get("expect_audio") is False:
            ctx_lines.append(
                "- 音轨预期：纯视觉无声单镜（BGM 将在后期合片时贴回，当前成片 has_audio=False 完全正常，切勿以缺少音频、无声或缺少 BGM 判失败/告警）"
            )
        else:
            ctx_lines.append(
                "- 音轨预期：纯音乐 BGM 卡点 MV（无角色开口对白，切勿以缺少说话或口型判失败）"
            )
    elif context.get("expect_audio") is not None:
        ctx_lines.append(
            f"- 是否预期包含声音：{'是（声音不等于配音，不据此要求对白）' if context['expect_audio'] else '否（允许无声，不以缺失音轨判失败）'}"
        )
    rubric = context.get("qc_rubric")
    if isinstance(rubric, dict) and rubric:
        if rubric.get("must_keep"):
            ctx_lines.append(f"- 【必保动作与连续性】：{'；'.join(rubric['must_keep'])}")
        if rubric.get("must_replace"):
            ctx_lines.append(f"- 【必替目标】：{'；'.join(rubric['must_replace'])}")
        if rubric.get("forbid_leaks"):
            ctx_lines.append(f"- 【严禁穿帮与残留否决项】：{'；'.join(rubric['forbid_leaks'])}")
        if rubric.get("expected_character_count"):
            ctx_lines.append(f"- 【预期画面核心人数】：{rubric['expected_character_count']} 人（严禁多出未指定伴舞或克隆分身）")
    if context.get("ref_labels"):
        ctx_lines.append(f"- 附带参考图对照（按顺序）：{'; '.join(context['ref_labels'])}")
        if mode == "qc_audit":
            ctx_lines.append("- 群像按本镜出场安排核对人数、前后排身份与重复人物，并检查群演和场景画风。")
    if context.get("is_post_output"):
        ctx_lines.append(
            "- 【后期成片花字豁免】：本视频为后期合成成片，片头标题框、规范字幕条及预设边框/监控 HUD 属于预设故意叠加的包装元素，请勿误判为“多余字幕/水印”瑕疵，仅在文字乱码/截断/遮挡主角人脸时扣分。"
        )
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


def _is_allowed_local_media_path(path: Path) -> bool:
    return allowed_local_media_path(path)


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
            if source.startswith(("https://", "http://")):
                from .web_research import validate_public_http_url
                safe_url = validate_public_http_url(source)
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError("下载超时")
                path = directory / f"ref_{i}"
                with urllib.request.urlopen(safe_url, timeout=min(6, timeout)) as resp, path.open("wb") as output:
                    final_url = resp.geturl() if callable(getattr(resp, "geturl", None)) else ""
                    if final_url and final_url != safe_url:
                        validate_public_http_url(final_url)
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
                if not _is_allowed_local_media_path(path):
                    raise ValueError("本地参考图路径不在允许的素材目录范围内")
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


INLINE_LONG_VIDEO_SEC = 18.0


def _target_inline_video_profile(duration_sec: float) -> tuple[int, int, str]:
    """Choose (fps, max_width, audio_bitrate) to keep inline video token/frame budgets fast."""
    dur = max(0.0, float(duration_sec or 0.0))
    if dur <= INLINE_LONG_VIDEO_SEC:
        return 4, 640, "48k"
    if dur <= 40.0:
        return 2, 480, "32k"
    return 1, 480, "32k"


def _inline_video_url(
    video: Path,
    work: Path,
    duration_sec: float,
    width: int = 0,
    height: int = 0,
    *,
    fps: float = 0.0,
    force_compact: bool = False,
) -> str:
    dur = max(0.0, float(duration_sec or 0.0))
    target_fps, target_width, audio_br = _target_inline_video_profile(dur)
    need_transcode = (
        force_compact
        or video.suffix.lower() != ".mp4"
        or video.stat().st_size > MAX_INLINE_VIDEO_BYTES
        or max(int(width or 0), int(height or 0)) > 960
        or dur > INLINE_LONG_VIDEO_SEC
        or (fps > 0 and dur > 12.0 and fps > target_fps + 2.0)
    )
    if need_transcode:
        target = work / "review.mp4"
        # Compact low-fps review copy keeps frame count & payload small so thinking-enabled VLM stays fast.
        audio_kbps = int(audio_br.rstrip("k"))
        bitrate = max(64, min(900, int(MAX_INLINE_VIDEO_BYTES * 0.72 * 8 / max(1.0, dur) / 1000) - audio_kbps))
        subprocess.run([
            "ffmpeg", "-v", "error", "-threads", "4", "-i", str(video), "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", f"fps={target_fps},scale='min({target_width},iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate * 2}k",
            "-c:a", "aac", "-b:a", audio_br, "-ac", "1",
            "-movflags", "+faststart", "-y", str(target),
        ], check=True, timeout=90, capture_output=True)
        video = target
    if not 0 < video.stat().st_size <= MAX_INLINE_VIDEO_BYTES:
        raise ValueError("完整视频超出网关内联请求大小")
    return "data:video/mp4;base64," + base64.b64encode(video.read_bytes()).decode("ascii")


def _shared_vision(messages: list[dict[str,Any]],model: str=VIDEO_MODEL, *, request_id=None, max_tokens=None) -> str:
    from shared import discovery_models
    tokens = max_tokens if max_tokens is not None else configured('VIDEO_REVIEW_MAX_OUTPUT_TOKENS')
    reported=None
    def report(stage,**_details):
        nonlocal reported
        job_id=os.getenv('XIAOBAI_MEDIA_JOB_ID');lease=os.getenv('XIAOBAI_MEDIA_JOB_LEASE')
        if not job_id or not lease:return
        phase=('video_preparing' if stage in {'preparing','connecting','uploading'} else
               'video_reviewing' if stage in {'responding','reviewing','completed'} else
               'video_inference' if stage=='inference' else 'video_analyzing')
        if reported==phase:return
        reported=phase
        from shared import media
        labels={'video_preparing':'正在准备视频画面检查','video_analyzing':'正在查看视频内容和细节',
                'video_inference':'推理中，正在分析视频画面','video_reviewing':'正在整理视频检查结果'}
        try:
            media.progress({'id':job_id,'lease':lease},phase,message=labels[phase])
        except Exception as error:
            if _details.get('request_sent') is not True:
                raise OperationError(Failure('video_review_progress_failed',
                    '视频审片发送前的任务检查失败，模型请求未发送','progress_storage',
                    '保留原任务与失败原因，不自动重新发送',False,'none')) from error
            original=discovery_models.active_request()
            obs.event('video_review.progress_failed',level=logging.ERROR,job_id=job_id,
                request_key=original[1] if original else None,error_code='video_review_progress_failed',
                error_phase='progress_storage',reason='sent_request_progress_unavailable',
                error_type=type(error).__name__,side_effect_state='unknown',failed_attempt=1)
    def send(original_request_id):
        return vision_complete(messages,model=model,max_tokens=tokens,
            timeout=discovery_models.remaining_timeout(configured('VIDEO_REVIEW_TIMEOUT_SECONDS')),
            progress=report,endpoint=GATEWAY_ENDPOINT,request_id=original_request_id)
    if request_id is not None:
        # Reference decomposition owns a separate, already-reserved request.
        # A string argument alone is never authority to bypass the ledger.
        if discovery_models.active_request() != ('reference_analysis', request_id):
            raise OperationError(Failure('video_review_request_scope', '视觉请求与原任务身份不匹配', 'authorization'))
        return send(request_id)
    digest = hashlib.sha256()
    request = {'messages':messages,'model':model,'max_tokens':tokens,'endpoint':GATEWAY_ENDPOINT,
               'stream':bool(configured('VISION_STREAM_ENABLED'))}
    for part in json.JSONEncoder(sort_keys=True,separators=(',',':'),ensure_ascii=False).iterencode(request):
        digest.update(part.encode())
    # Large media stays outside SQL. The exact request digest and raw response
    # bind retries to the original invocation; decoding never submits a model.
    return discovery_models.invoke('video_review',
        {'request_sha256':digest.hexdigest(),'model':model,'max_tokens':tokens}, send)


class _InvalidRubricScore(ValueError):
    """A missing or invalid score prevents a calibrated review."""


def _review_result(decode):
    try:
        result = decode()
        if not isinstance(result, dict):
            raise ValueError('Review response is not an object')
        return result
    except _InvalidRubricScore as error:
        raise _invalid_review_result('InvalidRubricScore') from error
    except (ValueError, TypeError, KeyError, IndexError, RuntimeError, OverflowError) as error:
        raise _invalid_review_result(type(error).__name__) from error


def _invalid_review_result(error_type):
    from shared import discovery_models
    original=discovery_models.completed_request()
    obs.event('video_review.result_invalid',level=logging.ERROR,job_id=original[0] if original else os.getenv('XIAOBAI_MEDIA_JOB_ID'),
        request_key=original[2] if original else None,error_code='video_review_result_invalid',
        error_phase='result_validation',reason='completed_response_validation_failed',
        error_type=error_type,side_effect_state='completed',model_completed=True,result_count=0)
    message = ('审片模型返回的画面或动作评分缺失，或未按 0–4 分给出有效数值'
               if error_type == 'InvalidRubricScore' else '原审片模型已返回，但结果无法解析')
    return OperationError(Failure('video_review_result_invalid', message,
        'result_validation', '原回执已保留，不会自动重发或切换模型。可先人工审片，或提供排查编号核查', False, 'completed'))


def _parse_review_json(answer, *, object_pairs_hook=None):
    # A truncated/free-text response is an invalid completed result. Recovering
    # a regex verdict from it would manufacture semantic review evidence.
    result=json.loads(_strip_json_fence(answer), object_pairs_hook=object_pairs_hook)
    if not isinstance(result,dict):raise ValueError('Review response must be a JSON object')
    return result


def _call_doubao_video_understand(video_url: str, prompt: str, ref_images: list[tuple[str, Path]], *, model=VIDEO_MODEL, request_id=None, max_tokens=None) -> dict[str, Any]:
    content = [{"type": "text", "text": prompt}]
    for label, path in ref_images:
        img = _inline_image(path)
        url = f"data:{img['mime_type']};base64,{img['data']}"
        content.extend([{"type": "text", "text": label}, {"type": "image_url", "image_url": {"url": url}}])
    content.append({"type": "video_url", "video_url": {"url": video_url}})
    answer=_shared_vision([{'role':'user','content':content}], model=model, request_id=request_id, max_tokens=max_tokens)
    return _review_result(lambda: _parse_review_json(answer))


def _call_keyframe_grid_vlm(
    grid_path: Path,
    prompt: str,
    ref_images: list[tuple[str, Path]],
    model: str = VIDEO_MODEL,
    *,
    audit: bool = True,
    temporal_frames: list[tuple[str, Path]] | None = None,
    idle_timeout: float = 45.0,
    max_total_sec: float = 105.0,
    request_id: str | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Fast L1.5 multimodal fallback: audit HD sequential keyframe grid + reference images with thinking + SSE streaming."""
    if temporal_frames:
        if audit or ref_images or len(temporal_frames) > 9:
            raise ValueError("独立时间帧仅用于原片解析")
        content = [{"type": "text", "text": prompt}]
        for label, frame in temporal_frames:
            image = _inline_image(frame)
            url = f"data:{image['mime_type']};base64,{image['data']}"
            content.extend([{"type": "text", "text": label}, {"type": "image_url", "image_url": {"url": url}}])
        answer = _shared_vision([{'role':'user','content':content}], model=model,
                                request_id=request_id, max_tokens=max_tokens)
        return _review_result(lambda: _parse_review_json(answer))
    grid_note = (
        prompt
        + "\n\n【附加说明】本次视频以按时间顺序从左到右、从上到下排列的高清关键帧序列网格图提供，"
        + ("请严格对照参考图与验收红线清单，直接输出简洁合法的 JSON 验收结论与评分（总长度控制在 600 字以内）。"
           if audit else "按上述分镜结构输出 JSON，勿将网格排版当作原片内容。")
    )
    content: list[dict[str, Any]] = [{"type": "text", "text": grid_note}]
    for label, path in ref_images[:12]:
        img = _inline_image(path)
        url = f"data:{img['mime_type']};base64,{img['data']}"
        content.extend([{"type": "text", "text": f"参考图：{label}"}, {"type": "image_url", "image_url": {"url": url}}])
    g_img = _inline_image(grid_path)
    content.append({"type": "text", "text": "按时间顺序采样的高清关键帧网格图："})
    content.append({"type": "image_url", "image_url": {"url": f"data:{g_img['mime_type']};base64,{g_img['data']}"}})
    answer=_shared_vision([{'role':'user','content':content}],model=model,request_id=request_id,max_tokens=max_tokens)
    return _review_result(lambda: _parse_review_json(answer))


def _compact_video_for_decision(video_path: Path, work: Path, duration_sec: float) -> bytes:
    """Create a compact (~150-500KB) review MP4 retaining BOTH video motion (4fps) and native audio track."""
    target = work / "decision_review.mp4"
    fps = 4 if duration_sec <= 16.0 else 2
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(video_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            f"fps={fps},scale='min(480,iw)':-2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "48k",
            "-ac",
            "1",
            "-movflags",
            "+faststart",
            str(target),
        ],
        check=True,
        timeout=60,
        capture_output=True,
    )
    return target.read_bytes()


def _compact_ref_image_for_decision(path: Path, work: Path, idx: int) -> tuple[bytes, str]:
    """Resize reference image to a crisp <=640px JPEG for low-latency Decisions API upload."""
    out = work / f"dref_{idx}.jpg"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(640,iw)':'min(640,ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "5",
                str(out),
            ],
            check=True,
            timeout=15,
            capture_output=True,
        )
        return out.read_bytes(), "image/jpeg"
    except Exception:
        mime = {".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
        return path.read_bytes(), mime


def _build_decision_questions(
    context: dict[str, Any],
    tech: dict[str, Any],
    focus: str | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Compile shot context and dynamic qc_rubric for the configured video model."""
    brief_parts: list[str] = []
    if context.get("title"):
        brief_parts.append(f"镜头标题：{context['title']}")
    if context.get("expected_visual"):
        brief_parts.append(f"预期画面与动作：{context['expected_visual'][:360]}")
    if context.get("is_post_output") and context.get("expect_audio") is False:
        brief_parts.append("允许无声成片，不要求音乐、对白或口型同步，不以缺音轨或静音判失败")
    dialogue_mode=str(context.get('dialogue_mode') or 'spoken').strip().lower()
    if dialogue_mode in {'voiceover','inner_monologue'}:
        brief_parts.append('对白形式：画外音/内心独白，画面人物无需张嘴，不检查口型同步')
    has_asr=bool(str(context.get('asr_transcript') or '').strip())
    if context.get("expected_dialogue") and has_asr:
        brief_parts.append(f"预期台词：{context['expected_dialogue'][:160]}")
    if has_asr:
        brief_parts.append(f"本地 ASR 实听：{context['asr_transcript'][:160]}")
    rubric = context.get("qc_rubric") if isinstance(context.get("qc_rubric"), dict) else {}
    def auditable(rule):
        value=str(rule);audio=any(token in value for token in ('台词','对白','漏说','静音','发声','声音'))
        lipsync=any(token in value for token in ('口型','张嘴','闭嘴'))
        return not (audio and not has_asr) and not (lipsync and dialogue_mode!='spoken')
    must_keep=[rule for rule in (rubric.get("must_keep") or []) if auditable(rule)]
    forbid_leaks=[rule for rule in (rubric.get("forbid_leaks") or []) if auditable(rule)]
    if must_keep:
        brief_parts.append("必保项：" + "；".join(must_keep[:4]))
    if rubric.get("must_replace"):
        brief_parts.append("必替项：" + "；".join(rubric["must_replace"][:4]))
    if forbid_leaks:
        brief_parts.append("否决红线：" + "；".join(forbid_leaks[:5]))
    if focus:
        brief_parts.append(f"本次专项重点：{focus}")
    brief_summary = " | ".join(brief_parts) or "通用视频生成质量质检"

    expect_speech = context.get("expect_speech")
    if expect_speech is None:
        expect_speech = bool(context.get("expected_dialogue")) or bool(context.get("expect_audio"))

    is_post_out = bool(context.get("is_post_output"))
    post_verdict_note = (
        "（注：当前为后期合片成品，预设自带的规范字幕条、标题框与转场属于预期包装，不算乱码或水印瑕疵）"
        if is_post_out
        else ""
    )
    questions: dict[str, dict[str, Any]] = {
        "verdict": {
            "type": "choice",
            "instructions": f"综合对照参考图与本次镜头要求（{brief_summary}），给出整段视频的质检结论。{post_verdict_note}",
            "criteria": {
                "pass": f"人物、道具、画风、动作连贯性与预期一致，未触发否决红线，无明显崩坏或乱码水印。{post_verdict_note}",
                "warn": "整体基本可用，但存在轻微瑕疵或局部细节偏差。",
                "fail": (
                    "出现严重串脸/角色漂移、多手多脚/穿模/克隆分身、明显旧背景或禁项残留、外部水印或乱码文字、缺失关键道具或预期对白明显错误（规范后期字幕与标题框不计入此列）。"
                    if is_post_out
                    else "出现严重串脸/角色漂移、多手多脚/穿模/克隆分身、明显旧背景或禁项残留、乱码水印、缺失关键道具或预期对白明显错误。"
                ),
            },
        },
        "visual_score": {
            "type": "score",
            "instructions": "综合评估画面一致性、人物/道具还原度与画风统一性（从 0 分严重崩坏到 4 分优秀）。",
            "criteria": [
                "0分：严重串脸、畸变或画面损坏",
                "1分：存在明显画风冲突、旧场景穿帮或特征偏差",
                "2分：基本可辨认，但有明显细节瑕疵",
                "3分：角色、道具与画风整体一致，仅轻微瑕疵",
                "4分：角色、道具、画风与光影高度统一干净，无穿帮乱码",
            ],
        },
        "motion_score": {
            "type": "score",
            "instructions": "评估视频动作连贯性、物理自然度与运镜流畅度（从 0 分严重卡顿崩坏到 4 分自然流畅）。",
            "criteria": [
                "0分：严重闪烁、画面融化、长时间定格或肢体断裂",
                "1分：动作僵硬突兀或存在明显穿模跳帧",
                "2分：基本连贯，局部动作略不自然",
                "3分：动作流畅自然，节奏与运镜良好",
                "4分：动作丝滑连贯，表情/肢体与镜位切换高度自然",
            ],
        },
        "character_match": {
            "type": "noul",
            "instructions": "画面中的核心角色在五官、发型、服饰与头身比例上是否与附带的参考图/角色设定一致，且未串脸变回原片人物？",
        },
        "style_consistent": {
            "type": "noul",
            "instructions": "整段视频的画面风格、光影融合与场景质感是否统一协调（无割裂的跨画风混杂或旧背景残片）？",
        },
        "has_anatomy_or_clone_glitch": {
            "type": "noul",
            "instructions": "画面中是否出现明显的多手多脚、肢体扭曲穿模、五官崩坏或多余的角色克隆分身？",
        },
        "has_motion_glitch": {
            "type": "noul",
            "instructions": "视频播放过程中是否出现明显的画面闪烁、形体融化、定格卡死或生硬跳帧？",
        },
        "has_text_or_watermark_glitch": {
            "type": "noul",
            "instructions": (
                "画面中是否出现乱码文字、非预期的外部水印标志，或字幕严重遮挡主角人脸？（注：后期成片预设自带的规范标题栏、字幕条与画框属于预期包装，不算瑕疵）"
                if context.get("is_post_output")
                else "画面中是否出现多余字幕、无法识别的乱码文字或水印标志？"
            ),
        },
    }
    meta: dict[str, dict[str, Any]] = {
        "character_match": {"kind": "positive", "category": "visual", "label": "角色五官/服饰/比例与参考图一致"},
        "style_consistent": {"kind": "positive", "category": "visual", "label": "画面画风与光影协调统一"},
        "has_anatomy_or_clone_glitch": {"kind": "defect", "category": "visual", "label": "存在多手多脚/穿模/角色克隆分身"},
        "has_motion_glitch": {"kind": "defect", "category": "motion", "label": "存在闪烁/形变/定格等动作瑕疵"},
        "has_text_or_watermark_glitch": {"kind": "defect", "category": "text", "label": "存在多余字幕/乱码文字/水印"},
    }

    if rubric.get("expected_character_count"):
        cnt = int(rubric["expected_character_count"])
        questions["char_count_ok"] = {
            "type": "noul",
            "instructions": f"视频中核心人物总人数是否严格符合预期的 {cnt} 人（没有多出未指定的伴舞、路人或克隆分身）？",
        }
        meta["char_count_ok"] = {"kind": "positive", "category": "visual", "label": f"核心人数符合预期（{cnt} 人）"}

    for idx_k, rule in enumerate(must_keep[:4]):
        qid = f"keep_{idx_k}"
        questions[qid] = {"type": "noul", "instructions": f"视频是否完整满足这项必保要求：「{rule}」？"}
        meta[qid] = {"kind": "positive", "category": "motion", "label": f"必保项未达标：{rule}"}

    for idx_r, rule in enumerate((rubric.get("must_replace") or [])[:4]):
        qid = f"replace_{idx_r}"
        questions[qid] = {"type": "noul", "instructions": f"视频是否准确完成了这项必替目标：「{rule}」？"}
        meta[qid] = {"kind": "positive", "category": "visual", "label": f"必替项未达标：{rule}"}

    for idx_l, rule in enumerate(forbid_leaks[:5]):
        rule_text=str(rule)
        # Skip generic defects already covered by dedicated questions
        if any(dup in rule_text for dup in ("字幕", "水印", "多手多脚", "串脸/变回原片人物")):
            continue
        qid = f"leak_{idx_l}"
        questions[qid] = {
            "type": "noul",
            "instructions": f"视频中是否出现了这项严禁出现的穿帮或残留问题：「{rule}」？（出现则为是，干净未出现则为否）",
        }
        meta[qid] = {"kind": "defect", "category": "visual", "label": f"触发否决红线：{rule}"}

    if expect_speech and tech.get("has_audio") and has_asr:
        exp_dlg = str(context.get("expected_dialogue") or "").strip()
        if exp_dlg:
            questions["dialogue_spoken_matches"] = {
                "type": "noul",
                "instructions": f"仔细听视频音轨：角色实际说出的台词内容是否基本完整对应预期台词「{exp_dlg}」（无严重漏词、错词或胡言乱语）？",
            }
            meta["dialogue_spoken_matches"] = {"kind": "positive", "category": "audio", "label": f"台词音频与预期一致（{exp_dlg[:36]}）"}
        if dialogue_mode=='spoken':
            questions["lipsync_natural"] = {
                "type": "noul",
                "instructions": "视频中角色开口说话时，嘴型动作与人声音轨节奏是否基本同步自然（无明显闭嘴发声或音画脱节）？",
            }
            meta["lipsync_natural"] = {"kind": "positive", "category": "lipsync", "label": "口型与对白音轨同步自然"}

    if focus:
        questions["focus_satisfied"] = {
            "type": "noul",
            "instructions": f"视频是否满足本次专项检查重点：「{focus}」？",
        }
        meta["focus_satisfied"] = {"kind": "positive", "category": "visual", "label": f"专项检查项：{focus}"}

    return questions, meta


def _decision_answer(value: Any, field: str) -> dict[str, Any]:
    if isinstance(value,dict):return value
    if field=='choice' and isinstance(value,str):return {'choice':value}
    if field in {'score','noul'} and type(value) in (int,float):return {field:value}
    return {}


def _call_gemini_decision_audit(
    video_path: Path,
    work: Path,
    ref_images: list[tuple[str, Path]],
    context: dict[str, Any],
    tech: dict[str, Any],
    focus: str | None,
    api_key: str|None=None,
) -> dict[str, Any]:
    """Run calibrated rubric QC through Xiaobai's shared multimodal gateway."""
    inputs: list[dict[str, Any]] = []
    if context.get("title") or context.get("expected_visual"):
        hdr = f"待验收视频上下文：{context.get('title') or ''}"
        if context.get("expected_visual"):
            hdr += f"\n预期画面与动作：{context['expected_visual'][:420]}"
        if context.get("expected_dialogue"):
            hdr += f"\n预期台词：{context['expected_dialogue'][:200]}"
        inputs.append({"type": "text", "text": hdr})

    for idx, (label, path) in enumerate(ref_images[:12]):
        img_bytes, img_mime = _compact_ref_image_for_decision(path, work, idx)
        inputs.append({"type": "text", "text": f"参考图 {idx + 1}：{label}"})
        inputs.append(
            {
                "type": "image",
                "data": base64.b64encode(img_bytes).decode("ascii"),
                "mime_type": img_mime,
                "resolution": "low",
            }
        )

    vid_bytes = _compact_video_for_decision(video_path, work, float(tech.get("duration_sec") or 5.0))
    inputs.append({"type": "text", "text": "待验收视频（含画面与原生音轨）："})
    inputs.append(
        {
            "type": "video",
            "data": base64.b64encode(vid_bytes).decode("ascii"),
            "mime_type": "video/mp4",
            "resolution": "medium",
        }
    )

    questions, q_meta = _build_decision_questions(context, tech, focus)
    content=[]
    for item in inputs:
        if item['type']=='text':content.append({'type':'text','text':item['text']})
        elif item['type']=='image':content.append({'type':'image_url','image_url':{'url':'data:'+item['mime_type']+';base64,'+item['data']}})
        elif item['type']=='video':content.append({'type':'video_url','video_url':{'url':'data:'+item['mime_type']+';base64,'+item['data']}})
    content.append({'type':'text','text':'请只输出 JSON 对象 {"answers":{...}}。answers 的键逐一使用下列原始题号，每题恰好一次，不按类型分组。noul 题直接填 0 到 1 的概率，score 题直接填 0 到 4 的分数（4 为最高分），verdict 填含 choice(pass/warn/fail)、confidence 与 probabilities 的对象。\n'+json.dumps(questions,ensure_ascii=False)})
    answer = _shared_vision([{'role':'user','content':content}],model=VIDEO_MODEL)
    return _review_result(lambda: _decision_analysis(answer, questions, q_meta))


def _unique_review_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate review field")
    return fields


def _rubric_answers(raw, questions):
    submitted = raw.get("answers")
    if not isinstance(submitted, dict) or not submitted:
        raise ValueError("Missing review answers")

    # A typed group is lossless only if each member names a requested
    # question of that type and has no competing answer at the top level.
    answers = submitted.copy()
    for field in ("score", "noul"):
        if field not in answers or field in questions:
            continue
        group = answers.pop(field)
        if not isinstance(group, dict) or not group:
            raise ValueError("Invalid review answer group")
        for qid, value in group.items():
            if qid in answers or questions.get(qid, {}).get("type") != field:
                raise ValueError("Ambiguous or unknown grouped review answer")
            answers[qid] = value
    return answers


def _decision_analysis(answer, questions, q_meta):
    raw = _parse_review_json(answer, object_pairs_hook=_unique_review_fields)
    answers = _rubric_answers(raw, questions)

    # Every requested rubric item must carry actual evidence. Missing answers,
    # boolean/string scores and out-of-range values cannot become default passes.
    for qid, question in questions.items():
        field=question['type']
        item=_decision_answer(answers.get(qid),field)
        if field=='choice':
            if item.get('choice') not in {'pass','warn','fail'}:
                raise ValueError('Invalid review verdict')
            if 'confidence' in item and (type(item['confidence']) not in (int,float)
                    or not math.isfinite(item['confidence']) or not 0 <= item['confidence'] <= 1):
                raise ValueError('Invalid review confidence')
            if 'probabilities' in item:
                probs=item['probabilities']
                if not isinstance(probs,dict) or set(probs)!={'pass','warn','fail'} or any(
                        type(v) not in (int,float) or not math.isfinite(v) or not 0 <= v <= 1 for v in probs.values()):
                    raise ValueError('Invalid review probabilities')
        elif field in {'score','noul'}:
            value=item.get(field)
            if type(value) not in (int,float) or not math.isfinite(value) or not 0 <= value <= (4 if field=='score' else 1):
                if field == 'score':
                    raise _InvalidRubricScore()
                raise ValueError('Missing or invalid review answer')
        else:
            raise ValueError('Unsupported review question')

    def _prob(qid: str) -> float | None:
        a = _decision_answer(answers.get(qid),'noul')
        if "noul" in a:
            return max(0.0,min(1.0,float(a["noul"])))
        return None

    def _score10(qid: str, default: int = 7) -> int:
        a = _decision_answer(answers.get(qid),'score')
        if "score" not in a:
            return default
        # 5-level 0..4 expected score mapped cleanly onto 1..10 scale
        s04 = float(a["score"])
        return max(1, min(10, int(round(1.0 + s04 * 2.25))))

    vis_score = _score10("visual_score", 7)
    mot_score = _score10("motion_score", 7)
    v_ans = _decision_answer(answers.get("verdict"),'choice')
    raw_verdict = v_ans['choice']
    v_conf = float(v_ans.get("confidence") or 0.0)
    probabilities=v_ans.get('probabilities') if isinstance(v_ans.get('probabilities'),dict) else {}

    def _raw_score(qid: str) -> float:
        value=_decision_answer(answers.get(qid),'score').get('score',0.0)
        return float(value) if type(value) in (int,float) else 0.0

    issues: list[dict[str, Any]] = []
    passed_checks: list[str] = []
    decision_scores: dict[str, Any] = {
        "verdict_choice": raw_verdict,
        "verdict_confidence": round(v_conf, 3),
        "verdict_probabilities": {k: round(float(v), 3) for k, v in probabilities.items() if type(v) in (int,float)},
        "visual_score_raw": round(_raw_score("visual_score"), 3),
        "motion_score_raw": round(_raw_score("motion_score"), 3),
    }

    for qid, info in q_meta.items():
        p = _prob(qid)
        if p is None:
            continue
        decision_scores[qid] = round(p, 3)
        if info["kind"] == "defect":
            if p >= 0.72:
                issues.append(
                    {
                        "time_range": "full",
                        "category": info["category"],
                        "severity": "blocker",
                        "description": f"{info['label']}（检出概率 {int(round(p * 100))}%）",
                    }
                )
            elif p >= 0.55:
                issues.append(
                    {
                        "time_range": "full",
                        "category": info["category"],
                        "severity": "warn",
                        "description": f"疑似{info['label']}（检出概率 {int(round(p * 100))}%）",
                    }
                )
            else:
                passed_checks.append(f"无{info['label']}({int(round((1 - p) * 100))}%)")
        else:
            if p <= 0.28:
                issues.append(
                    {
                        "time_range": "full",
                        "category": info["category"],
                        "severity": "blocker",
                        "description": f"{info['label']}未达标（达标概率仅 {int(round(p * 100))}%）",
                    }
                )
            elif p <= 0.45:
                issues.append(
                    {
                        "time_range": "full",
                        "category": info["category"],
                        "severity": "warn",
                        "description": f"{info['label']}表现偏弱（达标概率 {int(round(p * 100))}%）",
                    }
                )
            else:
                passed_checks.append(f"{info['label']}({int(round(p * 100))}%)")

    has_blocker = any(i["severity"] == "blocker" for i in issues)
    has_warn = any(i["severity"] == "warn" for i in issues)
    conservative_high_score_fail = (
        not has_blocker
        and not has_warn
        and raw_verdict == "fail"
        and vis_score >= 8
        and mot_score >= 8
    )
    if has_blocker or (raw_verdict == "fail" and not conservative_high_score_fail):
        verdict = "fail"
    elif has_warn or raw_verdict == "warn" or conservative_high_score_fail:
        verdict = "warn"
    else:
        verdict = "pass"

    # Preserve actionable findings when the model reports fail/warn without explicit issues.
    if verdict in ("fail", "warn") and not issues:
        ranked_weak: list[tuple[float, str, str]] = []
        for qid, info in q_meta.items():
            p = _prob(qid)
            if p is None:
                continue
            badness = p if info["kind"] == "defect" else (1.0 - p)
            ranked_weak.append((badness, info["category"], f"{info['label']}（异常倾向 {int(round(badness * 100))}%）"))
        ranked_weak.sort(key=lambda x: x[0], reverse=True)
        score_prefix = (
            f"总评倾向保守（视觉 {vis_score}/10、动作 {mot_score}/10，单项红线均通过）"
            if conservative_high_score_fail
            else f"综合评分偏低（视觉 {vis_score}/10、动作 {mot_score}/10）"
        )
        if ranked_weak:
            _, cat_w, desc_w = ranked_weak[0]
            issues.append(
                {
                    "time_range": "full",
                    "category": cat_w,
                    "severity": "blocker" if verdict == "fail" else "warn",
                    "description": f"{score_prefix}，相对最弱项：{desc_w}",
                }
            )
        else:
            issues.append(
                {
                    "time_range": "full",
                    "category": "visual",
                    "severity": "blocker" if verdict == "fail" else "warn",
                    "description": f"{score_prefix}，建议结合抽帧与实听人工复核",
                }
            )

    p_char = _prob("character_match")
    p_style = _prob("style_consistent")
    p_txt = _prob("has_text_or_watermark_glitch")
    p_mot = _prob("has_motion_glitch")
    p_dlg = _prob("dialogue_spoken_matches")
    p_lip = _prob("lipsync_natural")

    if verdict == "pass":
        summary = f"视频模型质检通过（置信度 {int(round(v_conf * 100))}%，视觉 {vis_score}/10，动作 {mot_score}/10）。"
    elif verdict == "fail":
        top_desc = issues[0]["description"] if issues else "综合判定未达质检标准"
        summary = f"质检未通过：{top_desc}"[:60]
    else:
        top_desc = issues[0]["description"] if issues else "存在轻微细节偏差"
        summary = f"质检告警（基本可用）：{top_desc}"[:60]

    repair_suggestion = (
        "；".join(i["description"] for i in issues if i["severity"] == "blocker")
        or "；".join(i["description"] for i in issues[:3])
        if verdict != "pass"
        else ""
    )

    audio_info: dict[str, Any] = {
        "has_speech": True if p_dlg is not None else None,
        "heard_transcript": "",
        "matches_expected_dialogue": (p_dlg >= 0.5) if p_dlg is not None else None,
        "native_audio_match_prob": round(p_dlg, 3) if p_dlg is not None else None,
        "lipsync_natural_prob": round(p_lip, 3) if p_lip is not None else None,
        "lipsync_quality": (
            f"模型评估（对白一致 {int(round(p_dlg * 100))}% / 口型同步 {int(round((p_lip or 0) * 100))}%）"
            if p_dlg is not None
            else (
                f"模型评估（口型同步 {int(round(p_lip * 100))}%）"
                if p_lip is not None
                else "已做视频画面评估，音频检查范围见最终报告"
            )
        ),
    }

    return {
        "verdict": verdict,
        "summary": summary,
        "overall_description": (
            f"视频模型逐项评估（共 {len(questions)} 项检查；模型估计分数不代表独立实测）："
            + "；".join(passed_checks[:5])
            + (f"；检出问题 {len(issues)} 项" if issues else "；全部红线均通过")
        ),
        "visual_consistency": {
            "score": vis_score,
            "character_match": f"参考图角色一致性 {int(round((p_char or 0) * 100))}%" if p_char is not None else "已核验",
            "style_match": f"整体画风与光影一致性 {int(round((p_style or 0) * 100))}%" if p_style is not None else "已核验",
            "text_or_watermark_glitches": (
                f"疑似乱码/水印（{int(round(p_txt * 100))}%）" if (p_txt is not None and p_txt >= 0.55) else "无"
            ),
        },
        "motion_and_camera": {
            "score": mot_score,
            "camera_movement": "按视频时序抽样评估运动",
            "continuity": (
                f"疑似闪烁/跳帧/形变（{int(round(p_mot * 100))}%）"
                if (p_mot is not None and p_mot >= 0.55)
                else f"动作连贯无明显崩坏（平稳度 {int(round((1 - (p_mot or 0)) * 100))}%）"
            ),
        },
        "audio_and_lipsync": audio_info,
        "timeline_notes": [],
        "issues": issues,
        "repair_suggestion": repair_suggestion,
        "decision_scores": decision_scores,
        "decision_usage": raw.get("usage") or {},
    }


def _resolve_video_target(
    run_id: str | None,
    source: str,
    source_kind: str = "auto",
) -> tuple[Path, dict[str, Any]]:
    """Resolve shot_id / post_output / upload:<id> / allowed local path into (Path, audit_context)."""
    if source_kind not in ("auto", "generated", "source"):
        raise ValueError(f"Unsupported source_kind: {source_kind!r} (expected auto/generated/source)")
    src_s = (source or "").strip()
    state: dict[str, Any] | None = None
    if run_id:
        state = load_run_state(run_id)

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
        ctx["is_post_output"] = True
        ctx["post_preset_id"] = latest.get("preset_id")
        clean_bp_title = _INTERNAL_TITLE_PREFIX_RE.sub("", str(state.get("blueprint_title") or "")).strip()
        clean_bp_title = re.sub(r"模板$", "", clean_bp_title).strip() or str(state.get("blueprint_title") or "")
        ctx["title"] = f"{clean_bp_title} · 成片 ({latest.get('preset_name') or latest.get('preset_id')})"
        ctx["target_duration_sec"] = latest.get("duration_sec")
        post = state.get("post_assembly") or {}
        if "expect_audio" in post:
            if type(post["expect_audio"]) is not bool:
                raise ValueError("成片声音验收要求无效，请用 post_audio 保存布尔值 expect_audio")
            ctx["expect_audio"] = post["expect_audio"]
            ctx["audio_expectation_source"] = "post_assembly.expect_audio"
        else:
            ctx["expect_audio"] = False if (latest.get("audio_muted") or state.get("sound_mode") == "无声") else True
            ctx["audio_expectation_source"] = "output_audio_muted_or_sound_mode"
        ctx["audio_expectation_plan_version"] = int(state.get("plan_version") or 1)
        all_dlgs = [
            str(s.get("dialogue_text") or "").strip()
            for s in state.get("video_shots", [])
            if s.get("shot_state") != "skip" and str(s.get("dialogue_text") or "").strip()
        ]
        ctx["expect_speech"] = (
            False
            if not ctx["expect_audio"] or state.get("sound_mode") in ("纯音乐后期贴回", "无声")
            else bool(all_dlgs or state.get("sound_mode") in ("用角色预装干声说新台词", "原生配音"))
        )
        if ctx["expect_speech"] and all_dlgs:
            ctx["expected_dialogue"] = "\n".join(all_dlgs)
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
            ctx["source_clip_local"] = shot.get("source_clip_local")
            ctx["remote_url"] = shot.get("result_url") if chosen_key == "generated_local_path" else shot.get("uploaded_clip_url")
            ctx["speakers"] = list(shot.get("speakers") or [])
            ctx["dialogue_mode"] = str(shot.get("dialogue_mode") or (shot.get("shot_spec") or {}).get("dialogue_mode") or "spoken")

            is_source_inspection = (source_kind == "source") or (chosen_key == "source_clip_local")
            if is_source_inspection:
                # Inspecting original template/reference source clip: skip replacement rubric & replacement character refs!
                shot_rubric = None
                ctx["qc_rubric"] = shot_rubric
                ctx["expect_audio"] = None
                ctx["expect_speech"] = None
                ctx["expected_dialogue"] = ""
                ctx["expected_visual"] = str(shot.get("visual_summary") or "").strip()[:900]
                ctx["ref_images"] = []
                return chosen, ctx

            spec = shot.get("shot_spec")
            if isinstance(spec, dict):
                ctx["qc_rubric"] = build_qc_rubric(shot, spec, state)
            else:
                ctx["qc_rubric"] = shot.get("qc_rubric") if isinstance(shot.get("qc_rubric"), dict) else None
            routes_map = shot.get("adapter_routes") or {}
            active_tier = str(shot.get("route_used") or "primary")
            active_route = routes_map.get(active_tier) or routes_map.get("primary") or {}
            active_params = active_route.get("params") or {}
            if "sound" in active_params:
                sound_param = active_params.get("sound")
            elif "supports_audio" in active_params:
                sound_param = active_params.get("supports_audio")
            else:
                sound_param = None
            ctx["expect_audio"] = bool(sound_param)
            shot_explicit_audio_on = bool(sound_param is True or (shot.get("shot_spec") or {}).get("audio_enabled"))
            is_silent_mv = (not shot_explicit_audio_on) and (
                (state.get("sound_mode") == "纯音乐后期贴回")
                or (sound_param is False and not str(shot.get("dialogue_text") or "").strip())
            )
            ctx["expect_speech"] = False if is_silent_mv else bool(sound_param or str(shot.get("dialogue_text") or "").strip())

            # Expected dialogue & visual from structured fields (never pull subtitle text as spoken dialogue on pure-music MV)
            sub = next((x for x in (state.get("subtitles") or []) if x.get("shot_id") == shot["shot_id"] and x.get("text")), None)
            ctx["expected_dialogue"] = (
                ""
                if is_silent_mv
                else str(shot.get("dialogue_text") or (sub.get("text") if sub else "") or "").strip()
            )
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

    # 4. Direct local file path (strictly contained to project media roots or system temp dir)
    p = Path(src_s)
    if p.exists() and p.is_file():
        if not _is_allowed_local_media_path(p):
            raise ValueError(f"Blocked local file path outside allowed media directories: {source}")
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
    expected_character_count: int | None = None,
    invoker: ModelInvoker | None = None,
) -> dict[str, Any]:
    """Inspect a video end-to-end with L0 FFmpeg technical audit + L1 multimodal video+audio analysis."""
    allowed_providers = ("auto", "", DECISION_MODEL, DECISION_ENGINE, VIDEO_MODEL, VIDEO_ENGINE, "doubao")
    if provider not in allowed_providers:
        raise ValueError(f"VideoRead 仅支持 {DECISION_ENGINE} 或 {VIDEO_ENGINE}")
    if mode not in ("qc_audit", "understand", "compare"):
        raise ValueError(f"Unsupported video_read mode: {mode!r} (expected qc_audit/understand/compare)")
    t0 = time.time()
    video_path, ctx = _resolve_video_target(run_id=run_id, source=source, source_kind=source_kind)
    if expected_character_count is not None:
        rubric_eff = dict(ctx.get("qc_rubric") or {})
        if int(expected_character_count) > 0:
            rubric_eff["expected_character_count"] = int(expected_character_count)
        else:
            rubric_eff.pop("expected_character_count", None)
        ctx["qc_rubric"] = rubric_eff
    tech = run_tech_audit(
        video_path,
        target_duration_sec=ctx.get("target_duration_sec"),
        expect_audio=ctx.get("expect_audio"),
    )

    sources = list(ctx["ref_images"]) if include_refs else []

    # Fixed offline Linux Whisper channel for spoken/dialogue verification.
    asr_res: dict[str, Any] | None = None
    low_ambient_unvoiced = (
        not bool(ctx.get("expected_dialogue"))
        and not bool(ctx.get("expect_speech"))
        and tech.get("mean_volume_db") is not None
        and float(tech["mean_volume_db"]) <= -38.0
        and (tech.get("max_volume_db") is None or float(tech["max_volume_db"]) <= -22.0)
    )
    should_run_asr = (
        invoker is None
        and not offline_fallback
        and tech.get("has_audio")
        and not tech.get("is_silent_audio")
        and not low_ambient_unvoiced
        and (
            bool(ctx.get("expected_dialogue"))
            or (bool(ctx.get("expect_speech")) if ctx.get("expect_speech") is not None else bool(ctx.get("expect_audio")))
            or mode == "understand"
            or ctx.get("target_kind") == "shot_source"
        )
    )
    if should_run_asr:
        exp_dlg_txt = str(ctx.get("expected_dialogue") or "")
        asr_lang = "zh" if len(re.findall(r"[\u4e00-\u9fff]", exp_dlg_txt)) >= 2 else None
        asr_res = transcribe_audio_local(
            video_path,
            language=asr_lang,
            expected_dialogue=exp_dlg_txt,
            max_duration_sec=tech.get("duration_sec"),
        )
        if asr_res.get("ok") and asr_res.get("text"):
            ctx["asr_transcript"] = asr_res["text"]

    analysis: dict[str, Any] | None = None
    engine_used = "fallback_keyframes"
    engine_errors: list[str] = []
    fallback_grid_path: str | None = None

    # Allow dependency injection for deterministic tests
    if invoker is not None:
        ctx["ref_labels"] = [label for label, _ in sources]
        inv_payload: dict[str, Any] = {
            "video_path": str(video_path),
            "mode": mode,
            "prompt": _build_audit_prompt(mode, ctx, tech, focus),
            "tech_checks": tech,
            "ref_images": [source for _, source in sources],
        }
        if mode == "compare" and ctx.get("source_clip_local"):
            inv_payload["source_clip_local"] = ctx["source_clip_local"]
        analysis = invoker(inv_payload)
        engine_used = "custom_invoker"
    elif not offline_fallback:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # In compare mode, attach source_clip_local keyframe strip so VLM truly compares generated vs original motion/composition
            if mode == "compare" and ctx.get("source_clip_local"):
                src_clip_p = Path(str(ctx["source_clip_local"]))
                if src_clip_p.exists() and src_clip_p.resolve() != video_path.resolve():
                    try:
                        cmp_grid = tdir / "source_clip_compare_grid.jpg"
                        _build_hd_keyframe_grid(src_clip_p, cmp_grid, max_frames=6)
                        sources = [("原片参考视频关键帧序列（动作与镜位节奏基准）", str(cmp_grid)), *sources]
                    except Exception as cmp_exc:
                        engine_errors.append(f"source_clip_compare_grid: {cmp_exc}")
            ref_images = _prepare_audit_images(sources, tdir, engine_errors)
            ctx["ref_labels"] = [label for label, _ in ref_images]
            want_decision = (
                provider in (DECISION_MODEL, DECISION_ENGINE)
                or (provider in ("auto", "") and mode == "qc_audit")
            )
            want_doubao = provider in ("auto", "", VIDEO_MODEL, VIDEO_ENGINE, "doubao")

            # One original request per explicit review task. Unknown results,
            # known rejection and invalid completed output never select a new
            # model or silently downgrade to a technical-only report.
            if want_decision:
                analysis = _call_gemini_decision_audit(video_path, tdir, ref_images, ctx, tech, focus)
                engine_used = VIDEO_ENGINE+':decision_rubric'
            elif want_doubao:
                prompt_text = _build_audit_prompt(mode, ctx, tech, focus)
                video_url = _inline_video_url(
                    video_path, tdir, tech["duration_sec"], tech.get("width", 0), tech.get("height", 0),
                    fps=float(tech.get("fps") or 0.0))
                analysis = _call_doubao_video_understand(video_url, prompt_text, ref_images)
                engine_used = VIDEO_ENGINE
            if not isinstance(analysis, dict) or analysis.get('verdict') not in {'pass','warn','fail'}:
                raise _invalid_review_result('MissingReviewVerdict')

            if analysis is not None:
                if asr_res and asr_res.get("ok"):
                    heard_txt = _meaningful_asr_text(asr_res.get("text", ""))
                    match_info = score_dialogue_match(ctx.get("expected_dialogue", ""), heard_txt)
                    prev_aud = analysis.get("audio_and_lipsync") if isinstance(analysis.get("audio_and_lipsync"), dict) else {}
                    native_prob = prev_aud.get("native_audio_match_prob")
                    lip_prob = prev_aud.get("lipsync_natural_prob")
                    extra_native = (
                        f" + 模型估计对白一致 {int(round(native_prob * 100))}%"
                        if isinstance(native_prob, (int, float))
                        else ""
                    )
                    analysis["audio_and_lipsync"] = {
                        **prev_aud,
                        "has_speech": bool(heard_txt),
                        "heard_transcript": heard_txt,
                        "asr_engine": asr_res.get("engine"),
                        "asr_segments": [
                            seg for seg in (asr_res.get("segments") or [])
                            if isinstance(seg, dict) and _meaningful_asr_text(seg.get("text", ""))
                        ],
                        "dialogue_match_ratio": match_info["match_ratio"],
                        "matches_expected_dialogue": (
                            match_info["matches"]
                            if match_info["matches"] is not None
                            else prev_aud.get("matches_expected_dialogue")
                        ),
                        "lipsync_quality": (
                            f"本地 Whisper ASR 已听验（台词匹配率 {int((match_info['match_ratio'] or 0)*100)}%{extra_native}）"
                            if match_info["match_ratio"] is not None
                            else (f"本地 Whisper ASR 已听验（检测到清晰语音{extra_native}）" if heard_txt else "本地 Whisper ASR 未检出有效人声对白")
                        ),
                    }
                    if lip_prob is not None:
                        analysis["audio_and_lipsync"]["lipsync_natural_prob"] = lip_prob
                    stage_readout_msg = (
                        _detect_stage_direction_readout(heard_txt, str(ctx.get("title") or ""), str(ctx.get("expected_dialogue") or ""))
                        if mode != "understand" and ctx.get("target_kind") != "post_output"
                        else None
                    )
                    if stage_readout_msg:
                        analysis.setdefault("issues", []).append({
                            "time_range": "full",
                            "category": "audio",
                            "severity": "blocker",
                            "description": stage_readout_msg,
                        })
                        analysis["verdict"] = "fail"
                        if not analysis.get("repair_suggestion"):
                            analysis["repair_suggestion"] = stage_readout_msg
                    if ctx.get("expected_dialogue") and match_info["matches"] is False:
                        m_ratio = float(match_info.get("match_ratio") or 0.0)
                        severe_mismatch = m_ratio < 0.25 and mode != "understand"
                        msg_asr = f"ASR 实听台词与预期偏离较大（匹配率 {int(m_ratio * 100)}%）：实听「{heard_txt[:60]}」"
                        analysis.setdefault("issues", []).append({
                            "time_range": "full",
                            "category": "audio",
                            "severity": "blocker" if severe_mismatch else "warn",
                            "description": msg_asr,
                        })
                        if severe_mismatch:
                            analysis["verdict"] = "fail"
                            if not analysis.get("repair_suggestion"):
                                analysis["repair_suggestion"] = msg_asr
                        elif analysis.get("verdict") == "pass" and mode != "understand":
                            analysis["verdict"] = "warn"
                            if not analysis.get("repair_suggestion"):
                                analysis["repair_suggestion"] = msg_asr
                elif engine_used != DECISION_ENGINE:
                    analysis["audio_and_lipsync"] = {
                        "has_speech": None, "heard_transcript": "", "matches_expected_dialogue": None,
                        "lipsync_quality": "未听验台词及口型同步，仅检查音轨技术指标",
                    }
                    for note in analysis.get("timeline_notes") or []:
                        if isinstance(note, dict):
                            note["audio"] = "未听验"

    # Fallback: high-res 1fps keyframe grid so vision-capable director can still inspect visually
    if analysis is None:
        rdir = run_dir_of(run_id) if run_id else (RUNS_ROOT / "_scratch_qc")
        grid_dir = rdir / "qc"
        safe_tag = re.sub(r"[^0-9A-Za-z_-]+", "_", ctx.get("shot_id") or video_path.stem)[:40]
        grid_dst = grid_dir / f"vread_{safe_tag}_{int(time.time())}.jpg"
        grid_meta = _build_hd_keyframe_grid(video_path, grid_dst, max_frames=9)
        fallback_grid_path = grid_meta["grid_path"]
        tech_verdict = "fail" if tech["blockers"] else "warn"
        fallback_audio: dict[str, Any] = {
            "has_speech": None,
            "heard_transcript": "",
            "matches_expected_dialogue": None,
            "lipsync_quality": "音频轨正常有声" if (tech["has_audio"] and not tech["is_silent_audio"]) else "无音轨或静音",
        }
        fallback_asr_issues: list[dict[str, Any]] = []
        if asr_res and asr_res.get("ok"):
            heard_txt = _meaningful_asr_text(asr_res.get("text", ""))
            match_info = score_dialogue_match(ctx.get("expected_dialogue", ""), heard_txt)
            fallback_audio = {
                "has_speech": bool(heard_txt),
                "heard_transcript": heard_txt,
                "asr_engine": asr_res.get("engine"),
                "asr_segments": [
                    seg for seg in (asr_res.get("segments") or [])
                    if isinstance(seg, dict) and _meaningful_asr_text(seg.get("text", ""))
                ],
                "dialogue_match_ratio": match_info["match_ratio"],
                "matches_expected_dialogue": match_info["matches"],
                "lipsync_quality": (
                    f"本地 Whisper ASR 已听验（台词匹配率 {int((match_info['match_ratio'] or 0)*100)}%）"
                    if match_info["match_ratio"] is not None
                    else ("本地 Whisper ASR 已听验（检测到清晰语音）" if heard_txt else "本地 Whisper ASR 未检出有效人声对白")
                ),
            }
            stage_readout_fb = (
                _detect_stage_direction_readout(heard_txt, str(ctx.get("title") or ""), str(ctx.get("expected_dialogue") or ""))
                if mode != "understand" and ctx.get("target_kind") != "post_output"
                else None
            )
            if stage_readout_fb:
                fallback_asr_issues.append({
                    "time_range": "full",
                    "category": "audio",
                    "severity": "blocker",
                    "description": stage_readout_fb,
                })
                tech_verdict = "fail"
            if ctx.get("expected_dialogue") and match_info["matches"] is False:
                m_ratio = float(match_info.get("match_ratio") or 0.0)
                severe_fb = m_ratio < 0.25 and mode != "understand"
                msg_fb = f"ASR 实听台词与预期偏离较大（匹配率 {int(m_ratio * 100)}%）：实听「{heard_txt[:60]}」"
                fallback_asr_issues.append({
                    "time_range": "full",
                    "category": "audio",
                    "severity": "blocker" if severe_fb else "warn",
                    "description": msg_fb,
                })
                if severe_fb:
                    tech_verdict = "fail"
        analysis = {
            "verdict": tech_verdict,
            "summary": (
                f"技术体检完成（{'存在阻断项' if tech_verdict == 'fail' else '已提取高清关键帧待看图复核'}）"
            ),
            "overall_description": "外部视频理解通道暂不可用，已自动回退为 FFmpeg 技术体检 + 1fps 高清关键帧序列供导演亲自看图验收。",
            "visual_consistency": {"score": None, "character_match": "待导演结合关键帧图复核", "style_match": "待复核", "text_or_watermark_glitches": "待复核"},
            "motion_and_camera": {"score": None, "camera_movement": "待复核", "continuity": "待复核"},
            "audio_and_lipsync": fallback_audio,
            "timeline_notes": [{"time_range": f"{ts}s", "visual": "见高清关键帧网格对应格子", "audio": "-"} for ts in grid_meta["timestamps_sec"]],
            "issues": [
                {"time_range": "full", "category": "tech", "severity": "blocker", "description": b}
                for b in tech["blockers"]
            ]
            + [
                {"time_range": "full", "category": "tech", "severity": "warn", "description": w}
                for w in tech["warnings"]
            ]
            + fallback_asr_issues,
            "repair_suggestion": "；".join(tech["blockers"] or [x["description"] for x in fallback_asr_issues]) if (tech["blockers"] or fallback_asr_issues) else "",
        }
    else:
        # Merge deterministic L0 blockers into L1 verdict so silent/black/frozen defects are never missed
        issues = list(analysis.get("issues") or [])
        for b in tech["blockers"]:
            issues.append({"time_range": "full", "category": "tech", "severity": "blocker", "description": b})
        for w in tech["warnings"]:
            issues.append({"time_range": "full", "category": "tech", "severity": "warn", "description": w})
        analysis["issues"] = issues
        if tech["blockers"] and analysis.get("verdict") != "fail":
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
        "audio_evidence": "asr" if (asr_res and asr_res.get("ok") and _meaningful_asr_text(asr_res.get("text", ""))) else "technical_only",
        "asr_error": asr_res.get("error") if asr_res and not asr_res.get("ok") else None,
    }
    if ctx.get("is_post_output"):
        report["audio_expectation"] = {
            "expect_audio": ctx["expect_audio"],
            "expect_speech": ctx["expect_speech"],
            "source": ctx["audio_expectation_source"],
            "plan_version": ctx["audio_expectation_plan_version"],
        }
    if isinstance(analysis.get("decision_scores"), dict):
        report["decision_scores"] = analysis["decision_scores"]
    if isinstance(analysis.get("decision_usage"), dict):
        report["decision_usage"] = analysis["decision_usage"]

    if engine_used in (VIDEO_ENGINE, VIDEO_ENGINE+':decision_rubric'):
        report["audit_scope"] = (
            "视频画面评估、FFmpeg 音轨技术检查与 ASR 台词转写核对，口型同步未独立实测"
            if report["audio_evidence"] == "asr"
            else "视频画面评估与 FFmpeg 音轨技术检查，未听验台词及口型同步"
        )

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
                            active = (
                                sh.get("source_clip_local")
                                if sh.get("shot_state") == "reuse_clean"
                                else (sh.get("generated_local_path") or sh.get("source_clip_local"))
                            )
                            if active and str(Path(active).resolve()) == report["video_path"]:
                                sh["latest_qc_report"] = summary
                            break
                live["updated_at"] = _now_iso()
                save_run_state(live)
        except FileNotFoundError:
            pass

    return report
