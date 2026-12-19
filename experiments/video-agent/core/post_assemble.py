"""Universal v2 FFmpeg Post-Assembly Sandbox Engine (✦0 credits).

Supports ALL 6 editing presets from ``editing_presets.json``:
  1. edit_mv_beat_sync          (micro-speed beat alignment + muted video + aligned BGM)
  2. edit_kichiku_punch         (trim + flash-white transitions + 3-track ducking + SFX cues + kichiku top bold subtitles)
  3. edit_comic_drama_landscape (preserve duration + dialogue ducking -14dB + comic bottom subtitles)
  4. edit_douyin_hook_frame     (16:9 centered inside 9:16 + yellow/black top hook banner + bottom subtitles + loudnorm)
  5. edit_suspense_cctv         (vignette + subtle VHS noise + CCTV timestamp badge + deep -16dB ducking + red alert subtitles)
  6. edit_clean_draft_fast      (fast clean stitch, no hard subtitles or FX)

Subtitle rendering strategy:
  - Always writes standard ``.ass`` and ``.srt`` files alongside the MP4.
  - On Linux/cloud sandboxes with ``libass`` (``subtitles`` filter), burns ``.ass`` natively.
  - Linux uses the installed CJK font and drawtext for persistent banners and badges.
"""

from __future__ import annotations

from functools import lru_cache
import json
import math
import os
import shutil
import re
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import Any

from shared import process, telemetry as obs
from shared.runtime_config import value as configured
from shared.errors import Failure,OperationError
from shared.post_audio import input_paths as post_audio_input_paths

from .loader import load_shared_assets
from .media_ops import probe_media, sha256_file
from .post_audio import resolve_audio, resolve_sfx
from .subtitle_timing import (
    MAX_SHOT_TURNS, MAX_SUBTITLES, _align_subtitle_turns, _same_take, _shot_asr_cues, _split_and_clean_subtitle_entries,
    _check_subtitle_entries, _strip_subtitle_speaker_prefix, _subtitle_origin, _whole_shot_subtitles,
)
from .orchestrator import audit_ref_sources, _recompute_summary, _run_state_lock, load_run_state, run_dir_of, save_run_state

def _run_ffmpeg(args: list[str]) -> None:
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1",
               *args[:-1], "-threads", "1", args[-1]]
    try:
        r = process.run_child(command, timeout=3600, output_limit=configured("CLI_MAX_OUTPUT_BYTES"))
    except (process.OutputLimitExceeded, subprocess.TimeoutExpired) as error:
        raise OperationError(Failure("assemble_ffmpeg_failed", "合片处理超时或诊断输出超过上限",
                                     "composition", "检查素材和合成配置")) from error
    if r.returncode != 0:
        obs.capture('ffmpeg.assemble','output',{'stderr':r.stderr[-900:].decode(errors='replace')})
        raise OperationError(Failure('assemble_ffmpeg_failed',f'成片合成时 FFmpeg 退出（代码 {r.returncode}）',
                                     'composition','使用排查编号检查素材、编码或合成配置'))


@lru_cache(maxsize=2)
def _ffmpeg_filters(binary: str, identity: tuple[int, ...]) -> frozenset[str]:
    result = subprocess.run([binary, "-hide_banner", "-filters"], capture_output=True,
                            text=True, check=True, timeout=10)
    return frozenset(fields[1] for line in result.stdout.splitlines()
                     if len(fields := line.split()) >= 3 and len(fields[0]) == 3)


def _ffmpeg_has_filter(name: str) -> bool:
    binary = shutil.which("ffmpeg")
    if not binary:
        return False
    stat = os.stat(binary)
    return name in _ffmpeg_filters(binary, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))


def _ffmpeg_filter_path(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("[", "\\[").replace("]", "\\]")


def _system_text_font() -> Path | None:
    try:
        font = subprocess.run(["fc-match", "-f", "%{file}\\n%{lang}", ":lang=zh-cn:style=Bold"],
                              capture_output=True, text=True, check=True, timeout=5).stdout.splitlines()
        if len(font) >= 2 and any(tag.startswith("zh") for tag in font[1].split("|")):
            path = Path(font[0])
            if path.is_file():
                return path
        return None
    except (FileNotFoundError,OSError,subprocess.SubprocessError):return None


def _ms_to_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    cs = (ms % 1000) // 10
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _ms_to_srt_time(ms: int) -> str:
    ms = max(0, int(ms))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    rem = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def _hex_to_ass_bgr(hex_color: str) -> str:
    c = hex_color.lstrip("#")
    if len(c) != 6:
        return "&H00FFFFFF"
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H00{b}{g}{r}"


def write_subtitle_files(
    subtitles: list[dict[str, Any]],
    style: dict[str, Any] | None,
    width: int,
    height: int,
    out_ass: Path,
    out_srt: Path,
) -> None:
    primary = _hex_to_ass_bgr((style or {}).get("primary_color", "#FFFFFF"))
    outline = _hex_to_ass_bgr((style or {}).get("stroke_color", "#000000"))
    stroke_w = int((style or {}).get("stroke_width", 4))
    pos = (style or {}).get("position", "底部常规区")
    alignment = 8 if "顶部" in pos else (5 if "中上" in pos else 2)
    font_size = max(24, int(height * (0.065 if "鬼畜" in (style or {}).get("name", "") else 0.048)))
    font_name = (style or {}).get("font_family", "PingFang SC")

    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font_name},{font_size},{primary},&H000000FF,{outline},&H64000000,-1,0,0,0,100,100,0,0,1,{stroke_w},1,{alignment},36,36,36,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    srt_lines: list[str] = []
    for idx, sub in enumerate(subtitles, start=1):
        st_ms = int(sub["start_ms"])
        en_ms = int(sub["end_ms"])
        raw_txt = str(sub["text"])
        # Escape ASS override braces so literal { } render cleanly instead of corrupting ASS styling
        txt = raw_txt.replace("{", r"\{").replace("}", r"\}").replace("\n", "\\N")
        ass_lines.append(f"Dialogue: 0,{_ms_to_ass_time(st_ms)},{_ms_to_ass_time(en_ms)},Default,,0,0,0,,{txt}")
        srt_lines.append(f"{idx}\n{_ms_to_srt_time(st_ms)} --> {_ms_to_srt_time(en_ms)}\n{raw_txt}\n")

    out_ass.write_text("\n".join(ass_lines) + "\n", encoding="utf-8")
    out_srt.write_text("\n".join(srt_lines), encoding="utf-8")


def _resolve_real_sfx_path(cue: dict[str, Any], sfx_catalog: dict[str, dict[str, Any]]) -> Path | None:
    """Resolve a real local audio file for an SFX cue; return None when missing (never synthesize sine-wave beeps!)."""
    return resolve_sfx(cue, sfx_catalog)


def _probe_audio_levels(
    src_media: Path,
    trim_ms: tuple[int, int] | None = None,
    max_duration_sec: float | None = None,
) -> tuple[float | None, float | None]:
    """Return ``(mean_volume_db, max_volume_db)`` for ``src_media`` via FFmpeg volumedetect."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-threads", "1", "-filter_threads", "1"]
    if trim_ms:
        dur_s = max(0.2, (trim_ms[1] - trim_ms[0]) / 1000.0)
        if max_duration_sec is not None and max_duration_sec > 0:
            dur_s = min(dur_s, float(max_duration_sec))
        cmd += ["-ss", f"{trim_ms[0] / 1000.0:.3f}", "-t", f"{dur_s:.3f}", "-i", str(src_media)]
    elif max_duration_sec is not None and max_duration_sec > 0:
        cmd += ["-t", f"{float(max_duration_sec):.3f}", "-i", str(src_media)]
    else:
        cmd += ["-i", str(src_media)]
    cmd += ["-vn", "-af", "volumedetect", "-f", "null", "-"]
    try:
        result = process.run_child(cmd, timeout=20, output_limit=configured("CLI_MAX_OUTPUT_BYTES"))
        if result.returncode:
            return None, None
        output = result.stderr.decode(errors="replace")
        m_mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", output)
        m_max = re.search(r"max_volume:\s*([-\d.]+)\s*dB", output)
        mean_db = float(m_mean.group(1)) if m_mean else None
        max_db = float(m_max.group(1)) if m_max else None
        return mean_db, max_db
    except (subprocess.SubprocessError, process.OutputLimitExceeded, OSError, ValueError):
        return None, None


def _audio_has_audible_signal(
    src_media: Path,
    trim_ms: tuple[int, int] | None = None,
    floor_db: float = -65.0,
    max_duration_sec: float | None = None,
) -> bool:
    """Return True when ``src_media`` contains non-silent audio above ``floor_db`` (guards FFmpeg loudnorm against NaN on digital silence)."""
    _mean_db, max_db = _probe_audio_levels(src_media, trim_ms=trim_ms, max_duration_sec=max_duration_sec)
    if max_db is None:
        return False
    return max_db > floor_db


def _assembly_digest():
    """Bound digest reuse to unchanged files within one assembly."""
    @lru_cache(maxsize=4096)
    def read(path, identity):
        return sha256_file(path)

    def digest(path):
        stat = path.stat()
        if stat.st_size > configured("MAX_UPLOAD_BYTES"):
            return None
        return read(path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return digest


def _extract_cached_audio_levels(shot, src_video, qc_reports=None, *, run_id=None, digest_for=sha256_file):
    """Reuse a whole-file L0 measurement only for the exact rendered bytes."""
    def candidates():
        for take in reversed(shot.get("takes") or []):
            if _same_take(take.get("local_path"), src_video, run_id):
                yield take.get("l0_tech_audit")
                yield take.get("tech_audit")
                yield (take.get("qc_report") or {}).get("tech_checks")
                break
        for report in reversed(qc_reports or []):
            if (report.get("shot_id") == shot.get("shot_id") and report.get("run_id") in (None, run_id)
                    and _same_take(report.get("video_path"), src_video, run_id)):
                yield report.get("tech_checks")
                break
        latest = shot.get("latest_qc_report") or {}
        if _same_take(latest.get("video_path"), src_video, run_id):
            yield latest.get("tech_checks")
        if _same_take(shot.get("generated_local_path"), src_video, run_id):
            for key in ("l0_tech_audit", "tech_audit", "latest_tech_audit"):
                yield shot.get(key)

    digest = None
    size = src_video.stat().st_size
    if size > configured("MAX_UPLOAD_BYTES"):
        return None
    for audit in candidates():
        if not isinstance(audit, dict) or not audit.get("media_sha256") or audit.get("file_size_bytes") != size:
            continue
        mean, peak = audit.get("mean_volume_db"), audit.get("max_volume_db")
        if not all(type(x) in (int, float) and math.isfinite(x) for x in (mean, peak)):
            continue
        digest = digest or digest_for(src_video)
        if digest == audit["media_sha256"]:
            return mean, peak
    return None


def _should_apply_clip_loudnorm(
    src_media: Path,
    trim_ms: tuple[int, int] | None = None,
    max_duration_sec: float | None = None,
    *,
    is_silent_or_ambient_shot: bool = False,
    cached_audio_levels: tuple[float, float] | None = None,
) -> bool:
    """Guard per-clip loudnorm so near-silent/ambient shots (e.g. -42 dB room tone) are never boosted by +25 dB."""
    if is_silent_or_ambient_shot:
        return False
    if cached_audio_levels is not None and trim_ms is None and max_duration_sec is None:
        mean_db, max_db = cached_audio_levels
    else:
        mean_db, max_db = _probe_audio_levels(src_media, trim_ms=trim_ms, max_duration_sec=max_duration_sec)
    if max_db is None or max_db <= -65.0:
        return False
    if mean_db is not None and mean_db <= -36.0:
        return False
    return True


def _normalize_single_clip(
    src_video: Path,
    dst_video: Path,
    target_sec: float,
    align_mode: str,
    width: int,
    height: int,
    fps: int,
    keep_audio: bool,
    transition_in: str,
    transition_out: str,
    min_speed: float,
    max_speed: float,
    trim_ms: tuple[int, int] | None = None,
    clip_loudnorm_lufs: float | None = None,
    is_silent_or_ambient_shot: bool = False,
    cached_audio_levels: tuple[float, float] | None = None,
) -> dict[str, Any]:
    info = probe_media(src_video)
    raw_actual = max(0.2, info["duration_sec"])
    actual_sec = max(0.2, (trim_ms[1] - trim_ms[0]) / 1000.0) if trim_ms else raw_actual
    speed_factor = 1.0
    out_target = actual_sec

    vf_parts: list[str] = []
    if align_mode == "微变速卡点对齐" and target_sec > 0:
        raw_speed = actual_sec / target_sec
        speed_factor = max(min_speed, min(max_speed, raw_speed))
        pts_scale = 1.0 / speed_factor
        vf_parts.append(f"setpts={pts_scale:.6f}*PTS")
        after_sec = actual_sec / speed_factor
        if after_sec + 0.02 < target_sec:
            pad_extra = (target_sec - after_sec) + 0.12
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={pad_extra:.3f}")
        out_target = target_sec
    elif align_mode == "按目标时长裁剪" and target_sec > 0:
        if actual_sec + 0.02 < target_sec:
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={(target_sec - actual_sec) + 0.1:.3f}")
        out_target = target_sec
    else:
        out_target = actual_sec

    vf_parts += [
        f"fps={fps}",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black",
        "setsar=1",
        "format=yuv420p",
    ]

    if transition_in == "淡入淡出":
        vf_parts.append("fade=t=in:st=0:d=0.22")
    elif transition_in == "闪白重音转场":
        vf_parts.append("fade=t=in:st=0:d=0.14:color=white")

    if transition_out == "淡入淡出" and out_target > 0.5:
        vf_parts.append(f"fade=t=out:st={out_target - 0.5:.3f}:d=0.5")
    elif transition_out == "闪白重音转场" and out_target > 0.25:
        vf_parts.append(f"fade=t=out:st={out_target - 0.16:.3f}:d=0.16:color=white")

    cmd = ["-ss", f"{trim_ms[0] / 1000.0:.3f}", "-t", f"{actual_sec:.3f}", "-i", str(src_video)] if trim_ms else ["-i", str(src_video)]
    if keep_audio:
        if info["has_audio"]:
            atempo = max(0.5, min(2.0, speed_factor))
            af_parts: list[str] = []
            if abs(atempo - 1.0) > 0.01:
                af_parts.append(f"atempo={atempo:.4f}")
            af_parts.append("aresample=48000")
            # Per-clip dialogue loudness leveling across cuts (skip on digital silence & low-level ambient noise floors)
            used_seconds = out_target * atempo
            probe_dur = used_seconds if used_seconds < actual_sec - 0.001 else None
            if clip_loudnorm_lufs is not None and _should_apply_clip_loudnorm(
                src_video,
                trim_ms,
                max_duration_sec=probe_dur,
                cached_audio_levels=cached_audio_levels,
                is_silent_or_ambient_shot=is_silent_or_ambient_shot,
            ):
                af_parts.append(f"loudnorm=I={float(clip_loudnorm_lufs):.1f}:TP=-2.0:LRA=11")
            # Pad audio with silence to match tpad-extended video duration so concat never drifts A/V sync
            af_parts.append(f"apad=whole_dur={out_target:.3f}")
            # 25ms head/tail audio micro-fades to prevent cut clicks/pops
            fade_d = min(0.025, out_target / 4.0)
            if fade_d >= 0.005:
                af_parts.append(f"afade=t=in:st=0:d={fade_d:.3f}")
                af_parts.append(f"afade=t=out:st={max(0.0, out_target - fade_d):.3f}:d={fade_d:.3f}")
            af = ",".join(af_parts)
            cmd += ["-vf", ",".join(vf_parts), "-af", af, "-t", f"{out_target:.3f}", "-c:v", "libx264", "-crf", "20", "-preset", "fast", "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k", str(dst_video)]
        else:
            # Generate silent stereo audio track so concat keeps audio stream intact
            cmd += [
                "-f",
                "lavfi",
                "-i",
                f"anullsrc=r=48000:cl=stereo:d={out_target:.3f}",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                ",".join(vf_parts),
                "-t",
                f"{out_target:.3f}",
                "-c:v",
                "libx264",
                "-crf",
                "20",
                "-preset",
                "fast",
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-b:a",
                "192k",
                str(dst_video),
            ]
    else:
        cmd += ["-an", "-vf", ",".join(vf_parts), "-t", f"{out_target:.3f}", "-c:v", "libx264", "-crf", "20", "-preset", "fast", str(dst_video)]

    _run_ffmpeg(cmd)
    out_dur = probe_media(dst_video)["duration_sec"]
    return {
        "src": str(src_video),
        "actual_sec": round(actual_sec, 3),
        "target_sec": round(out_target, 3),
        "speed_factor": round(speed_factor, 3),
        "out_sec": round(out_dur, 3),
        "transition_in": transition_in,
        "transition_out": transition_out,
    }


def _build_final_contact_sheet(
    final_mp4: Path,
    shot_windows: list[tuple[str, float, float]],
    final_w: int,
    final_h: int,
    out_jpg: Path,
) -> None:
    """Sample 3 frames (20%/50%/80%) per shot directly from final rendered MP4 (shows 9:16 hook banner, subtitles & FX)."""
    total_dur = max(0.3, probe_media(final_mp4)["duration_sec"])
    tile_w, tile_h = (180, 320) if final_h > final_w else (320, 180)
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        strips: list[Path] = []
        for label, start_s, dur_s in shot_windows:
            frames = []
            for i, frac in enumerate((0.20, 0.50, 0.80)):
                ts = max(0.05, min(total_dur - 0.08, start_s + max(0.15, dur_s) * frac))
                fp = tdir / f"{label}_{i}.jpg"
                _run_ffmpeg(
                    [
                        "-ss",
                        f"{ts:.2f}",
                        "-i",
                        str(final_mp4),
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=black",
                        str(fp),
                    ]
                )
                frames.append(fp)
            strip = tdir / f"{label}_strip.jpg"
            _run_ffmpeg(["-i", str(frames[0]), "-i", str(frames[1]), "-i", str(frames[2]), "-filter_complex", "hstack=inputs=3", str(strip)])
            strips.append(strip)
        if len(strips) == 1:
            out_jpg.write_bytes(strips[0].read_bytes())
        else:
            args: list[str] = []
            for s in strips:
                args += ["-i", str(s)]
            args += ["-filter_complex", f"vstack=inputs={len(strips)}", str(out_jpg)]
            _run_ffmpeg(args)


def post_assemble(
    run_id: str,
    editing_preset_id: str | None = None,
    bgm_override: str | None = None,
    hook_title: str | None = None,
    subtitles_override: list[dict[str, Any]] | None = None,
    profile_resolution: str | None = None,
    fallback_to_source_clips: bool = False,
) -> dict[str, Any]:
    """Assemble final MP4 using the selected v2 editing preset (✦0 credits)."""
    state = load_run_state(run_id)
    from shared.script_contract import require_current_takes
    require_current_takes(state)
    raw_subtitles = subtitles_override if subtitles_override is not None else state.get("subtitles") or []
    _check_subtitle_entries(raw_subtitles)
    digest_for = _assembly_digest()
    post_audio_input_paths(state)
    shared = load_shared_assets()
    preset_id = editing_preset_id or state.get("editing_preset_id") or "edit_mv_beat_sync"
    if preset_id not in shared["editing_presets"]:
        raise ValueError(f"Unknown editing_preset_id: {preset_id}")
    preset = shared["editing_presets"][preset_id]
    pa = state["post_assembly"]

    eff_res = str(profile_resolution or state.get("resolution") or "720p").strip().lower()
    if eff_res not in ("480p", "720p", "1080p"):
        raise ValueError(f"Unsupported profile_resolution: {eff_res!r} (expected one of 480p, 720p, 1080p)")
    profile_resolution = eff_res

    align_mode = pa["duration_align_mode"] if preset["duration_align_mode"] == "inherit_template" else preset["duration_align_mode"]
    if pa["duration_align_mode"] == "保留生成原时长" and pa.get("speed_bounds") == {"min_speed_factor": 1.0, "max_speed_factor": 1.0}:
        align_mode = "保留生成原时长"
    mix_rule = pa["audio_mix_rule"] if preset["audio_mix"]["mix_rule"] == "inherit_template" else preset["audio_mix"]["mix_rule"]
    sub_style_ref = preset.get("dialogue_subtitle_style_ref") or preset.get("subtitle_style_ref")
    sub_style = shared["subtitles"].get(sub_style_ref) if sub_style_ref else None
    wrapper_mode = preset.get("wrapper_mode", "none")

    # Target base canvas size supporting 480p / 720p / 1080p across all aspect ratios
    ar_dims_1080 = {
        "16:9": (1920, 1080),
        "9:16": (1080, 1920),
        "4:3": (1440, 1080),
        "3:4": (1080, 1440),
        "1:1": (1080, 1080),
        "21:9": (2268, 972),
    }
    ar_dims_720 = {
        "16:9": (1280, 720),
        "9:16": (720, 1280),
        "4:3": (960, 720),
        "3:4": (720, 960),
        "1:1": (720, 720),
        "21:9": (1512, 648),
    }
    ar_dims_480 = {
        "16:9": (854, 480),
        "9:16": (480, 854),
        "4:3": (640, 480),
        "3:4": (480, 640),
        "1:1": (512, 512),
        "21:9": (1008, 432),
    }
    ar_key = state.get("aspect_ratio", "16:9")
    dims_table = ar_dims_1080 if profile_resolution == "1080p" else (ar_dims_720 if profile_resolution == "720p" else ar_dims_480)
    base_w, base_h = dims_table.get(ar_key, (1280, 720) if profile_resolution == "720p" else ((1920, 1080) if profile_resolution == "1080p" else (854, 480)))
    fps = 24

    rdir = run_dir_of(run_id)
    out_dir = rdir / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = out_dir / f"{run_id}_{preset_id}_{profile_resolution}.mp4"
    out_sheet = out_dir / f"{run_id}_{preset_id}_{profile_resolution}_sheet.jpg"
    out_ass = out_dir / f"{run_id}_{preset_id}_{profile_resolution}.ass"
    out_srt = out_dir / f"{run_id}_{preset_id}_{profile_resolution}.srt"

    t_seq_map = {x["shot_id"]: x for x in pa.get("video_sequence", [])}
    active_shots = [s for s in state["video_shots"] if s["shot_state"] != "skip"]
    if not active_shots:
        raise OperationError(Failure('assemble_no_shots','所有镜头都设置为跳过，无法合成','input_validation','至少保留一个有素材的镜头'))

    keep_clip_audio = mix_rule in ("人声压低背景音", "等音量叠加")
    min_sp = float(preset.get("speed_bounds", {}).get("min_speed_factor", 0.75))
    max_sp = float(preset.get("speed_bounds", {}).get("max_speed_factor", 1.35))
    tp = preset.get("transition_policy", {})

    shot_reports: list[dict[str, Any]] = []
    shot_start_ms_map: dict[str, int] = {}

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        norm_clips: list[tuple[str, Path]] = []
        cursor_ms = 0

        for idx, shot in enumerate(active_shots):
            sid = shot["shot_id"]
            if shot["shot_state"] == "reuse_clean":
                src = Path(shot["source_clip_local"]) if shot.get("source_clip_local") else None
            else:
                gen = shot.get("generated_local_path")
                if gen and Path(gen).exists():
                    src = Path(gen)
                elif fallback_to_source_clips and shot.get("source_clip_local") and Path(shot["source_clip_local"]).exists():
                    src = Path(shot["source_clip_local"])
                else:
                    src = None
            if src is None or not src.exists():
                raise FileNotFoundError(f"Missing media file for shot {sid} (state={shot['shot_state']})")

            t_cfg = t_seq_map.get(sid, {})
            target_sec = float(t_cfg.get("target_duration_ms", shot["duration_sec"] * 1000)) / 1000.0
            t_in = tp.get("opening", "淡入淡出") if idx == 0 else t_cfg.get("transition_in", tp.get("middle_default", "硬切"))
            t_out = tp.get("ending", "淡入淡出") if idx == len(active_shots) - 1 else t_cfg.get("transition_out", tp.get("middle_default", "硬切"))
            if preset_id in ("edit_comic_drama_landscape", "edit_douyin_hook_frame"):
                # The loader maps twist_cue to climax_accent. A hero shot alone is not a twist.
                shot_spec = shot.get("shot_spec")
                specs = (t_cfg, shot, shot_spec) if isinstance(shot_spec, dict) else (t_cfg, shot)
                twist = any(
                    spec.get(key) in (True, "闪白重音转场")
                    for spec in specs for key in ("twist_cue", "climax_punchline", "punchline_cue")
                )
                if any(spec.get("transition_in") == "闪白重音转场" for spec in specs):
                    t_in = "闪白重音转场"
                elif idx > 0 and twist and t_in == "硬切":
                    t_in = tp.get("climax_accent", t_in)
                if any(spec.get("transition_out") == "闪白重音转场" for spec in specs):
                    t_out = "闪白重音转场"
            elif shot.get("importance") == "核心高光" and tp.get("climax_accent") == "闪白重音转场" and idx > 0:
                t_in = "闪白重音转场"

            norm_p = tdir / f"norm_{idx:02d}_{sid}.mp4"
            trim_ms = None
            if (shot["shot_state"] == "reuse_clean" or (fallback_to_source_clips and not shot.get("generated_local_path"))):
                t_in_ms = t_cfg.get("source_trim_start_ms", shot.get("source_trim_start_ms"))
                t_out_ms = t_cfg.get("source_trim_end_ms", shot.get("source_trim_end_ms"))
                if t_in_ms is not None and t_out_ms is not None:
                    src_dur_ms = int(round(float(probe_media(src).get("duration_sec") or 0.0) * 1000))
                    ti, to = int(round(float(t_in_ms))), int(round(float(t_out_ms)))
                    # Only apply clip-relative trims (ignore cumulative reference-video offsets that exceed clip length)
                    if 0 <= ti < to <= (src_dur_ms + 250) and (to - ti) < (src_dur_ms - 150):
                        trim_ms = (ti, to)
            audio_mix_cfg = preset.get("audio_mix") or {}
            if "loudnorm_lufs" in audio_mix_cfg:
                raw_preset_lufs = audio_mix_cfg["loudnorm_lufs"]
            else:
                raw_preset_lufs = -16.0
            any_shot_has_dialogue = any(
                bool(str(s_chk.get("dialogue_text") or "").strip())
                for s_chk in active_shots
            )
            shot_has_spoken = bool(
                str(shot.get("dialogue_text") or "").strip()
                or shot.get("speakers")
                or shot.get("ref_audios")
            )
            shot_is_ambient_only = (
                any_shot_has_dialogue
                and not shot_has_spoken
                and shot.get("shot_state") == "generate"
                and not bool(shot.get("native_bgm"))
            )
            clip_level_lufs = (
                float(raw_preset_lufs)
                if (keep_clip_audio and raw_preset_lufs is not None and not shot_is_ambient_only)
                else None
            )
            sinfo = _normalize_single_clip(
                src_video=src,
                dst_video=norm_p,
                target_sec=target_sec,
                align_mode=align_mode,
                width=base_w,
                height=base_h,
                fps=fps,
                keep_audio=keep_clip_audio,
                transition_in=t_in,
                transition_out=t_out,
                min_speed=min_sp,
                max_speed=max_sp,
                trim_ms=trim_ms,
                clip_loudnorm_lufs=clip_level_lufs,
                is_silent_or_ambient_shot=shot_is_ambient_only,
                cached_audio_levels=(
                    _extract_cached_audio_levels(shot, src, state.get("qc_reports"), run_id=run_id, digest_for=digest_for)
                    if clip_level_lufs is not None and trim_ms is None else None
                ),
            )
            shot_start_ms_map[sid] = cursor_ms
            cursor_ms += int(round(sinfo["out_sec"] * 1000))
            shot_reports.append({"shot_id": sid, "shot_state": shot["shot_state"],
                                 "source_fallback": str(src) != str(shot.get("generated_local_path")), **sinfo})
            norm_clips.append((sid, norm_p))

        # 1. Concatenate normalized clips
        concat_txt = tdir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p}'" for _, p in norm_clips) + "\n", encoding="utf-8")
        stitched = tdir / "stitched.mp4"
        concat_cmd = ["-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:v", "libx264", "-crf", "19", "-preset", "fast", "-pix_fmt", "yuv420p"]
        if keep_clip_audio:
            concat_cmd += ["-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k"]
        else:
            concat_cmd += ["-an"]
        concat_cmd.append(str(stitched))
        _run_ffmpeg(concat_cmd)
        total_dur = probe_media(stitched)["duration_sec"]

        # 2. Visual FX & Dual-Aspect Wrapper (e.g. 9:16 Douyin Hook Frame or CCTV FX)
        video_stage = stitched
        final_w, final_h = base_w, base_h
        vfx = preset.get("visual_fx", {})

        if wrapper_mode == "16:9_centered_in_9:16" and base_w >= base_h:
            final_w, final_h = (
                (1080, 1920)
                if profile_resolution == "1080p"
                else ((720, 1280) if profile_resolution == "720p" else (540, 960))
            )
            wrapped = tdir / "wrapped_9_16.mp4"
            vf_wrap = f"scale={final_w}:-2:force_original_aspect_ratio=decrease,pad={final_w}:{final_h}:(ow-iw)/2:(oh-ih)/2:color=#0A0A0A,format=yuv420p"
            wcmd = ["-i", str(video_stage), "-vf", vf_wrap, "-c:v", "libx264", "-crf", "19", "-preset", "fast"]
            wcmd += ["-c:a", "copy"] if keep_clip_audio else ["-an"]
            wcmd.append(str(wrapped))
            _run_ffmpeg(wcmd)
            video_stage = wrapped

        if vfx.get("vignette") or vfx.get("vhs_noise"):
            fx_parts = []
            if vfx.get("vhs_noise"):
                fx_parts.append("noise=alls=8:allf=t+u")
                fx_parts.append("eq=contrast=1.08:saturation=0.72")
            if vfx.get("vignette"):
                fx_parts.append("vignette=PI/4")
            fx_vid = tdir / "vfx.mp4"
            fcmd = ["-i", str(video_stage), "-vf", ",".join(fx_parts), "-c:v", "libx264", "-crf", "19", "-preset", "fast"]
            fcmd += ["-c:a", "copy"] if keep_clip_audio else ["-an"]
            fcmd.append(str(fx_vid))
            _run_ffmpeg(fcmd)
            video_stage = fx_vid

        # 3. Subtitles and title overlays share one bounded FFmpeg pass
        subtitle_source = "explicit" if raw_subtitles else "none"
        assemble_warnings: list[str] = []
        shot_by_id = {s["shot_id"]: s for s in active_shots}
        asr_by_shot = {}
        remaining_asr = MAX_SUBTITLES
        if keep_clip_audio:
            for sr in shot_reports:
                sid = sr["shot_id"]
                cues = _shot_asr_cues(state.get("qc_reports") or [], sr, shot_by_id[sid].get("dialogue_text") or "",
                                      run_id=run_id, digest=digest_for)
                if len(cues) > remaining_asr:
                    raise ValueError("语音字幕条数超出合片处理上限，请分段处理")
                asr_by_shot[sid] = cues
                remaining_asr -= len(cues)
        # Never fabricate subtitles from internal shot titles.
        if not raw_subtitles and subtitles_override is None and preset.get("burn_subtitles_by_default") and keep_clip_audio:
            raw_subtitles = [
                {"shot_id": shot["shot_id"], "text": shot["dialogue_text"]}
                for shot in active_shots if str(shot.get("dialogue_text") or "").strip()
            ]
            if raw_subtitles:
                subtitle_source = "shot_dialogue"
            else:
                raw_subtitles = [cue for cues in asr_by_shot.values() for cue in cues]
                if raw_subtitles:
                    subtitle_source = "asr_fallback"
        # Remap shot-bound subtitles dynamically onto actual rendered clip start/duration windows so sync never drifts!
        shot_out_ms_map = {sr["shot_id"]: int(round(float(sr["out_sec"]) * 1000)) for sr in shot_reports}
        subtitles: list[dict[str, Any]] = []
        subs_by_shot: dict[str, list[dict[str, Any]]] = {}
        unscoped_subs: list[dict[str, Any]] = []
        for s_item in raw_subtitles:
            if not str(s_item.get("text") or "").strip():
                continue
            sid_s = s_item.get("shot_id")
            if sid_s:
                if sid_s in shot_start_ms_map:
                    subs_by_shot.setdefault(str(sid_s), []).append(dict(s_item))
            else:
                unscoped_subs.append(dict(s_item))
        planned_end = 0
        for sr in shot_reports:
            sid_s = sr["shot_id"]
            shot = shot_by_id[sid_s]
            planned_start = planned_end
            planned_duration = round(float(shot["duration_sec"]) * 1000)
            planned_end += planned_duration
            s_group = subs_by_shot.get(sid_s) or []
            if not s_group:
                continue
            win_start = shot_start_ms_map[sid_s]
            win_dur = max(400, shot_out_ms_map.get(sid_s, 1000))
            untimed = any(
                it.get("start_ms") is None or it.get("end_ms") is None or int(it["end_ms"]) <= int(it["start_ms"])
                for it in s_group
            )
            align = untimed or (subtitles_override is None and subtitle_source != "asr_fallback" and (
                _whole_shot_subtitles(s_group, planned_start, planned_duration)
                or _whole_shot_subtitles(s_group, win_start, win_dur)
                or _whole_shot_subtitles(s_group, 0, planned_duration)
            ))
            origin = None if align else _subtitle_origin(s_group, planned_start, planned_duration)
            mapped = []
            if subtitle_source == "asr_fallback":
                for it in s_group:
                    mapped.append({**it, "start_ms": win_start + it["start_ms"], "end_ms": win_start + it["end_ms"]})
            elif untimed:
                # Allocate an initial window per entry before splitting any multi-speaker text.
                weights = [max(1, len(_strip_subtitle_speaker_prefix(it["text"]))) for it in s_group]
                cursor = win_start + 120
                remaining = sum(weights)
                for it, weight in zip(s_group, weights):
                    end = cursor + round((win_start + win_dur - 120 - cursor) * weight / remaining)
                    mapped.append({**it, "start_ms": cursor, "end_ms": end})
                    remaining -= weight
                    cursor = end
            elif all(
                win_start <= int(it["start_ms"]) < int(it["end_ms"]) <= win_start + win_dur
                for it in s_group
            ):
                # Keep authored windows that already fit the rendered shot before splitting turns.
                mapped.extend(s_group)
            elif origin is not None:
                # An earlier edit may have shifted the entire shot. Preserve the offsets and gaps.
                for it in s_group:
                    ns = win_start + round((int(it["start_ms"]) - origin) * win_dur / planned_duration)
                    ne = win_start + round((int(it["end_ms"]) - origin) * win_dur / planned_duration)
                    mapped.append({**it, "start_ms": ns, "end_ms": ne})
            elif len(s_group) == 1:
                one = dict(s_group[0])
                one["start_ms"] = win_start + 120
                one["end_ms"] = win_start + max(350, win_dur - 120)
                mapped.append(one)
            else:
                orig_min = min(int(x.get("start_ms", 0)) for x in s_group)
                orig_max = max(int(x.get("end_ms", orig_min + 1000)) for x in s_group)
                span = max(1, orig_max - orig_min)
                for it in s_group:
                    rel_s = (int(it.get("start_ms", orig_min)) - orig_min) / span
                    rel_e = (int(it.get("end_ms", orig_max)) - orig_min) / span
                    ns = win_start + int(round(rel_s * win_dur))
                    ne = win_start + max(int(round(rel_s * win_dur)) + 250, int(round(rel_e * win_dur)))
                    mapped.append({**it, "start_ms": ns, "end_ms": min(win_start + win_dur, ne)})
            turns = _split_and_clean_subtitle_entries(
                mapped, limit=min(MAX_SHOT_TURNS, MAX_SUBTITLES - len(subtitles))
            )
            if align:
                _align_subtitle_turns(turns, shot, asr_by_shot.get(sid_s, []), win_start, win_dur)
            subtitles.extend(turns)
        subtitles.extend(_split_and_clean_subtitle_entries(unscoped_subs, limit=MAX_SUBTITLES - len(subtitles)))
        subtitles.sort(key=lambda x: int(x.get("start_ms", 0)))
        write_subtitle_files(subtitles, sub_style, final_w, final_h, out_ass, out_srt)

        if bool(preset.get("burn_subtitles_by_default")) and not subtitles:
            assemble_warnings.append("当前预设启用了默认字幕烧录，但无剧本字幕且未检测到可用 ASR 语音转写，未烧录字幕")
        if hook_title and wrapper_mode == "none":
            assemble_warnings.append("当前横屏预设不含顶部标题框（wrapper_mode=none），hook_title 仅在 9:16 标题框预设中烧录")

        burned_overlays: list[str] = []
        has_subs_to_burn = bool(subtitles) and bool(preset.get("burn_subtitles_by_default"))
        if has_subs_to_burn or wrapper_mode == "16:9_centered_in_9:16" or vfx.get("cctv_timestamp"):
            filters: list[str] = []
            if has_subs_to_burn:
                if not _ffmpeg_has_filter('subtitles'):
                    raise OperationError(Failure('assemble_text_renderer_unavailable','当前环境无法烧录成片字幕','composition','检查 FFmpeg libass 能力'))
                filters.append(f"subtitles='{_ffmpeg_filter_path(out_ass)}'")
                burned_overlays.append('libass')
            if wrapper_mode == "16:9_centered_in_9:16":
                font=_system_text_font()
                if not font or not _ffmpeg_has_filter('drawtext'):
                    raise OperationError(Failure('assemble_text_renderer_unavailable','当前环境无法烧录竖屏标题','composition','检查 FFmpeg drawtext 与中文字体'))
                title = str(hook_title or state.get("hook_title") or state["blueprint_title"]).strip()
                font_size = max(24, int(final_w * (0.052 if base_h > base_w else 0.064)))
                max_lines = 2 if base_h > base_w else 4
                for size in range(font_size, 17, -1):
                    columns = max(1, int((final_w * 0.88 - 10) / size))
                    lines = [part for line in title.splitlines() for part in textwrap.wrap(line, columns)]
                    if len(lines) <= max_lines:
                        break
                else:
                    raise ValueError("竖屏标题超出画面安全区，请缩短标题")
                hook_file = tdir / "hook_title.txt"
                hook_file.write_text("\n".join(lines), encoding="utf-8")
                filters.append("drawtext=fontfile='"+_ffmpeg_filter_path(font)+"':textfile='"+_ffmpeg_filter_path(hook_file)+
                    "':expansion=none:fontcolor=0xFFE600:fontsize="+str(size)+
                    ":borderw=5:bordercolor=black:box=1:boxcolor=0x141414AA:boxborderw=12:x=(w-text_w)/2:y=h*0.045")
                burned_overlays.append('douyin_hook_banner')
            if vfx.get('cctv_timestamp'):
                font=_system_text_font()
                if not font or not _ffmpeg_has_filter('drawtext'):
                    raise OperationError(Failure('assemble_text_renderer_unavailable','当前环境无法烧录监控时间标记','composition','检查 FFmpeg drawtext 与字体'))
                badge_file=tdir/'cctv_badge.txt';badge_file.write_text('REC ● CAM-04  '+str(state.get('blueprint_title') or '')[:18],encoding='utf-8')
                filters.append("drawtext=fontfile='"+_ffmpeg_filter_path(font)+"':textfile='"+_ffmpeg_filter_path(badge_file)+
                    "':expansion=none:fontcolor=0xFF3B30:fontsize="+str(max(16,int(final_h*0.036)))+
                    ":borderw=3:bordercolor=black:x=w*0.04:y=h*0.04")
                burned_overlays.append('cctv_timestamp')
            if filters:
                fallback_text=tdir/'text_fallback.mp4'
                command=['-i',str(video_stage),'-vf',','.join(filters),'-c:v','libx264','-crf','19','-preset','fast','-pix_fmt','yuv420p']
                command += ['-c:a','copy'] if keep_clip_audio else ['-an']
                command.append(str(fallback_text));_run_ffmpeg(command);video_stage=fallback_text

        # 4. Multi-track Audio Mix (Mute + Aligned BGM / Per-Shot BGM Segment Sync / 3-Track Ducking + Timed SFX)
        audio_availability, bgm_path, resolved_sfx = resolve_audio(
            state, preset, shared.get("audio_sfx") or {}, bgm_override=bgm_override)
        assemble_warnings.extend(audio_availability['warnings'])

        # True trim_bgm_segment sync: when shots were skipped/subsetted/reordered (or custom shots inserted) on a beat-synced MV,
        # slice each template shot's exact [timeline_start_ms, +out_sec] segment from the full BGM track and handle custom-added shots seamlessly!
        preset_skip_pol = str(preset.get("skip_shot_audio_policy") or "inherit_template").strip()
        skip_audio_policy = (
            str(pa.get("skip_shot_audio_policy") or "trim_bgm_segment")
            if preset_skip_pol in ("", "inherit_template")
            else preset_skip_pol
        )
        has_any_timeline = any(s.get("timeline_start_ms") is not None for s in active_shots)
        has_skipped_or_subset = any(s.get("shot_state") == "skip" for s in state.get("video_shots", []))
        if not has_skipped_or_subset and active_shots and has_any_timeline:
            # Detect subset variants, reordered shots, or custom shots inserted without timeline_start_ms
            expected_cursor = 0
            for sh in active_shots:
                if sh.get("timeline_start_ms") is None:
                    has_skipped_or_subset = True
                    break
                if abs(int(sh["timeline_start_ms"]) - expected_cursor) > 250:
                    has_skipped_or_subset = True
                    break
                expected_cursor = int(sh.get("timeline_end_ms") or (int(sh["timeline_start_ms"]) + int(round(float(sh["duration_sec"]) * 1000))))
        bgm_segments_used: list[dict[str, Any]] = []
        if (
            bgm_path
            and bgm_path.exists()
            and skip_audio_policy == "trim_bgm_segment"
            and has_skipped_or_subset
            and has_any_timeline
        ):
            bgm_info = probe_media(bgm_path)
            bgm_total_ms = int(round(float(bgm_info.get("duration_sec") or 0.0) * 1000))
            seg_files: list[Path] = []
            fallback_bgm_cursor_ms = 0
            for idx_seg, (sh, sr) in enumerate(zip(active_shots, shot_reports)):
                seg_dur_ms = max(200, int(round(float(sr["out_sec"]) * 1000)))
                if sh.get("timeline_start_ms") is not None:
                    bgm_start_ms = int(sh["timeline_start_ms"])
                else:
                    # Custom-added shot (no template timeline_start_ms): continue smoothly from BGM cursor (wrap if past end)
                    bgm_start_ms = fallback_bgm_cursor_ms % max(1000, bgm_total_ms) if bgm_total_ms > 0 else fallback_bgm_cursor_ms
                bgm_end_ms = min(bgm_total_ms, bgm_start_ms + seg_dur_ms) if bgm_total_ms > 0 else (bgm_start_ms + seg_dur_ms)
                if bgm_end_ms <= bgm_start_ms + 100 and bgm_total_ms > 200:
                    bgm_start_ms = 0
                    bgm_end_ms = min(bgm_total_ms, seg_dur_ms)
                if bgm_end_ms <= bgm_start_ms + 100:
                    continue
                fallback_bgm_cursor_ms = bgm_end_ms
                seg_wav = tdir / f"bgm_seg_{idx_seg:02d}.wav"
                st_s = bgm_start_ms / 1000.0
                dur_s = max(0.1, (bgm_end_ms - bgm_start_ms) / 1000.0)
                fade_d = min(0.02, dur_s / 4.0)
                _run_ffmpeg(
                    [
                        "-ss",
                        f"{st_s:.3f}",
                        "-t",
                        f"{dur_s:.3f}",
                        "-i",
                        str(bgm_path),
                        "-af",
                        f"afade=t=in:st=0:d={fade_d:.3f},afade=t=out:st={max(0.0, dur_s - fade_d):.3f}:d={fade_d:.3f}",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        "-c:a",
                        "pcm_s16le",
                        str(seg_wav),
                    ]
                )
                seg_files.append(seg_wav)
                bgm_segments_used.append({"shot_id": sh["shot_id"], "bgm_start_ms": bgm_start_ms, "bgm_end_ms": bgm_end_ms})
            if seg_files:
                seg_list = tdir / "bgm_concat.txt"
                seg_list.write_text("\n".join(f"file '{p}'" for p in seg_files) + "\n", encoding="utf-8")
                synced_bgm = tdir / "bgm_synced.wav"
                _run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(seg_list), "-c:a", "pcm_s16le", str(synced_bgm)])
                bgm_path = synced_bgm
        sfx_cues_used: list[dict[str, Any]] = []
        sfx_cues_skipped: list[dict[str, Any]] = []
        sfx_files: list[tuple[Path, int, float]] = []
        default_sfx_vol = float((preset.get("audio_mix") or {}).get("sfx_volume_db", -3.0))
        if preset.get("burn_sfx", True):
            for cue, real_sf in resolved_sfx:
                sid = cue.get("at_shot_id")
                if sid in shot_start_ms_map:
                    t_ms = max(0, shot_start_ms_map[sid] + int(cue.get("offset_ms", 0)))
                    if real_sf is not None:
                        cue_vol = default_sfx_vol if cue.get("volume_db") is None else float(cue["volume_db"])
                        sfx_files.append((real_sf, t_ms, cue_vol))
                        sfx_cues_used.append({"asset_id": cue.get("asset_id"), "at_ms": t_ms, "local_path": str(real_sf)})
                    else:
                        sfx_cues_skipped.append(
                            {
                                "asset_id": cue.get("asset_id"),
                                "at_ms": t_ms,
                                "reason": "音效素材未配置真实本地音频文件，已跳过（禁止使用正弦波占位音）",
                            }
                        )

        fade_out_st = max(0.0, total_dur - 1.2)
        target_lufs = preset["audio_mix"].get("loudnorm_lufs")
        has_audible_sfx = any(
            t_ms < total_dur * 1000.0 and _audio_has_audible_signal(sf)
            for sf, t_ms, _ in sfx_files
        )
        has_audible_final = False
        if target_lufs is not None:
            if mix_rule == "静音原视频声音":
                has_audible_final = bool((bgm_path and bgm_path.exists() and _audio_has_audible_signal(bgm_path)) or has_audible_sfx)
            else:
                has_audible_final = bool(
                    (keep_clip_audio and _audio_has_audible_signal(video_stage))
                    or (bgm_path and bgm_path.exists() and _audio_has_audible_signal(bgm_path))
                    or has_audible_sfx
                )
        # Append true-peak alimiter after single-pass loudnorm to prevent transient/AAC overshoot clipping (0.0 dB)
        loudnorm_filter = (
            f"loudnorm=I={float(target_lufs):.1f}:TP=-2.0:LRA=11,alimiter=limit=0.84:level=false:attack=5:release=50"
            if (target_lufs is not None and has_audible_final)
            else ""
        )
        loudnorm_str = f",{loudnorm_filter}" if loudnorm_filter else ""

        bgm_applied = False
        if mix_rule == "静音原视频声音" and bgm_path and bgm_path.exists():
            # Pure MV BGM paste (with optional real SFX cues)
            acmd = ["-i", str(video_stage), "-stream_loop", "-1", "-i", str(bgm_path)]
            for sf, _, _ in sfx_files:
                acmd += ["-i", str(sf)]
            if not sfx_files:
                acmd += [
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-t",
                    f"{total_dur:.3f}",
                    "-af",
                    f"afade=t=in:st=0:d=0.2,afade=t=out:st={fade_out_st:.3f}:d=1.2{loudnorm_str}",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(out_mp4),
                ]
            else:
                fg = [f"[1:a]atrim=0:{total_dur:.3f},afade=t=in:st=0:d=0.2,afade=t=out:st={fade_out_st:.3f}:d=1.2[bgm]"]
                mix_ins = ["[bgm]"]
                for idx_s, (_, t_ms, vol_db) in enumerate(sfx_files, start=2):
                    fg.append(f"[{idx_s}:a]adelay={t_ms}|{t_ms},volume={vol_db}dB[sfx{idx_s}]")
                    mix_ins.append(f"[sfx{idx_s}]")
                fg.append(f"{''.join(mix_ins)}amix=inputs={len(mix_ins)}:duration=first:normalize=0{loudnorm_str}[aout]")
                acmd += ["-filter_complex", ";".join(fg), "-map", "0:v:0", "-map", "[aout]", "-t", f"{total_dur:.3f}", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_mp4)]
            _run_ffmpeg(acmd)
            bgm_applied = True
        elif keep_clip_audio and bgm_path and bgm_path.exists():
            # 3-track Sidechain Ducking (when mix_rule == 人声压低背景音 and ducking_db is non-zero) or equal-volume mix
            raw_bgm_vol = preset["audio_mix"].get("bgm_volume_db")
            bgm_vol = float(raw_bgm_vol) if raw_bgm_vol is not None else -12.0
            raw_duck = preset["audio_mix"].get("ducking_db")
            use_duck = (mix_rule == "人声压低背景音") and (raw_duck is not None) and (abs(float(raw_duck)) > 0.05)
            acmd = ["-i", str(video_stage), "-stream_loop", "-1", "-i", str(bgm_path)]
            for sf, _, _ in sfx_files:
                acmd += ["-i", str(sf)]
            if use_duck:
                duck_db = abs(float(raw_duck))
                ratio = max(2.0, min(12.0, duck_db / 2.0))
                fg = [
                    "[0:a]asplit=2[vox][vox_sc]",
                    f"[1:a]atrim=0:{total_dur:.3f},volume={bgm_vol}dB,afade=t=in:st=0:d=0.25,afade=t=out:st={fade_out_st:.3f}:d=1.2[bgm_raw]",
                    f"[bgm_raw][vox_sc]sidechaincompress=threshold=0.03:ratio={ratio:.1f}:attack=25:release=350[bgm_duck]",
                ]
                mix_ins = ["[vox]", "[bgm_duck]"]
            else:
                fg = [
                    "[0:a]anull[vox]",
                    f"[1:a]atrim=0:{total_dur:.3f},volume={bgm_vol}dB,afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out_st:.3f}:d=0.8[bgm_eq]",
                ]
                mix_ins = ["[vox]", "[bgm_eq]"]
            for idx_s, (_, t_ms, vol_db) in enumerate(sfx_files, start=2):
                fg.append(f"[{idx_s}:a]adelay={t_ms}|{t_ms},volume={vol_db}dB[sfx{idx_s}]")
                mix_ins.append(f"[sfx{idx_s}]")
            fg.append(f"{''.join(mix_ins)}amix=inputs={len(mix_ins)}:duration=first:normalize=0{loudnorm_str}[aout]")
            acmd += [
                "-filter_complex",
                ";".join(fg),
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
                "-t",
                f"{total_dur:.3f}",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            _run_ffmpeg(acmd)
            bgm_applied = True
        else:
            # No-BGM pure-dialogue / SFX-only / silent export — still applies preset loudnorm_lufs + true-peak limiting & real SFX!
            if keep_clip_audio and sfx_files:
                acmd = ["-i", str(video_stage)]
                for sf, _, _ in sfx_files:
                    acmd += ["-i", str(sf)]
                fg = ["[0:a]anull[vox]"]
                mix_ins = ["[vox]"]
                for idx_s, (_, t_ms, vol_db) in enumerate(sfx_files, start=1):
                    fg.append(f"[{idx_s}:a]adelay={t_ms}|{t_ms},volume={vol_db}dB[sfx{idx_s}]")
                    mix_ins.append(f"[sfx{idx_s}]")
                fg.append(f"{''.join(mix_ins)}amix=inputs={len(mix_ins)}:duration=first:normalize=0{loudnorm_str}[aout]")
                acmd += ["-filter_complex", ";".join(fg), "-map", "0:v:0", "-map", "[aout]", "-t", f"{total_dur:.3f}", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_mp4)]
            elif keep_clip_audio:
                acmd = ["-i", str(video_stage), "-c:v", "copy"]
                if loudnorm_filter:
                    acmd += ["-af", loudnorm_filter]
                acmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_mp4)]
            elif sfx_files:
                # Muted original video + no BGM + real SFX cues -> mix SFX onto silent stereo bed
                acmd = ["-i", str(video_stage), "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={total_dur:.3f}"]
                for sf, _, _ in sfx_files:
                    acmd += ["-i", str(sf)]
                fg = [f"[1:a]atrim=0:{total_dur:.3f}[bed]"]
                mix_ins = ["[bed]"]
                for idx_s, (_, t_ms, vol_db) in enumerate(sfx_files, start=2):
                    fg.append(f"[{idx_s}:a]adelay={t_ms}|{t_ms},volume={vol_db}dB[sfx{idx_s}]")
                    mix_ins.append(f"[sfx{idx_s}]")
                fg.append(f"{''.join(mix_ins)}amix=inputs={len(mix_ins)}:duration=first:normalize=0{loudnorm_str}[aout]")
                acmd += ["-filter_complex", ";".join(fg), "-map", "0:v:0", "-map", "[aout]", "-t", f"{total_dur:.3f}", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_mp4)]
            else:
                acmd = ["-i", str(video_stage), "-c:v", "copy", "-an", "-movflags", "+faststart", str(out_mp4)]
            _run_ffmpeg(acmd)

        shot_windows = [(sr["shot_id"], shot_start_ms_map[sr["shot_id"]] / 1000.0, sr["out_sec"]) for sr in shot_reports]
        _build_final_contact_sheet(out_mp4, shot_windows, final_w, final_h, out_sheet)

    final_info = probe_media(out_mp4)
    loudnorm_applied = float(target_lufs) if bool(loudnorm_filter) else None
    report = {
        "run_id": run_id,
        "editing_preset_id": preset_id,
        "editing_preset_name": preset["name"],
        "align_mode": align_mode,
        "mix_rule": mix_rule,
        "wrapper_mode": wrapper_mode,
        "subtitle_source": subtitle_source,
        "subtitle_count": len(subtitles),
        "burned_overlays": burned_overlays,
        "warnings": assemble_warnings,
        "audio_availability": audio_availability,
        "bgm_applied": bgm_applied,
        "sfx_cues_applied": sfx_cues_used,
        "sfx_cues_skipped": sfx_cues_skipped,
        "loudnorm_lufs_applied": loudnorm_applied,
        "bgm_segments_used": bgm_segments_used,
        "output_video": str(out_mp4.resolve()),
        "contact_sheet": str(out_sheet.resolve()),
        "ass_file": str(out_ass.resolve()),
        "srt_file": str(out_srt.resolve()),
        "width": final_info["width"],
        "height": final_info["height"],
        "has_audio": final_info["has_audio"],
        "final_duration_sec": final_info["duration_sec"],
        "file_size_bytes": out_mp4.stat().st_size,
        "shots": shot_reports,
    }
    from .video_read import automatic_tech_check
    post_config = state.get('post_assembly') or {}
    expect_audio = post_config.get('expect_audio', state.get('sound_mode') != '无声')
    report['l0_tech_audit'] = automatic_tech_check(out_mp4, duration=report['final_duration_sec'], expect_audio=expect_audio)
    report_path = out_mp4.with_suffix(".assemble_report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        live["editing_preset_id"] = preset_id
        if not fallback_to_source_clips:
            live["phase"] = "POST"
        live.setdefault("post_outputs", []).append(
            {
                "preset_id": preset_id,
                "preset_name": preset["name"],
                "output_video": report["output_video"],
                "audit_refs": audit_ref_sources([s for s in active_shots if s["shot_state"] == "generate"]),
                "contact_sheet": report["contact_sheet"],
                "width": report["width"],
                "height": report["height"],
                "duration_sec": report["final_duration_sec"],
                "audio_availability": audio_availability,
                "bgm_applied": bgm_applied,
                "l0_tech_audit": report['l0_tech_audit'],
            }
        )
        _recompute_summary(live)
        save_run_state(live)
    return report
