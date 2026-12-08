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
  - With FFmpeg's libass filter, burns ASS subtitles and preset titles and badges.
  - On macOS Homebrew ffmpeg (where libass/drawtext may be absent), compiles a tiny cached
    macOS CoreGraphics Swift helper once to render crisp anti-aliased PingFang/Hiragino CJK
    transparent PNG overlays, then composites them via FFmpeg ``overlay=enable='between(t,s,e)'``.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from shared import telemetry as obs
from shared.errors import Failure, OperationError

from .loader import EXPERIMENT_ROOT, load_shared_assets
from .media_ops import probe_media
from .orchestrator import audit_ref_sources, _recompute_summary, _run_state_lock, load_run_state, run_dir_of, save_run_state

SWIFT_TEXT_RENDERER = r"""
import Foundation
import AppKit
import CoreGraphics

struct CardSpec: Decodable {
    let output: String
    let width: Int
    let height: Int
    let text: String
    let fontSize: Double
    let primaryHex: String
    let strokeHex: String
    let strokeWidth: Double
    let align: String
    let yPosition: String
    let boxBgHex: String?
}

func colorFromHex(_ hex: String, alpha: CGFloat = 1.0) -> NSColor {
    var clean = hex.trimmingCharacters(in: CharacterSet.alphanumerics.inverted)
    if clean.count == 6 {
        var val: UInt64 = 0
        Scanner(string: clean).scanHexInt64(&val)
        let r = CGFloat((val >> 16) & 0xFF) / 255.0
        let g = CGFloat((val >> 8) & 0xFF) / 255.0
        let b = CGFloat(val & 0xFF) / 255.0
        return NSColor(calibratedRed: r, green: g, blue: b, alpha: alpha)
    }
    return NSColor.white
}

let args = CommandLine.arguments
if args.count < 2 {
    fputs("Usage: render_text <spec.json>\n", stderr)
    exit(2)
}

let data = try Data(contentsOf: URL(fileURLWithPath: args[1]))
let specs = try JSONDecoder().decode([CardSpec].self, from: data)

for spec in specs {
    let w = spec.width
    let h = spec.height
    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: w,
        pixelsHigh: h,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .calibratedRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ) else { continue }

    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    NSColor.clear.set()
    NSRect(x: 0, y: 0, width: w, height: h).fill()

    let fontNames = ["PingFangSC-Semibold", "HiraginoSansGB-W6", "STHeitiSC-Medium", "Helvetica-Bold"]
    var font = NSFont.boldSystemFont(ofSize: CGFloat(spec.fontSize))
    for fn in fontNames {
        if let f = NSFont(name: fn, size: CGFloat(spec.fontSize)) {
            font = f
            break
        }
    }

    let para = NSMutableParagraphStyle()
    para.alignment = spec.align == "left" ? .left : (spec.align == "right" ? .right : .center)
    para.lineBreakMode = .byWordWrapping

    let primary = colorFromHex(spec.primaryHex)
    let stroke = colorFromHex(spec.strokeHex)
    let attrs: [NSAttributedString.Key: Any] = [
        .font: font,
        .foregroundColor: primary,
        .strokeColor: stroke,
        .strokeWidth: -CGFloat(spec.strokeWidth),
        .paragraphStyle: para
    ]

    let padX: CGFloat = CGFloat(w) * 0.06
    let maxW = CGFloat(w) - padX * 2
    let nsStr = NSString(string: spec.text)
    let bounding = nsStr.boundingRect(
        with: NSSize(width: maxW, height: CGFloat(h) * 0.45),
        options: [.usesLineFragmentOrigin, .usesFontLeading],
        attributes: attrs
    )

    let boxH = ceil(bounding.height) + 18
    var y: CGFloat = 28
    switch spec.yPosition {
    case "top":
        y = CGFloat(h) - boxH - CGFloat(h) * 0.05
    case "below_top_badge":
        y = CGFloat(h) - boxH - CGFloat(h) * 0.16
    case "top_banner":
        y = CGFloat(h) - boxH - CGFloat(h) * 0.08
    case "upper_mid":
        y = CGFloat(h) * 0.68 - boxH / 2
    case "bottom_banner":
        y = CGFloat(h) * 0.11
    default:
        y = CGFloat(h) * 0.05
    }

    if let bgHex = spec.boxBgHex {
        let bg = colorFromHex(bgHex, alpha: 0.62)
        bg.setFill()
        let pillW = min(maxW + 24, ceil(bounding.width) + 36)
        let pillX = spec.align == "left" ? padX - 8 : (CGFloat(w) - pillW) / 2
        let path = NSBezierPath(roundedRect: NSRect(x: pillX, y: y - 6, width: pillW, height: boxH), xRadius: 10, yRadius: 10)
        path.fill()
    }

    let drawRect = NSRect(x: padX, y: y, width: maxW, height: boxH)
    nsStr.draw(with: drawRect, options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: attrs)
    NSGraphicsContext.restoreGraphicsState()

    if let png = rep.representation(using: .png, properties: [:]) {
        try png.write(to: URL(fileURLWithPath: spec.output))
    }
}
"""


def _run_ffmpeg(args: list[str]) -> None:
    r = subprocess.run(["ffmpeg", "-y", *args], capture_output=True, text=True)
    if r.returncode != 0:
        obs.capture("ffmpeg.assemble", "output", {"stderr": r.stderr[-900:]})
        raise OperationError(Failure("assemble_ffmpeg_failed", f"成片合成时 FFmpeg 退出（代码 {r.returncode}）",
                                     "composition", "使用排查编号检查素材、编码或合成配置"))


def _ffmpeg_has_filter(name: str) -> bool:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True)
    return f" {name} " in r.stdout


def _ensure_swift_text_renderer() -> Path | None:
    if sys.platform != "darwin":
        return None
    cache_dir = EXPERIMENT_ROOT / ".cache"
    bin_path = cache_dir / "render_text"
    src_path = cache_dir / "render_text.swift"
    if bin_path.exists() and src_path.exists() and src_path.read_text(encoding="utf-8") == SWIFT_TEXT_RENDERER:
        return bin_path
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    src_path.write_text(SWIFT_TEXT_RENDERER, encoding="utf-8")
    try:
        r = subprocess.run(
            [swiftc, "-O", str(src_path), "-o", str(bin_path)],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return bin_path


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


def _ass_text(text: str) -> str:
    # Keep user text literal. ASS treats braces as override tags and \N, \n, \h as escapes.
    text = text.replace("\\", "\\\u200b").replace("{", "\\{").replace("}", "\\}")
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")


def write_subtitle_files(
    subtitles: list[dict[str, Any]],
    style: dict[str, Any] | None,
    width: int,
    height: int,
    out_ass: Path,
    out_srt: Path,
    *,
    duration_ms: int = 0,
    hook_banner: str | None = None,
    camera_badge: str | None = None,
) -> None:
    primary = _hex_to_ass_bgr((style or {}).get("primary_color", "#FFFFFF"))
    outline = _hex_to_ass_bgr((style or {}).get("stroke_color", "#000000"))
    stroke_w = int((style or {}).get("stroke_width", 4))
    pos = (style or {}).get("position", "底部常规区")
    alignment = 8 if "顶部" in pos else (5 if "中上" in pos else 2)
    font_size = max(24, int(height * (0.065 if "鬼畜" in (style or {}).get("name", "") else 0.048)))
    font_name = (style or {}).get("font_family", "PingFang SC")
    margin_v = 36
    if hook_banner is not None:
        alignment = 2
        margin_v = round(height * 0.11)
        font_size = max(18, int(min(width, height) * 0.044))
    elif camera_badge is not None and alignment == 8:
        margin_v = round(height * 0.16)

    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font_name},{font_size},{primary},&H000000FF,{outline},&H64000000,-1,0,0,0,100,100,0,0,1,{stroke_w},1,{alignment},36,36,{margin_v},1",
    ]
    overlay_events: list[str] = []
    if hook_banner is not None:
        ass_lines.append(
            f"Style: Hook,{font_name},{max(26, int(width * 0.068))},&H0000E6FF,&H000000FF,"
            f"&H61141414,&H61141414,-1,0,0,0,100,100,0,0,3,6,0,8,36,36,{round(height * 0.08)},1"
        )
        overlay_events.append(
            f"Dialogue: 1,0:00:00.00,{_ms_to_ass_time(duration_ms)},Hook,,0,0,0,,{_ass_text(hook_banner)}"
        )
    if camera_badge is not None:
        ass_lines.append(
            f"Style: Camera,{font_name},{max(16, int(height * 0.036))},&H00303BFF,&H000000FF,"
            f"&H61000000,&H61000000,-1,0,0,0,100,100,0,0,3,3,0,7,"
            f"{round(width * 0.06)},36,{round(height * 0.05)},1"
        )
        overlay_events.append(
            f"Dialogue: 1,0:00:00.00,{_ms_to_ass_time(duration_ms)},Camera,,0,0,0,,{_ass_text(camera_badge)}"
        )
    ass_lines.extend([
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        *overlay_events,
    ])
    srt_lines: list[str] = []
    for idx, sub in enumerate(subtitles, start=1):
        st_ms = int(sub["start_ms"])
        en_ms = int(sub["end_ms"])
        txt = _ass_text(str(sub["text"]))
        ass_lines.append(f"Dialogue: 0,{_ms_to_ass_time(st_ms)},{_ms_to_ass_time(en_ms)},Default,,0,0,0,,{txt}")
        srt_lines.append(f"{idx}\n{_ms_to_srt_time(st_ms)} --> {_ms_to_srt_time(en_ms)}\n{sub['text']}\n")

    out_ass.write_text("\n".join(ass_lines) + "\n", encoding="utf-8")
    out_srt.write_text("\n".join(srt_lines), encoding="utf-8")


def _synthesize_placeholder_sfx(sfx_id: str, dst: Path) -> Path:
    """Synthesize clean short audio cues locally when shared SFX is still pending_upload://."""
    freq_map = {
        "sfx_question": (880, 0.25),
        "sfx_slap_melon": (220, 0.16),
        "sfx_flash_hit": (520, 0.22),
        "sfx_tactical_alarm": (1040, 0.35),
        "sfx_cctv_hum": (120, 0.6),
    }
    freq, dur = freq_map.get(sfx_id, (660, 0.2))
    _run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={dur}",
            "-af",
            f"afade=t=in:st=0:d=0.02,afade=t=out:st={max(0.01, dur - 0.06):.2f}:d=0.06",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(dst),
        ]
    )
    return dst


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

    cmd = ["-ss", f"{trim_ms[0] / 1000.0:.3f}", "-i", str(src_video), "-t", f"{actual_sec:.3f}"] if trim_ms else ["-i", str(src_video)]
    if keep_audio:
        if info["has_audio"]:
            atempo = max(0.5, min(2.0, speed_factor))
            af = f"atempo={atempo:.4f},aresample=48000" if abs(atempo - 1.0) > 0.01 else "aresample=48000"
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
    profile_resolution: str = "480p",
    fallback_to_source_clips: bool = False,
) -> dict[str, Any]:
    """Assemble final MP4 using the selected v2 editing preset (✦0 credits)."""
    state = load_run_state(run_id)
    shared = load_shared_assets()
    preset_id = editing_preset_id or state.get("editing_preset_id") or "edit_mv_beat_sync"
    if preset_id not in shared["editing_presets"]:
        raise ValueError(f"Unknown editing_preset_id: {preset_id}")
    preset = shared["editing_presets"][preset_id]
    pa = state["post_assembly"]

    align_mode = pa["duration_align_mode"] if preset["duration_align_mode"] == "inherit_template" else preset["duration_align_mode"]
    if pa["duration_align_mode"] == "保留生成原时长" and pa.get("speed_bounds") == {"min_speed_factor": 1.0, "max_speed_factor": 1.0}:
        align_mode = "保留生成原时长"
    mix_rule = pa["audio_mix_rule"] if preset["audio_mix"]["mix_rule"] == "inherit_template" else preset["audio_mix"]["mix_rule"]
    sub_style_ref = preset.get("subtitle_style_ref")
    sub_style = shared["subtitles"].get(sub_style_ref) if sub_style_ref else None
    wrapper_mode = preset.get("wrapper_mode", "none")

    # Target base canvas size supporting all Wan 3.0 aspect ratios (16:9, 9:16, 4:3, 3:4, 1:1, 21:9)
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
    base_w, base_h = (ar_dims_720 if profile_resolution == "720p" else ar_dims_480).get(ar_key, (854, 480))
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
        raise OperationError(Failure("assemble_no_shots", "所有镜头都设置为跳过，无法合成", "input_validation",
                                     "至少保留一个有素材的镜头"))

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
            if shot.get("importance") == "核心高光" and tp.get("climax_accent") == "闪白重音转场" and idx > 0:
                t_in = "闪白重音转场"

            norm_p = tdir / f"norm_{idx:02d}_{sid}.mp4"
            trim_ms = None
            if (shot["shot_state"] == "reuse_clean" or (fallback_to_source_clips and not shot.get("generated_local_path"))):
                t_in_ms = t_cfg.get("source_trim_start_ms", shot.get("source_trim_start_ms"))
                t_out_ms = t_cfg.get("source_trim_end_ms", shot.get("source_trim_end_ms"))
                if t_in_ms is not None and t_out_ms is not None:
                    trim_ms = (int(t_in_ms), int(t_out_ms))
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
            )
            shot_start_ms_map[sid] = cursor_ms
            cursor_ms += int(round(sinfo["out_sec"] * 1000))
            shot_reports.append({"shot_id": sid, "shot_state": shot["shot_state"], **sinfo})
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
            final_w, final_h = (720, 1280) if profile_resolution == "720p" else (540, 960)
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

        # 3. Subtitle sidecars and preset video overlays.
        subtitles = subtitles_override if subtitles_override is not None else state.get("subtitles", [])
        if not subtitles and preset.get("burn_subtitles_by_default"):
            # Auto-generate fallback chapter/dialogue subtitles from shot titles so preset acceptance is visible
            subtitles = [
                {
                    "shot_id": sr["shot_id"],
                    "start_ms": shot_start_ms_map[sr["shot_id"]] + 150,
                    "end_ms": shot_start_ms_map[sr["shot_id"]] + max(900, int(sr["out_sec"] * 1000) - 150),
                    "text": next((s["title"] for s in active_shots if s["shot_id"] == sr["shot_id"]), sr["shot_id"]),
                }
                for sr in shot_reports
            ]
        effective_hook = hook_title or state.get("hook_title") or state["blueprint_title"]
        use_hook = wrapper_mode == "16:9_centered_in_9:16"
        use_camera = bool(vfx.get("cctv_timestamp"))
        burn_subtitles = bool(preset.get("burn_subtitles_by_default"))
        needs_overlay = burn_subtitles or use_hook or use_camera
        use_libass = needs_overlay and _ffmpeg_has_filter("subtitles")
        cam_label = str(state.get("blueprint_title") or "CAM-04")[:18]
        write_subtitle_files(
            subtitles, sub_style, final_w, final_h, out_ass, out_srt,
            duration_ms=math.ceil(total_dur * 1000),
            hook_banner=effective_hook if use_libass and use_hook else None,
            camera_badge=f"REC ● CAM-04  {cam_label}" if use_libass and use_camera else None,
        )

        burned_overlays: list[str] = []
        if needs_overlay:
            if use_libass:
                burn_ass = out_ass
                if not burn_subtitles and subtitles:
                    burn_ass = tdir / "preset_overlays.ass"
                    write_subtitle_files(
                        [], sub_style, final_w, final_h, burn_ass, tdir / "preset_overlays.srt",
                        duration_ms=math.ceil(total_dur * 1000),
                        hook_banner=effective_hook if use_hook else None,
                        camera_badge=f"REC ● CAM-04  {cam_label}" if use_camera else None,
                    )
                sub_vid = tdir / "subbed.mp4"
                scmd = ["-i", str(video_stage), "-vf", f"subtitles='{burn_ass}'", "-c:v", "libx264", "-crf", "19", "-preset", "fast"]
                scmd += ["-c:a", "copy"] if keep_clip_audio else ["-an"]
                scmd.append(str(sub_vid))
                _run_ffmpeg(scmd)
                video_stage = sub_vid
                burned_overlays.append("libass")
                if use_hook:
                    burned_overlays.append("douyin_hook_banner")
                if use_camera:
                    burned_overlays.append("cctv_timestamp")
            else:
                renderer = _ensure_swift_text_renderer()
                if renderer:
                    specs: list[dict[str, Any]] = []
                    ov_events: list[tuple[Path, float, float]] = []

                    # Persistent top hook banner for Douyin 9:16 letterbox wrapper
                    if wrapper_mode == "16:9_centered_in_9:16":
                        banner_png = tdir / "hook_banner.png"
                        specs.append(
                            {
                                "output": str(banner_png),
                                "width": final_w,
                                "height": final_h,
                                "text": effective_hook,
                                "fontSize": max(26, int(final_w * 0.068)),
                                "primaryHex": "#FFE600",
                                "strokeHex": "#000000",
                                "strokeWidth": 6.0,
                                "align": "center",
                                "yPosition": "top_banner",
                                "boxBgHex": "#141414",
                            }
                        )
                        ov_events.append((banner_png, 0.0, total_dur))
                        burned_overlays.append("douyin_hook_banner")

                    # Persistent CCTV timestamp badge
                    if vfx.get("cctv_timestamp"):
                        cctv_png = tdir / "cctv_badge.png"
                        specs.append(
                            {
                                "output": str(cctv_png),
                                "width": final_w,
                                "height": final_h,
                                "text": f"REC ● CAM-04  {cam_label}",
                                "fontSize": max(16, int(final_h * 0.036)),
                                "primaryHex": "#FF3B30",
                                "strokeHex": "#000000",
                                "strokeWidth": 3.0,
                                "align": "left",
                                "yPosition": "top",
                                "boxBgHex": "#000000",
                            }
                        )
                        ov_events.append((cctv_png, 0.0, total_dur))
                        burned_overlays.append("cctv_timestamp")

                    # Timed subtitles (limit to 16 cards to keep single-pass filter graph lean)
                    if preset.get("burn_subtitles_by_default"):
                        pos_str = (sub_style or {}).get("position", "底部常规区")
                        if wrapper_mode == "16:9_centered_in_9:16":
                            y_pos = "bottom_banner"
                        elif vfx.get("cctv_timestamp") and "顶部" in pos_str:
                            # Keep crisp vertical spacing below the top-left REC badge
                            y_pos = "below_top_badge"
                        elif "中上" in pos_str:
                            y_pos = "upper_mid"
                        elif "顶部" in pos_str:
                            y_pos = "top"
                        else:
                            y_pos = "bottom"
                        f_scale = 0.062 if "鬼畜" in (sub_style or {}).get("name", "") else (0.044 if wrapper_mode == "16:9_centered_in_9:16" else 0.048)
                        for idx, sub in enumerate(subtitles[:16]):
                            spng = tdir / f"sub_{idx:02d}.png"
                            specs.append(
                                {
                                    "output": str(spng),
                                    "width": final_w,
                                    "height": final_h,
                                    "text": str(sub["text"]),
                                    "fontSize": max(18, int(min(final_w, final_h) * f_scale)),
                                    "primaryHex": (sub_style or {}).get("primary_color", "#FFFFFF"),
                                    "strokeHex": (sub_style or {}).get("stroke_color", "#000000"),
                                    "strokeWidth": float((sub_style or {}).get("stroke_width", 4)),
                                    "align": "center",
                                    "yPosition": y_pos,
                                    "boxBgHex": "#000000" if y_pos in ("bottom", "bottom_banner") else None,
                                }
                            )
                            ov_events.append((spng, max(0.0, sub["start_ms"] / 1000.0), min(total_dur, sub["end_ms"] / 1000.0)))
                        if subtitles:
                            burned_overlays.append(f"png_subtitles({len(subtitles[:16])})")

                    if specs:
                        spec_json = tdir / "text_specs.json"
                        spec_json.write_text(json.dumps(specs, ensure_ascii=False), encoding="utf-8")
                        subprocess.run([str(renderer), str(spec_json)], check=True, capture_output=True)

                        ov_cmd = ["-i", str(video_stage)]
                        for png_p, _, _ in ov_events:
                            ov_cmd += ["-i", str(png_p)]
                        fgraph: list[str] = []
                        cur = "[0:v]"
                        for i, (_, st_s, en_s) in enumerate(ov_events, start=1):
                            nxt = f"[v{i}]"
                            fgraph.append(f"{cur}[{i}:v]overlay=0:0:enable='between(t,{st_s:.3f},{en_s:.3f})'{nxt}")
                            cur = nxt
                        sub_vid = tdir / "subbed.mp4"
                        ov_cmd += [
                            "-filter_complex",
                            ";".join(fgraph),
                            "-map",
                            cur,
                        ]
                        if keep_clip_audio:
                            ov_cmd += ["-map", "0:a:0", "-c:a", "copy"]
                        else:
                            ov_cmd += ["-an"]
                        ov_cmd += ["-c:v", "libx264", "-crf", "19", "-preset", "fast", "-pix_fmt", "yuv420p", str(sub_vid)]
                        _run_ffmpeg(ov_cmd)
                        video_stage = sub_vid

        # 4. Multi-track Audio Mix (Mute + Aligned BGM / 3-Track Sidechain Ducking + Timed SFX Cues)
        bgm_path: Path | None = Path(bgm_override) if bgm_override else None
        if bgm_path is None:
            aligned = pa.get("aligned_audio_track") or {}
            if aligned.get("local_path") and Path(aligned["local_path"]).exists():
                bgm_path = Path(aligned["local_path"])
        sfx_cues_used: list[dict[str, Any]] = []
        sfx_files: list[tuple[Path, int, float]] = []
        if preset.get("burn_sfx", True):
            for cue in pa.get("sfx_cues", []):
                sid = cue.get("at_shot_id")
                if sid in shot_start_ms_map:
                    t_ms = shot_start_ms_map[sid] + int(cue.get("offset_ms", 0))
                    sf = tdir / f"sfx_{cue['asset_id']}_{len(sfx_files)}.wav"
                    _synthesize_placeholder_sfx(cue["asset_id"], sf)
                    sfx_files.append((sf, t_ms, float(cue.get("volume_db", -3.0))))
                    sfx_cues_used.append({"asset_id": cue["asset_id"], "at_ms": t_ms})

        fade_out_st = max(0.0, total_dur - 1.2)
        loudnorm_str = ",loudnorm=I=-14:TP=-1.5:LRA=11" if preset["audio_mix"].get("loudnorm_lufs") else ""

        if mix_rule == "静音原视频声音" and bgm_path and bgm_path.exists():
            # Pure MV BGM paste (with optional SFX cues)
            acmd = ["-i", str(video_stage), "-i", str(bgm_path)]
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
        elif keep_clip_audio and bgm_path and bgm_path.exists():
            # 3-track Sidechain Ducking (when mix_rule == 人声压低背景音 and ducking_db is set) or equal-volume mix
            bgm_vol = float(preset["audio_mix"].get("bgm_volume_db") or -12.0)
            raw_duck = preset["audio_mix"].get("ducking_db")
            use_duck = (mix_rule == "人声压低背景音") and (raw_duck is not None)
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
        else:
            # Direct video + clip audio (or silent) fast export
            acmd = ["-i", str(video_stage), "-c:v", "copy"]
            acmd += ["-c:a", "aac", "-b:a", "192k"] if keep_clip_audio else ["-an"]
            acmd += ["-movflags", "+faststart", str(out_mp4)]
            _run_ffmpeg(acmd)

        shot_windows = [(sr["shot_id"], shot_start_ms_map[sr["shot_id"]] / 1000.0, sr["out_sec"]) for sr in shot_reports]
        _build_final_contact_sheet(out_mp4, shot_windows, final_w, final_h, out_sheet)

    final_info = probe_media(out_mp4)
    report = {
        "run_id": run_id,
        "editing_preset_id": preset_id,
        "editing_preset_name": preset["name"],
        "align_mode": align_mode,
        "mix_rule": mix_rule,
        "wrapper_mode": wrapper_mode,
        "burned_overlays": burned_overlays,
        "sfx_cues_applied": sfx_cues_used,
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
    report_path = out_mp4.with_suffix(".assemble_report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        live["editing_preset_id"] = preset_id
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
            }
        )
        _recompute_summary(live)
        save_run_state(live)
    return report
