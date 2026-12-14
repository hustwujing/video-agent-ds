"""Inspect the sandbox environment and validate Agent delivery receipts."""

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WORK_DIR = Path("/workspace/edit")
KIT_DIR = Path(__file__).resolve().parent
MAX_OUTPUT_BYTES = 512 * 1024 * 1024
MAX_ARTIFACTS = 32


def capabilities():
    """Probe this sandbox with bounded output and a shared 20 second deadline."""
    deadline = time.monotonic() + 20
    probes = {}

    def probe(name, args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            probes[name] = "timeout"
            return ""
        try:
            with tempfile.TemporaryFile() as output:
                result = subprocess.run(args, stdout=output, stderr=subprocess.DEVNULL,
                                        timeout=min(5, remaining))
                output.seek(0)
                raw = output.read(65537)
            probes[name] = "available" if result.returncode == 0 and len(raw) <= 65536 else "unverified"
            return raw.decode(errors="replace") if probes[name] == "available" else ""
        except FileNotFoundError:
            probes[name] = "missing"
        except subprocess.TimeoutExpired:
            probes[name] = "timeout"
        except OSError:
            probes[name] = "unverified"
        return ""

    version = probe("ffmpeg", ["ffmpeg", "-version"]).splitlines()
    filters = probe("filters", ["ffmpeg", "-hide_banner", "-filters"])
    encoders = probe("encoders", ["ffmpeg", "-hide_banner", "-encoders"])
    font = probe("cjk_font", ["fc-match", "-f", "%{file}\n%{family}\n%{lang}", ":lang=zh-cn:style=Bold"]).splitlines()
    cjk_font = (font[1] if len(font) == 3 and Path(font[0]).is_file()
                and any(lang.startswith("zh") for lang in font[2].split("|")) else None)
    packages = {}
    for name in ("PIL", "numpy", "cv2", "moviepy", "av", "pydub", "pypdf", "docx", "openpyxl"):
        try:
            packages[name] = "installed" if importlib.util.find_spec(name) else "missing"
        except (ImportError, ValueError, AttributeError):
            packages[name] = "unverified"
    return {"source": "current_sandbox", "probe_status": probes,
            "ffmpeg": version[0].split()[2] if version and len(version[0].split()) > 2 else None,
            "filters": [name for name in ("drawtext", "subtitles", "amix", "overlay", "loudnorm", "sidechaincompress", "zoompan", "xfade")
                        if f" {name} " in filters],
            "encoders": [name for name in ("libx264", "libx265", "libvpx-vp9", "aac", "png", "mjpeg")
                         if f" {name} " in encoders],
            "cjk_font": cjk_font,
            "text_renderer": "ffmpeg_drawtext" if cjk_font and " drawtext " in filters else None,
            "python": sys.version.split()[0], "platform": sys.platform,
            "python_packages": [name for name, status in packages.items() if status == "installed"],
            "package_status": packages,
            "package_note": "installed only verifies module discovery; import and operation must be checked before use"}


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


if __name__ == "__main__":
    if sys.argv[1:] != ["--capabilities"]:
        raise SystemExit("Direct script execution was removed; use the sandbox Agent")
    print(json.dumps(capabilities(), ensure_ascii=False))
