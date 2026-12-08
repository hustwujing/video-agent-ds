#!/usr/bin/env python3
"""平台适配层本地预处理 + 项目隔离哈希上传缓存工具（零第三方依赖，仅依赖 ffmpeg/ffprobe）。

功能：
1. strip-audio：无损剥离原片音轨（ffmpeg -an -c:v copy），可选同时按 [trim_start_ms, trim_end_ms] 裁剪精华片段；
2. pad-image：自动检测参考图最小边，小于 min_side（默认 320px）时以纯白边居中扩展至 >= min_side（不拉伸角色比例）；
3. prepare-plan：读取 execution_plan.json，自动为所有本地就绪的视频切片和角色参考图执行预处理，输出预处理清单；
4. UploadCache：按 (project_id, sha256) 记录与查询 updream asset upload 结果，自动加短哈希后缀防同目录重名失败。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_image_size(path: Path) -> tuple[int, int]:
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=s=x:p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    w_s, h_s = r.stdout.strip().split("x")
    return int(w_s), int(h_s)


def run_ffmpeg(args: list[str]) -> None:
    r = subprocess.run(["ffmpeg", "-y", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({r.returncode}):\n{r.stderr[-800:]}")


def pad_image_min_side(src: Path, dst: Path, min_side: int = 320) -> dict[str, Any]:
    w, h = probe_image_size(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if w >= min_side and h >= min_side:
        if src.resolve() != dst.resolve():
            dst.write_bytes(src.read_bytes())
        return {"src": str(src), "dst": str(dst), "orig_size": [w, h], "out_size": [w, h], "padded": False}

    out_w = max(w, min_side)
    out_h = max(h, min_side)
    # 保证偶数尺寸，且白底居中补边绝不扭曲角色身形比例
    out_w += out_w % 2
    out_h += out_h % 2
    run_ffmpeg([
        "-i", str(src),
        "-vf", f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=white",
        str(dst),
    ])
    nw, nh = probe_image_size(dst)
    return {"src": str(src), "dst": str(dst), "orig_size": [w, h], "out_size": [nw, nh], "padded": True}


def prepare_video_clip(
    src: Path,
    dst: Path,
    strip_audio: bool = True,
    trim_ms: tuple[int, int] | None = None,
) -> dict[str, Any]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    args: list[str] = []
    if trim_ms is not None:
        start_s = trim_ms[0] / 1000.0
        dur_s = max(0.1, (trim_ms[1] - trim_ms[0]) / 1000.0)
        args += ["-ss", f"{start_s:.3f}", "-i", str(src), "-t", f"{dur_s:.3f}"]
        # 精确裁剪时重编码视频确保精确起止帧，避免关键帧漂移
        args += ["-c:v", "libx264", "-crf", "18", "-preset", "fast", "-pix_fmt", "yuv420p"]
    else:
        args += ["-i", str(src), "-c:v", "copy"]

    if strip_audio:
        args += ["-an"]
    else:
        args += ["-c:a", "aac", "-b:a", "192k"] if trim_ms is not None else ["-c:a", "copy"]

    args += ["-movflags", "+faststart", str(dst)]
    run_ffmpeg(args)
    return {
        "src": str(src),
        "dst": str(dst),
        "strip_audio": strip_audio,
        "trim_ms": list(trim_ms) if trim_ms else None,
        "sha256": sha256_file(dst),
    }


class UploadCache:
    """按 (project_id, sha256) 隔离的本地上传缓存，避免 updream asset upload 同目录重名冲突。"""

    def __init__(self, cache_path: Path) -> None:
        self.cache_path = cache_path
        if cache_path.exists():
            self.data = json.loads(cache_path.read_text(encoding="utf-8"))
        else:
            self.data = {"schema_version": "template.upload_cache/v1", "projects": {}}

    def get(self, project_id: str, file_path: Path) -> dict[str, Any] | None:
        digest = sha256_file(file_path)
        return self.data.get("projects", {}).get(project_id, {}).get(digest)

    def put(self, project_id: str, file_path: Path, asset_id: str, url: str, remote_name: str) -> dict[str, Any]:
        digest = sha256_file(file_path)
        entry = {
            "sha256": digest,
            "local_path": str(file_path.resolve()),
            "remote_name": remote_name,
            "asset_id": asset_id,
            "url": url,
        }
        self.data.setdefault("projects", {}).setdefault(project_id, {})[digest] = entry
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return entry

    @staticmethod
    def safe_remote_name(file_path: Path) -> str:
        short_hash = sha256_file(file_path)[:8]
        return f"{file_path.stem}_{short_hash}{file_path.suffix}"


def prepare_plan_assets(plan_path: Path, work_dir: Path) -> dict[str, Any]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    work_dir.mkdir(parents=True, exist_ok=True)
    videos_out: dict[str, Any] = {}
    images_out: dict[str, Any] = {}
    seen_img_paths: dict[str, dict[str, Any]] = {}

    for shot in plan.get("video_shots", []):
        if shot["action"] == "直接复用原片（0 成本）":
            continue
        pp = shot.get("preprocess_actions", {})
        min_side = int(pp.get("min_ref_image_side_px", 320))
        strip_audio = bool(pp.get("strip_source_audio", False))
        trim_ms = tuple(pp["trim_source_ms"]) if pp.get("trim_source_ms") else None

        for rv in shot.get("ref_videos", []):
            lp = rv.get("local_path")
            if lp and Path(lp).exists():
                src = Path(lp)
                suffix = "_silent" if strip_audio else ""
                if trim_ms:
                    suffix += f"_{trim_ms[0]}_{trim_ms[1]}"
                dst = work_dir / "clips" / f"{shot['shot_id']}{suffix}.mp4"
                info = prepare_video_clip(src, dst, strip_audio=strip_audio, trim_ms=trim_ms)
                info["recommended_upload_name"] = UploadCache.safe_remote_name(dst)
                videos_out[shot["shot_id"]] = info

        for ri in shot.get("ref_images", []):
            lp = ri.get("local_path")
            if lp and Path(lp).exists():
                key = str(Path(lp).resolve())
                if key not in seen_img_paths:
                    src = Path(lp)
                    dst = work_dir / "images" / f"{ri.get('pack_id', 'ref')}_{src.name}"
                    info = pad_image_min_side(src, dst, min_side=min_side)
                    info["sha256"] = sha256_file(dst)
                    info["recommended_upload_name"] = UploadCache.safe_remote_name(dst)
                    seen_img_paths[key] = info
                images_out[key] = seen_img_paths[key]

    manifest = {
        "schema_version": "template.preprocessed_assets/v1",
        "plan_path": str(plan_path.resolve()),
        "work_dir": str(work_dir.resolve()),
        "videos": videos_out,
        "images": list(images_out.values()),
    }
    out_file = work_dir / "preprocessed_manifest.json"
    out_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Preprocess local template assets (mute, trim, min-side pad, hash cache).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("prepare-plan", help="Preprocess all locally available assets referenced by an execution_plan.json")
    p_plan.add_argument("--plan", required=True, help="Path to execution_plan.json")
    p_plan.add_argument("--work-dir", required=True, help="Output directory for preprocessed clips & images")

    p_img = sub.add_parser("pad-image", help="Ensure image min side >= min_side px via white padding")
    p_img.add_argument("--src", required=True)
    p_img.add_argument("--dst", required=True)
    p_img.add_argument("--min-side", type=int, default=320)

    p_vid = sub.add_parser("prepare-video", help="Strip audio and/or trim video clip")
    p_vid.add_argument("--src", required=True)
    p_vid.add_argument("--dst", required=True)
    p_vid.add_argument("--keep-audio", action="store_true")
    p_vid.add_argument("--trim-start-ms", type=int, default=None)
    p_vid.add_argument("--trim-end-ms", type=int, default=None)

    args = parser.parse_args()
    if args.cmd == "prepare-plan":
        res = prepare_plan_assets(Path(args.plan), Path(args.work_dir))
        print(
            f"Preprocessed {len(res['videos'])} videos, {len(res['images'])} images "
            f"(padded={sum(1 for i in res['images'] if i['padded'])}) -> {Path(args.work_dir) / 'preprocessed_manifest.json'}"
        )
    elif args.cmd == "pad-image":
        print(json.dumps(pad_image_min_side(Path(args.src), Path(args.dst), args.min_side), ensure_ascii=False, indent=2))
    elif args.cmd == "prepare-video":
        trim = (args.trim_start_ms, args.trim_end_ms) if (args.trim_start_ms is not None and args.trim_end_ms is not None) else None
        print(json.dumps(prepare_video_clip(Path(args.src), Path(args.dst), strip_audio=not args.keep_audio, trim_ms=trim), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
