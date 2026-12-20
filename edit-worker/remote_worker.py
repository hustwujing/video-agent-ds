"""Inspect the sandbox environment and validate Agent delivery receipts."""

import hashlib
import importlib.util
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

WORK_DIR = Path("/workspace/edit")
KIT_DIR = Path(__file__).resolve().parent
MAX_OUTPUT_BYTES = 512 * 1024 * 1024
MAX_ARTIFACTS = 32
PROBE_BYTES = 65536
PACKAGE_LIMIT = 256

# Candidates describe uses, not a promise that any dependency is installed.
TASK_TOOLS = {
    "image_vector": {"python": ["PIL", "cv2", "imageio", "cairosvg", "psd_tools", "rembg"],
                     "commands": ["magick", "convert", "identify", "inkscape", "rsvg-convert"]},
    "video_audio": {"python": ["av", "moviepy", "pydub", "librosa", "soundfile", "faster_whisper"],
                    "commands": ["ffmpeg", "ffprobe"]},
    "pdf": {"python": ["pypdf", "fitz", "pdfplumber", "pdf2image", "reportlab"],
            "commands": ["pdftotext", "pdftoppm", "qpdf", "mutool", "gs"]},
    "office": {"python": ["docx", "pptx", "openpyxl", "xlsxwriter", "odf"],
               "commands": ["libreoffice", "soffice", "pandoc"]},
    "data_science": {"python": ["numpy", "pandas", "polars", "pyarrow", "scipy", "sklearn", "sympy", "duckdb"],
                     "commands": ["sqlite3"]},
    "charts_animation": {"python": ["matplotlib", "seaborn", "manim", "plotly"],
                         "commands": ["manim", "dot", "latex", "dvisvgm"]},
    "ocr": {"python": ["pytesseract"], "commands": ["tesseract"]},
    "web_markup": {"python": ["playwright", "bs4", "lxml", "yaml", "jinja2"],
                   "commands": ["node", "npm", "chromium", "chromium-browser", "google-chrome"]},
    "archives_files": {"python": [], "commands": ["file", "zip", "unzip", "tar", "gzip", "7z", "jq", "xxd", "hexdump", "od"]},
}


def probe_command(args, deadline):
    """Read at most 64 KiB, kill the probe group on failure, and never use a shell."""
    stop = min(deadline, time.monotonic() + 5)
    if stop <= time.monotonic():
        return "timeout", ""
    try:
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
    except FileNotFoundError:
        return "missing", ""
    except OSError:
        return "unverified", ""
    try:
        raw = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = stop - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    return "timeout", ""
                part = os.read(process.stdout.fileno(), min(8192, PROBE_BYTES + 1 - len(raw)))
                raw.extend(part)
                if len(raw) > PROBE_BYTES:
                    return "output_limit", ""
                if not part:
                    break
        status = process.wait(timeout=max(0.001, stop - time.monotonic()))
        return ("available", raw.decode(errors="replace")) if status == 0 else ("unverified", "")
    except subprocess.TimeoutExpired:
        return "timeout", ""
    except OSError:
        return "unverified", ""
    finally:
        # Descendants must not outlive a timed out/version probe or keep its pipe open.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.stdout.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass


def installed_distributions(probe):
    """Inventory the image interpreter without network checks or workspace imports."""
    raw = probe("python_distributions", [sys.executable, "-I", "-m", "pip", "--isolated",
                "--disable-pip-version-check", "list", "--format=json"])
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("Invalid package inventory")
        result = []
        for row in rows[:PACKAGE_LIMIT]:
            name, version = row.get("name"), row.get("version")
            if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name)
                    or not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_.+!-]{1,40}", version)):
                raise ValueError("Invalid package metadata")
            result.append({"name": name, "version": version})
        return {"status": "truncated" if len(rows) > PACKAGE_LIMIT else "complete", "items": result,
                "scope": "isolated Python interpreter; custom PYTHONPATH packages may not appear"}
    except (ValueError, TypeError, AttributeError):
        return {"status": "unverified", "items": []}


def capabilities():
    """Probe this sandbox with bounded output and a shared 20 second deadline."""
    deadline = time.monotonic() + 20
    probes = {}

    def probe(name, args):
        status, text = probe_command(args, deadline)
        probes[name] = status
        return text

    version = probe("ffmpeg", ["ffmpeg", "-version"]).splitlines()
    filters = probe("filters", ["ffmpeg", "-hide_banner", "-filters"])
    encoders = probe("encoders", ["ffmpeg", "-hide_banner", "-encoders"])
    font = probe("cjk_font", ["fc-match", "-f", "%{file}", ":lang=zh-cn:style=Bold"])
    face = (probe("cjk_face", ["fc-query", "--index", "0", "-f", "%{family}\n%{lang}", font]).splitlines()
            if font and Path(font).is_file() else [])
    cjk_font = face[0] if len(face) == 2 and any(lang.startswith("zh") for lang in face[1].split("|")) else None
    card_filters = all(f" {name} " in filters for name in
                       ("drawtext", "alphaextract", "bbox", "metadata", "split", "nullsink", "overlay"))
    packages = {}
    for name in sorted({name for group in TASK_TOOLS.values() for name in group["python"]}):
        if time.monotonic() >= deadline:
            packages[name] = "unverified"
            continue
        try:
            packages[name] = "installed" if importlib.util.find_spec(name) else "missing"
        except (ImportError, ValueError, AttributeError):
            packages[name] = "unverified"
    commands = {}
    for name in sorted({name for group in TASK_TOOLS.values() for name in group["commands"]}):
        commands[name] = ("unverified" if time.monotonic() >= deadline
                          else "discovered" if shutil.which(name) else "missing")
    distributions = installed_distributions(probe)
    return {"source": "current_sandbox", "probe_status": probes,
            "ffmpeg": version[0].split()[2] if version and len(version[0].split()) > 2 else None,
            "filters": [name for name in ("drawtext", "subtitles", "amix", "overlay", "loudnorm", "sidechaincompress", "zoompan", "xfade")
                        if f" {name} " in filters],
            "encoders": [name for name in ("libx264", "libx265", "libvpx-vp9", "aac", "png", "mjpeg")
                         if f" {name} " in encoders],
            "cjk_font": cjk_font,
            "text_renderer": "ffmpeg_drawtext" if cjk_font and card_filters and " png " in encoders else None,
            "python": sys.version.split()[0], "platform": sys.platform,
            "python_packages": [name for name, status in packages.items() if status == "installed"],
            "package_status": packages,
            "package_note": "installed only verifies module discovery; import and operation must be checked before use",
            "command_status": commands, "python_distributions": distributions, "task_tools": TASK_TOOLS,
            "inventory_note": "Task tools are candidates, not verified workflows. Check status, then a small real operation. "
                              "An installed browser/OCR/ASR library does not prove browser binaries, language data or model weights exist. "
                              "Missing or unlisted tools do not restrict input file types; inspect other local tools within task scope. "
                              "This inventory grants no network, installation, payment or external upload permission."}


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
