"""Run one video editing script inside its disposable sandbox."""

import hashlib
import importlib.util
import json
import os
import resource
import signal
import stat
import subprocess
import sys
from collections import deque
from pathlib import Path
from threading import Thread

WORK_DIR = Path("/workspace/edit")
KIT_DIR = Path(__file__).resolve().parent
MAX_OUTPUT_BYTES = 512 * 1024 * 1024
LOG_TAIL_BYTES = 16 * 1024
MAX_ARTIFACTS = 32


def capabilities():
    def probe(args):
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=10)
        except FileNotFoundError:
            return ""
        return result.stdout if result.returncode == 0 else ""

    version = probe(["ffmpeg", "-version"]).splitlines()
    filters = probe(["ffmpeg", "-hide_banner", "-filters"])
    encoders = probe(["ffmpeg", "-hide_banner", "-encoders"])
    font = probe(["fc-match", "-f", "%{file}\n%{family}\n%{lang}", ":lang=zh-cn:style=Bold"]).splitlines()
    cjk_font = (font[1] if len(font) == 3 and Path(font[0]).is_file()
                and any(lang.startswith("zh") for lang in font[2].split("|")) else None)
    return {"ffmpeg": version[0].split()[2] if version else None,
            "filters": [name for name in ("drawtext", "subtitles", "amix", "overlay", "loudnorm", "sidechaincompress")
                        if f" {name} " in filters],
            "encoders": [name for name in ("libx264", "libx265", "libvpx-vp9", "aac", "png", "mjpeg")
                         if f" {name} " in encoders],
            "cjk_font": cjk_font,
            "text_renderer": "ffmpeg_drawtext" if cjk_font and " drawtext " in filters else None,
            "python": sys.version.split()[0],
            "python_packages": [name for name in ("PIL", "numpy", "cv2", "moviepy")
                                if importlib.util.find_spec(name) is not None]}


def inspect_output(output: Path) -> dict:
    try:
        fd = os.open(output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {}
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_OUTPUT_BYTES:
            return {}
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    return {"size": info.st_size, "sha256": digest}


def read_report(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Report is not a regular file")
        raw = source.read(8193)
    result = json.loads(raw)
    if len(raw) > 8192 or not isinstance(result, dict):
        raise ValueError("Invalid report")
    return result


def collect_artifacts(directory, budget):
    if directory.is_symlink() or not directory.is_dir():
        return [], {"code": "invalid_file"}
    items = []
    for path in directory.iterdir():
        name = path.name
        if len(items) == MAX_ARTIFACTS:
            return [], {"code": "too_many"}
        if (not name or len(name) > 120 or name.startswith(".") or name != name.strip()
                or any(ord(char) < 32 or char in "/\\" for char in name)):
            return [], {"code": "invalid_name"}
        ref = inspect_output(path)
        if not ref:
            return [], {"code": "invalid_file", "name": name}
        budget -= ref["size"]
        if budget < 0:
            return [], {"code": "too_large"}
        items.append({"name": name, **ref})
    return sorted(items, key=lambda item: item["name"]), None


def main() -> None:
    job = json.loads((WORK_DIR / "job.json").read_text(encoding="utf-8"))
    output = WORK_DIR / job["output_name"] if job["output_name"] else None
    scratch = WORK_DIR / "work"
    scratch.mkdir(mode=0o700)
    delivery = WORK_DIR / "deliverables"
    delivery.mkdir(mode=0o700)
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": str(KIT_DIR),
        "EDIT_CONTEXT_JSON": str(WORK_DIR / "context.json"),
        "WORK_DIR": str(scratch),
        "EDIT_ARTIFACT_DIR": str(delivery),
        "EDIT_REPORT_JSON": str(WORK_DIR / "report.json"),
        "EDIT_PROGRESS_JSON": str(WORK_DIR / "progress.json"),
    }
    if output is not None:
        env["OUTPUT_PATH"] = str(output)
    if job["has_run"]:
        env["RUN_DIR"] = str(WORK_DIR)
    script = str(WORK_DIR / "script")
    cmd = [sys.executable, script] if job["language"] == "python" else ["/bin/bash", "-e", "-o", "pipefail", script]
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES))
    timed_out = False
    # Pipes let us bound captured logs independently of the output file limit.
    def collect(pipe, chunks):
        with pipe:
            for chunk in iter(lambda: pipe.read(4096), b""):
                chunks.append(chunk)

    with subprocess.Popen(
        cmd, cwd=scratch, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    ) as process:
        logs = [deque(maxlen=LOG_TAIL_BYTES // 4096) for _ in range(2)]
        readers = [Thread(target=collect, args=(pipe, chunks), daemon=True)
                   for pipe, chunks in zip((process.stdout, process.stderr), logs, strict=True)]
        for reader in readers:
            reader.start()
        try:
            process.wait(timeout=job["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            for reader in readers:
                reader.join(timeout=1)
        tails = [b"".join(chunks).decode("utf-8", errors="replace") for chunks in logs]
        result = {"exit_code": process.returncode, "timed_out": timed_out,
                  "stdout": tails[0], "stderr": tails[1]}
    if not timed_out and result["exit_code"] == 0:
        result["output"] = inspect_output(output) if output is not None else {}
        result["artifacts"], result["artifact_error"] = collect_artifacts(
            delivery, MAX_OUTPUT_BYTES - result["output"].get("size", 0))
        try:
            result["report"] = read_report(WORK_DIR / "report.json")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            result["artifact_error"] = result["artifact_error"] or {"code": "invalid_report"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[1:] == ["--capabilities"]:
        print(json.dumps(capabilities(), ensure_ascii=False))
    else:
        main()
