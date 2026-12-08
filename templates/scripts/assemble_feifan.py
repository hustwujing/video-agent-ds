#!/usr/bin/env python3
"""声明式后期自动合片引擎：按 execution_plan.json + timeline.json + 生成结果 results.json，
自动执行：
1. 统一视频流参数（480p = 854x480 / 24fps / yuv420p，兼容 generate 镜与 reuse_clean 原片镜）；
2. 自动毫秒级节拍微变速对齐（setpts 将每镜实际时长严丝合缝卡入原片目标时长）；
3. 剥离 AI 生成杂音，铺入母版高清无损对齐 BGM（首尾淡入淡出）；
4. 导出最终可播成片 MP4，并自动生成 10 镜抽帧验收 Contact Sheet。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def probe_duration(video_path: Path) -> float:
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(r.stdout.strip())


def run_ffmpeg(args: list[str]) -> None:
    r = subprocess.run(["ffmpeg", "-y", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({r.returncode}):\n{r.stderr[-800:]}")


def normalize_shot(
    src_video: Path,
    dst_video: Path,
    target_sec: float,
    width: int,
    height: int,
    fps: int,
    fade_in_sec: float = 0.0,
    fade_out_sec: float = 0.0,
    min_speed: float = 0.75,
    max_speed: float = 1.35,
) -> dict[str, Any]:
    actual_sec = probe_duration(src_video)
    # speed_factor = actual / target; pts_scale = target / actual
    # 例如 actual=4.0s, target=3.09s -> speed=1.29x, pts_scale=0.7725
    speed_factor = actual_sec / target_sec if target_sec > 0 else 1.0
    clamped_speed = max(min_speed, min(max_speed, speed_factor))
    pts_scale = 1.0 / clamped_speed

    vf_parts = [
        f"setpts={pts_scale:.6f}*PTS",
        f"fps={fps}",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black",
        "setsar=1",
        "format=yuv420p",
    ]
    if fade_in_sec > 0:
        vf_parts.append(f"fade=t=in:st=0:d={fade_in_sec:.3f}")
    if fade_out_sec > 0 and target_sec > fade_out_sec:
        vf_parts.append(f"fade=t=out:st={target_sec - fade_out_sec:.3f}:d={fade_out_sec:.3f}")

    # 如果变速后仍比 target_sec 略短，使用 tpad=stop_mode=clone 安全补帧到精确 target_sec，再用 -t 截准
    after_speed_sec = actual_sec / clamped_speed
    if after_speed_sec + 0.02 < target_sec:
        pad_extra = (target_sec - after_speed_sec) + 0.1
        vf_parts.insert(1, f"tpad=stop_mode=clone:stop_duration={pad_extra:.3f}")

    run_ffmpeg([
        "-i", str(src_video),
        "-an",
        "-vf", ",".join(vf_parts),
        "-t", f"{target_sec:.3f}",
        "-c:v", "libx264",
        "-crf", "18",
        "-preset", "medium",
        "-movflags", "+faststart",
        str(dst_video),
    ])
    out_dur = probe_duration(dst_video)
    return {
        "src": str(src_video),
        "actual_sec": round(actual_sec, 3),
        "target_sec": round(target_sec, 3),
        "speed_factor": round(clamped_speed, 3),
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
                    "-ss", f"{ts:.2f}",
                    "-i", str(clip),
                    "-frames:v", "1",
                    "-vf", "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2",
                    str(fp),
                ])
                frames.append(fp)
            strip = tdir / f"{sid}_strip.jpg"
            run_ffmpeg([
                "-i", str(frames[0]), "-i", str(frames[1]), "-i", str(frames[2]),
                "-filter_complex", "hstack=inputs=3",
                str(strip),
            ])
            strips.append(strip)
        args: list[str] = []
        for s in strips:
            args += ["-i", str(s)]
        args += ["-filter_complex", f"vstack=inputs={len(strips)}", str(out_jpg)]
        run_ffmpeg(args)


def main() -> None:
    parser = argparse.ArgumentParser(description="Assemble final video from execution_plan.json + generated shot results.")
    parser.add_argument("--plan", required=True, help="Path to execution_plan.json")
    parser.add_argument("--results", required=True, help="Path to results.json mapping shot_id -> {local_path, ...}")
    parser.add_argument("--output", required=True, help="Final output MP4 path")
    parser.add_argument("--sheet", default="", help="Optional verification contact sheet JPG path")
    parser.add_argument("--profile", default="480p", choices=["480p", "720p"])
    args = parser.parse_args()

    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    if plan.get("schema_version") == "template.execution_plan/v2":
        from assemble_v2 import assemble_v2

        report = assemble_v2(Path(args.plan), Path(args.results), Path(args.output),
                             args.profile, Path(args.sheet) if args.sheet else None)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    timeline = json.loads(Path(plan["timeline_spec_local"]).read_text(encoding="utf-8"))

    profile = timeline["render_profiles"][args.profile]
    timing = timeline["timing_policy"]
    t_video_map = {t["shot_id"]: t for t in timeline["tracks"]["video"]}

    out_mp4 = Path(args.output).resolve()
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    report_shots: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        norm_clips: list[tuple[str, Path]] = []

        for idx, ps in enumerate(plan["shots"]):
            sid = ps["shot_id"]
            t_cfg = t_video_map.get(sid, {"target_duration_ms": ps["duration_ms"]})
            target_sec = t_cfg["target_duration_ms"] / 1000.0

            if ps["action"] == "reuse_clean":
                src = Path(ps["source_clip_local"])
                source_kind = "reuse_clean"
            else:
                entry = results.get("shots", results).get(sid)
                if not entry or not entry.get("local_path"):
                    raise RuntimeError(f"Missing generated local_path for shot {sid} in {args.results}")
                src = Path(entry["local_path"])
                source_kind = f"generated({entry.get('model', 'unknown')})"

            if not src.exists():
                raise FileNotFoundError(f"Shot {sid} video not found: {src}")

            fade_in = 0.2 if idx == 0 else 0.0
            fade_out = 0.6 if idx == len(plan["shots"]) - 1 else 0.0
            norm_path = tdir / f"norm_{idx:02d}_{sid}.mp4"
            info = normalize_shot(
                src_video=src,
                dst_video=norm_path,
                target_sec=target_sec,
                width=profile["width"],
                height=profile["height"],
                fps=profile["fps"],
                fade_in_sec=fade_in,
                fade_out_sec=fade_out,
                min_speed=timing["min_speed_factor"],
                max_speed=timing["max_speed_factor"],
            )
            info["shot_id"] = sid
            info["source_kind"] = source_kind
            report_shots.append(info)
            norm_clips.append((sid, norm_path))

        # Concat video stream
        concat_list = tdir / "concat.txt"
        concat_list.write_text("\n".join(f"file '{p}'" for _, p in norm_clips) + "\n", encoding="utf-8")
        video_only = tdir / "video_concat.mp4"
        run_ffmpeg([
            "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-c:v", "libx264", "-crf", str(profile["crf"]), "-preset", profile["preset"],
            "-pix_fmt", "yuv420p", "-r", str(profile["fps"]),
            str(video_only),
        ])

        total_vid_dur = probe_duration(video_only)
        bgm_path = Path(plan["bgm_track_local"])
        fade_out_start = max(0.0, total_vid_dur - 1.5)

        run_ffmpeg([
            "-i", str(video_only),
            "-i", str(bgm_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-t", f"{total_vid_dur:.3f}",
            "-af", f"afade=t=in:st=0:d=0.2,afade=t=out:st={fade_out_start:.3f}:d=1.5",
            "-c:v", "copy",
            "-c:a", profile["audio_codec"],
            "-b:a", profile["audio_bitrate"],
            "-movflags", "+faststart",
            str(out_mp4),
        ])

        if args.sheet:
            sheet_path = Path(args.sheet).resolve()
            sheet_path.parent.mkdir(parents=True, exist_ok=True)
            build_verify_contact_sheet(norm_clips, sheet_path)

    final_dur = probe_duration(out_mp4)
    report = {
        "output_video": str(out_mp4),
        "profile": args.profile,
        "resolution": f"{profile['width']}x{profile['height']}",
        "fps": profile["fps"],
        "final_duration_sec": round(final_dur, 3),
        "file_size_bytes": out_mp4.stat().st_size,
        "shots": report_shots,
    }
    report_path = out_mp4.with_suffix(".assemble_report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
