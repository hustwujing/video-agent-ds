#!/usr/bin/env python3
"""通用 v2 后期自动合片引擎（消费 template.execution_plan/v2 + run_state.json / results.json）。

完整支持全部 v2 post_assembly 契约：
1. 三种时长对齐模式：
   - 微变速卡点对齐（setpts + speed_bounds 限幅 + 补帧/截准）
   - 按目标时长裁剪（保留原速，超长裁剪，略短微调或定格补齐）
   - 保留生成原时长（原速直出，适合第 3 类多切时间码漫剧）
2. 单镜三态（generate / reuse_clean / skip）与跳镜重排（自动偏移后续音效/字幕时间点并按 skip_shot_policy 裁剪 BGM）；
3. 镜头转场：硬切 / 淡入淡出 / 闪白重音转场（fade=t=in:color=white）；
4. 三轨混音：静音原视频声音 / 等音量叠加 / 人声压低背景音（sidechaincompress ducking）+ sfx_cues 毫秒级点位叠加；
5. 双画幅包装：标准 16:9 横屏 与 抖音 9:16 竖屏上下黑边标题框（16:9_centered_in_9:16）；
6. 字幕事件烧录：根据 subtitle_tracks 自动生成 ASS 字幕并在存在有效事件时叠加；
7. 自动输出验收 Contact Sheet 与详细 assemble_report.json。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def probe_duration(media_path: Path) -> float:
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(r.stdout.strip())


def has_audio_stream(media_path: Path) -> bool:
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
    )
    return r.returncode == 0 and "audio" in r.stdout


def run_ffmpeg(args: list[str]) -> None:
    r = subprocess.run(["ffmpeg", "-y", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({r.returncode}):\n{r.stderr[-1200:]}")


def _hex_to_ass_bgr(hex_color: str) -> str:
    c = hex_color.lstrip("#")
    if len(c) != 6:
        return "&H00FFFFFF"
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H00{b}{g}{r}".upper()


def _ms_to_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    cs = (ms % 1000) // 10
    sec = (ms // 1000) % 60
    mins = (ms // 60000) % 60
    hrs = ms // 3600000
    return f"{hrs}:{mins:02d}:{sec:02d}.{cs:02d}"


def build_ass_subtitle(
    subtitle_tracks: list[dict[str, Any]],
    shot_timeline_offsets: dict[str, tuple[int, int]],
    total_ms: int,
    canvas_w: int,
    canvas_h: int,
    out_ass: Path,
) -> int:
    """根据 subtitle_tracks 与实际合片时间轴偏移生成 ASS 文件，返回有效事件条数。"""
    styles_lines: list[str] = []
    dialogue_lines: list[str] = []

    pos_align_margin = {
        "底部常规区": (2, max(24, int(canvas_h * 0.06))),
        "顶部标题区": (8, max(32, int(canvas_h * 0.08))),
        "画面中上部鬼畜花字区": (8, max(36, int(canvas_h * 0.14))),
    }

    for tr in subtitle_tracks:
        events = tr.get("events") or []
        if not events:
            continue
        style = tr.get("resolved_style") or {}
        sname = tr.get("track_id", "Default")
        pos = tr.get("position") or style.get("position") or "底部常规区"
        align, margin_v = pos_align_margin.get(pos, (2, 36))
        fsize = max(24, int(canvas_h * (0.065 if "花字" in pos or "顶部" in pos else 0.048)))
        primary = _hex_to_ass_bgr(style.get("primary_color", "#FFFFFF"))
        outline_c = _hex_to_ass_bgr(style.get("stroke_color", "#000000"))
        outline_w = int(style.get("stroke_width", 3))
        styles_lines.append(
            f"Style: {sname},Sans,{fsize},{primary},&H000000FF,{outline_c},&H80000000,-1,0,0,0,100,100,0,0,1,{outline_w},1,{align},24,24,{margin_v},1"
        )
        for ev in events:
            sid = ev.get("shot_id")
            if sid == "__all__":
                s_ms, e_ms = int(ev.get("start_offset_ms", 0)), min(total_ms, int(ev.get("end_offset_ms", total_ms)))
            elif sid in shot_timeline_offsets:
                base_ms, clip_dur_ms = shot_timeline_offsets[sid]
                s_ms = base_ms + int(ev.get("start_offset_ms", 0))
                e_ms = base_ms + min(clip_dur_ms, int(ev.get("end_offset_ms", clip_dur_ms)))
            else:
                continue
            if e_ms <= s_ms:
                continue
            speaker = f"{ev['speaker']}：" if ev.get("speaker") else ""
            text = (speaker + str(ev.get("text", ""))).replace("\n", "\\N")
            dialogue_lines.append(f"Dialogue: 0,{_ms_to_ass_time(s_ms)},{_ms_to_ass_time(e_ms)},{sname},,0,0,0,,{text}")

    if not dialogue_lines:
        return 0

    header = "\n".join([
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {canvas_w}",
        f"PlayResY: {canvas_h}",
        "WrapStyle: 1",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        *styles_lines,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        *dialogue_lines,
        "",
    ])
    out_ass.write_text(header, encoding="utf-8")
    return len(dialogue_lines)


def normalize_shot_v2(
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
    trim_ms: tuple[int, int] | None,
    min_speed: float,
    max_speed: float,
) -> dict[str, Any]:
    raw_actual = probe_duration(src_video)
    actual_sec = (trim_ms[1] - trim_ms[0]) / 1000.0 if trim_ms else raw_actual

    speed_factor = 1.0
    if align_mode == "微变速卡点对齐" and target_sec > 0:
        speed_factor = max(min_speed, min(max_speed, actual_sec / target_sec))
        out_target_sec = target_sec
    elif align_mode == "按目标时长裁剪" and target_sec > 0:
        out_target_sec = target_sec
    else:
        # 保留生成原时长
        out_target_sec = actual_sec

    pts_scale = 1.0 / speed_factor
    vf_parts = [
        f"setpts={pts_scale:.6f}*PTS",
        f"fps={fps}",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black",
        "setsar=1",
        "format=yuv420p",
    ]

    after_speed_sec = actual_sec / speed_factor
    if align_mode != "保留生成原时长":
        pad_extra = max(0.0, out_target_sec - after_speed_sec) + 2 / fps
        vf_parts.insert(1, f"tpad=stop_mode=clone:stop_duration={pad_extra:.3f}")

    if transition_in == "淡入淡出":
        vf_parts.append("fade=t=in:st=0:d=0.200")
    elif transition_in == "闪白重音转场":
        vf_parts.append("fade=t=in:st=0:d=0.180:color=white")

    if transition_out == "淡入淡出" and out_target_sec > 0.6:
        vf_parts.append(f"fade=t=out:st={out_target_sec - 0.6:.3f}:d=0.600")
    elif transition_out == "闪白重音转场" and out_target_sec > 0.2:
        vf_parts.append(f"fade=t=out:st={out_target_sec - 0.15:.3f}:d=0.150:color=white")

    cmd: list[str] = []
    if trim_ms:
        cmd += ["-ss", f"{trim_ms[0] / 1000.0:.3f}", "-t", f"{actual_sec:.3f}", "-i", str(src_video)]
    else:
        cmd += ["-i", str(src_video)]

    if keep_audio and has_audio_stream(src_video):
        af_parts = []
        if abs(speed_factor - 1.0) > 0.01:
            af_parts.append(f"atempo={max(0.5, min(2.0, speed_factor)):.4f}")
        af_parts.append("aresample=48000")
        cmd += ["-vf", ",".join(vf_parts), "-af", ",".join(af_parts), "-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    elif keep_audio:
        # 需保留音频轨但该片段无音轨（如复用镜头），自动补静音音轨确保 concat 音视频流一致
        cmd += [
            "-f", "lavfi", "-t", f"{out_target_sec:.3f}", "-i", "anullsrc=r=48000:cl=stereo",
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", ",".join(vf_parts),
            "-c:a", "aac", "-b:a", "192k",
        ]
    else:
        cmd += ["-an", "-vf", ",".join(vf_parts)]

    cmd += [
        "-t", f"{out_target_sec:.3f}",
        "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-movflags", "+faststart",
        str(dst_video),
    ]
    run_ffmpeg(cmd)
    out_dur = probe_duration(dst_video)
    return {
        "src": str(src_video),
        "actual_sec": round(actual_sec, 3),
        "target_sec": round(out_target_sec, 3),
        "speed_factor": round(speed_factor, 3),
        "out_sec": round(out_dur, 3),
    }


def build_verify_contact_sheet(normalized_clips: list[tuple[str, Path]], out_jpg: Path) -> None:
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        strips: list[Path] = []
        for sid, clip in normalized_clips:
            dur = probe_duration(clip)
            frames: list[Path] = []
            for idx, frac in enumerate((0.15, 0.50, 0.85)):
                ts = max(0.05, dur * frac)
                fp = tdir / f"{sid}_{idx}.jpg"
                run_ffmpeg([
                    "-ss", f"{ts:.2f}", "-i", str(clip), "-frames:v", "1",
                    "-vf", "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2",
                    str(fp),
                ])
                frames.append(fp)
            strip = tdir / f"{sid}_strip.jpg"
            run_ffmpeg(["-i", str(frames[0]), "-i", str(frames[1]), "-i", str(frames[2]), "-filter_complex", "hstack=inputs=3", str(strip)])
            strips.append(strip)
        args: list[str] = []
        for s in strips:
            args += ["-i", str(s)]
        args += ["-filter_complex", f"vstack=inputs={len(strips)}", str(out_jpg)]
        run_ffmpeg(args)


def assemble_v2(
    plan_path: Path,
    results_path: Path,
    output_path: Path,
    profile_name: str = "480p",
    sheet_path: Path | None = None,
    sfx_dir: Path | None = None,
) -> dict[str, Any]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    results = json.loads(results_path.read_text(encoding="utf-8"))
    shots_res = results.get("shots", results)

    pa = plan["post_assembly"]
    align_mode = pa["duration_align_mode"]
    speed_bounds = pa.get("speed_bounds", {"min_speed_factor": 0.75, "max_speed_factor": 1.35})
    render_profiles = pa.get("render_profiles") or {}
    profile = render_profiles.get(profile_name) or {
        "width": 854, "height": 480, "fps": 24, "crf": 20, "preset": "medium", "audio_codec": "aac", "audio_bitrate": "192k"
    }
    mix_rule = pa["audio_mix_rule"]
    keep_shot_audio = mix_rule != "静音原视频声音"
    export_profile = pa.get("export_profile") or {}
    is_vertical_wrap = export_profile.get("wrapper_mode") == "16:9_centered_in_9:16"

    shot_plan_map = {s["shot_id"]: s for s in plan["video_shots"]}
    seq_items = pa["video_sequence"]

    out_mp4 = output_path.resolve()
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    report_shots: list[dict[str, Any]] = []
    skipped_shots: list[str] = []
    shot_timeline_offsets: dict[str, tuple[int, int]] = {}

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        norm_clips: list[tuple[str, Path]] = []
        cursor_ms = 0
        planned_ms = 0

        for idx, seq_item in enumerate(seq_items):
            sid = seq_item["shot_id"]
            ps = shot_plan_map[sid]
            r_entry = shots_res.get(sid, {})
            action_override = r_entry.get("action_override") or r_entry.get("action")
            if action_override == "skip":
                skipped_shots.append(sid)
                continue

            is_reuse = action_override == "reuse_clean" or ps["action"] == "直接复用原片（0 成本）"
            trim_ms = (
                (int(seq_item["source_trim_start_ms"]), int(seq_item["source_trim_end_ms"]))
                if (is_reuse and seq_item.get("source_trim_start_ms") is not None and seq_item.get("source_trim_end_ms") is not None)
                else None
            )
            if is_reuse:
                src_str = r_entry.get("local_path") or ps.get("source_clip_local")
                source_kind = "reuse_clean"
            else:
                src_str = r_entry.get("local_path")
                source_kind = f"generated({r_entry.get('model', 'unknown')})"

            if not src_str:
                raise RuntimeError(f"Shot {sid} 缺少本地视频路径 local_path（results: {results_path}）")
            src = Path(src_str)
            if not src.exists():
                raise FileNotFoundError(f"Shot {sid} 视频文件不存在: {src}")

            norm_path = tdir / f"norm_{idx:02d}_{sid}.mp4"
            target_ms = seq_item["target_duration_ms"]
            fps = profile["fps"]
            # Round cumulative cut points so fractional frames do not accumulate across shots.
            start_frame = round(planned_ms * fps / 1000)
            planned_ms += target_ms
            end_frame = round(planned_ms * fps / 1000)
            info = normalize_shot_v2(
                src_video=src,
                dst_video=norm_path,
                target_sec=(end_frame - start_frame) / fps,
                align_mode=align_mode,
                width=profile["width"],
                height=profile["height"],
                fps=profile["fps"],
                keep_audio=keep_shot_audio,
                transition_in=seq_item.get("transition_in", "硬切"),
                transition_out=seq_item.get("transition_out", "硬切"),
                trim_ms=trim_ms,
                min_speed=float(speed_bounds["min_speed_factor"]),
                max_speed=float(speed_bounds["max_speed_factor"]),
            )
            dur_ms = int(round(info["out_sec"] * 1000))
            shot_timeline_offsets[sid] = (cursor_ms, dur_ms)
            cursor_ms += dur_ms

            info["shot_id"] = sid
            info["source_kind"] = source_kind
            report_shots.append(info)
            norm_clips.append((sid, norm_path))

        if not norm_clips:
            raise RuntimeError("所有镜头都被 skip，无法合成视频")

        concat_list = tdir / "concat.txt"
        concat_list.write_text("\n".join(f"file '{p}'" for _, p in norm_clips) + "\n", encoding="utf-8")
        concat_mp4 = tdir / "concat.mp4"
        concat_cmd = ["-f", "concat", "-safe", "0", "-i", str(concat_list), "-c:v", "libx264", "-crf", str(profile["crf"]), "-preset", profile["preset"], "-pix_fmt", "yuv420p", "-r", str(profile["fps"])]
        if keep_shot_audio:
            concat_cmd += ["-c:a", "aac", "-b:a", profile["audio_bitrate"]]
        else:
            concat_cmd += ["-an"]
        concat_cmd.append(str(concat_mp4))
        run_ffmpeg(concat_cmd)

        total_vid_dur = probe_duration(concat_mp4) if align_mode == "保留生成原时长" else planned_ms / 1000
        total_vid_ms = int(round(total_vid_dur * 1000))

        # 可选竖屏 9:16 包装与 ASS 字幕烧录
        canvas_w, canvas_h = profile["width"], profile["height"]
        vf_post: list[str] = []
        if is_vertical_wrap:
            out_sz = (export_profile.get("output_size") or {}).get(profile_name) or [480, 854]
            canvas_w, canvas_h = int(out_sz[0]), int(out_sz[1])
            vf_post.append(f"scale={canvas_w}:-2:force_original_aspect_ratio=decrease")
            vf_post.append(f"pad={canvas_w}:{canvas_h}:(ow-iw)/2:(oh-ih)/2:color=black")

        ass_path = tdir / "subtitles.ass"
        sub_count = build_ass_subtitle(pa.get("subtitle_tracks", []), shot_timeline_offsets, total_vid_ms, canvas_w, canvas_h, ass_path)
        if sub_count > 0:
            escaped_ass = str(ass_path).replace("\\", "\\\\").replace(":", "\\:")
            vf_post.append(f"ass='{escaped_ass}'")

        video_stage = concat_mp4
        if vf_post:
            video_stage = tdir / "video_wrapped.mp4"
            vcmd = ["-i", str(concat_mp4), "-vf", ",".join(vf_post), "-c:v", "libx264", "-crf", str(profile["crf"]), "-preset", profile["preset"], "-pix_fmt", "yuv420p"]
            vcmd += ["-c:a", "copy"] if keep_shot_audio else ["-an"]
            vcmd.append(str(video_stage))
            run_ffmpeg(vcmd)

        # 解析 BGM 路径与 SFX 点位（支持跳镜偏移）
        bgm_track_path: Path | None = None
        bgm_vol_db = 0.0
        bgm_fade_in = 0.2
        bgm_fade_out = 1.2
        for tr in pa.get("audio_tracks", []):
            rt = tr.get("resolved_aligned_track")
            if rt and rt.get("local_path") and Path(rt["local_path"]).exists():
                bgm_track_path = Path(rt["local_path"])
                bgm_vol_db = float(tr.get("volume_db", 0.0))
                bgm_fade_in = float(tr.get("fade_in_ms", 200)) / 1000.0
                bgm_fade_out = float(tr.get("fade_out_ms", 1200)) / 1000.0
                break
        if bgm_track_path is None:
            aligned = pa.get("aligned_audio_track") or {}
            if aligned.get("local_path") and Path(aligned["local_path"]).exists():
                bgm_track_path = Path(aligned["local_path"])

        active_sfx_inputs: list[tuple[Path, int, float]] = []
        if sfx_dir:
            for cue in pa.get("sfx_cues", []):
                cue_shot_id = cue.get("at_shot_id") or cue.get("shot_id")
                if cue_shot_id not in shot_timeline_offsets:
                    continue
                cand = sfx_dir / f"{cue['asset_id']}.wav"
                if not cand.exists():
                    cand = sfx_dir / f"{cue['asset_id']}.mp3"
                if cand.exists():
                    base_ms, _ = shot_timeline_offsets[cue_shot_id]
                    active_sfx_inputs.append((cand, base_ms + int(cue.get("offset_ms", 0)), float(cue.get("volume_db", -3.0))))

        # 组装音频混音管线
        fade_out_start = max(0.0, total_vid_dur - bgm_fade_out)
        if not keep_shot_audio and bgm_track_path and not active_sfx_inputs:
            run_ffmpeg([
                "-i", str(video_stage),
                "-i", str(bgm_track_path),
                "-map", "0:v:0", "-map", "1:a:0",
                "-t", f"{total_vid_dur:.3f}",
                "-af", f"volume={bgm_vol_db}dB,afade=t=in:st=0:d={bgm_fade_in:.3f},afade=t=out:st={fade_out_start:.3f}:d={bgm_fade_out:.3f}",
                "-c:v", "copy", "-c:a", profile["audio_codec"], "-b:a", profile["audio_bitrate"],
                "-movflags", "+faststart",
                str(out_mp4),
            ])
        elif bgm_track_path or active_sfx_inputs:
            inputs: list[str] = ["-i", str(video_stage)]
            fc: list[str] = []
            mix_labels: list[str] = []
            next_idx = 1

            if keep_shot_audio and has_audio_stream(video_stage):
                fc.append("[0:a]aresample=48000,asplit=2[vo_main][vo_sc]")
                mix_labels.append("[vo_main]")
            else:
                fc.append(f"anullsrc=r=48000:cl=stereo:d={total_vid_dur:.3f}[vo_sc]")

            if bgm_track_path:
                inputs += ["-i", str(bgm_track_path)]
                b_idx = next_idx
                next_idx += 1
                fc.append(
                    f"[{b_idx}:a]atrim=0:{total_vid_dur:.3f},asetpts=PTS-STARTPTS,"
                    f"volume={bgm_vol_db}dB,afade=t=in:st=0:d={bgm_fade_in:.3f},afade=t=out:st={fade_out_start:.3f}:d={bgm_fade_out:.3f}[bgm_raw]"
                )
                if mix_rule == "人声压低背景音" and keep_shot_audio and has_audio_stream(video_stage):
                    fc.append("[bgm_raw][vo_sc]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=250[bgm_duck]")
                    mix_labels.append("[bgm_duck]")
                else:
                    mix_labels.append("[bgm_raw]")

            for s_i, (s_path, delay_ms, s_vol) in enumerate(active_sfx_inputs):
                inputs += ["-i", str(s_path)]
                i_idx = next_idx
                next_idx += 1
                fc.append(f"[{i_idx}:a]volume={s_vol}dB,adelay={delay_ms}|{delay_ms}[sfx_{s_i}]")
                mix_labels.append(f"[sfx_{s_i}]")

            fc.append(f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0[aout]")
            run_ffmpeg([
                *inputs,
                "-filter_complex", ";".join(fc),
                "-map", "0:v:0", "-map", "[aout]",
                "-t", f"{total_vid_dur:.3f}",
                "-c:v", "copy", "-c:a", profile["audio_codec"], "-b:a", profile["audio_bitrate"],
                "-movflags", "+faststart",
                str(out_mp4),
            ])
        else:
            run_ffmpeg(["-i", str(video_stage), "-c", "copy", "-movflags", "+faststart", str(out_mp4)])

        if sheet_path:
            sheet_path.resolve().parent.mkdir(parents=True, exist_ok=True)
            build_verify_contact_sheet(norm_clips, sheet_path.resolve())

    final_dur = probe_duration(out_mp4)
    report = {
        "schema_version": "template.assemble_report/v2",
        "output_video": str(out_mp4),
        "blueprint_id": plan["blueprint_id"],
        "variant_id": plan["variant_id"],
        "duration_align_mode": align_mode,
        "audio_mix_rule": mix_rule,
        "export_profile": export_profile.get("profile_id"),
        "resolution": f"{canvas_w}x{canvas_h}",
        "fps": profile["fps"],
        "subtitle_events_burned": sub_count,
        "sfx_cues_applied": len(active_sfx_inputs),
        "skipped_shots": skipped_shots,
        "final_duration_sec": round(final_dur, 3),
        "file_size_bytes": out_mp4.stat().st_size,
        "shots": report_shots,
    }
    report_path = out_mp4.with_suffix(".assemble_report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal v2 post-assembly engine for template execution plans.")
    parser.add_argument("--plan", required=True, help="Path to template.execution_plan/v2 JSON")
    parser.add_argument("--results", required=True, help="Path to results.json or run_state.json")
    parser.add_argument("--output", required=True, help="Final output MP4 path")
    parser.add_argument("--profile", default="480p", choices=["480p", "720p", "1080p"])
    parser.add_argument("--sheet", default="", help="Optional verification contact sheet JPG path")
    parser.add_argument("--sfx-dir", default="", help="Optional local directory containing sfx_<id>.wav/mp3 files")
    args = parser.parse_args()

    rep = assemble_v2(
        plan_path=Path(args.plan),
        results_path=Path(args.results),
        output_path=Path(args.output),
        profile_name=args.profile,
        sheet_path=Path(args.sheet) if args.sheet else None,
        sfx_dir=Path(args.sfx_dir) if args.sfx_dir else None,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
