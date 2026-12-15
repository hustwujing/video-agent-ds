"""Bounded, owner-scoped parsing of files materialized from object storage."""
import os
from pathlib import Path
import shutil
import subprocess

from .errors import Failure, OperationError
from .process import run
from .settings import DATA

DOCUMENT_TYPES = {".pdf", ".doc", ".docx"}
from .runtime_config import value

MAX_TEXT = value("DOCUMENT_TEXT_BYTES")
MAX_PREVIEW = value("DOCUMENT_PREVIEW_BYTES")
HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"}


def is_heif(header):
    return header[4:8] == b"ftyp" and any(
        header[offset:offset + 4] in HEIF_BRANDS for offset in (8, *range(16, len(header), 4))
    )


def parse(source, kind, *, page=None, check=None, image_side=1536, image_quality=4):
    if not 128 <= image_side <= 1536 or not 2 <= image_quality <= 20:
        raise ValueError('Invalid bounded image preview settings')
    work = source.parent
    inside = "/work/" + source.name
    output = work / ("source.txt" if kind in DOCUMENT_TYPES else "preview.jpg")
    parser = Path(__file__).with_name("document_parser.py")
    env = {"PATH": "/usr/bin:/bin", "HOME": "/work", "TMPDIR": "/work", "LANG": "C.UTF-8"}
    argv = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--cap-drop", "ALL",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/etc",
            "--ro-bind", "/etc/fonts", "/etc/fonts", "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind", "/etc/alternatives", "/etc/alternatives",
            "--bind", str(work), "/work",
            "--ro-bind", str(parser), "/parser.py", "--chdir", "/work",
            "/usr/bin/prlimit", "--as=805306368", "--cpu=45", "--nofile=128",
            f"--fsize={MAX_TEXT}", "--"]
    if kind == "image":
        with source.open("rb") as stream:
            heif = is_heif(stream.read(64))
        if heif:
            runtime = DATA / "bin" / "heif-runtime" / "usr"
            if (runtime / "bin/heif-convert").is_file():
                command = [argv[0], "--ro-bind", str(runtime), "/heif", *argv[1:],
                           "/heif/bin/heif-convert", "--quiet", inside, "/work/decoded.jpg"]
                try:
                    decoded = run(command, env=env, timeout=value("HEIF_TIMEOUT_SECONDS"), check=check,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except subprocess.TimeoutExpired:
                    decoded = None
                if decoded is not None and decoded.returncode == 0:
                    outputs = sorted(work.glob("decoded*.jpg"))
                    if outputs:
                        inside = "/work/" + outputs[0].name
    if kind == ".pdf":
        pages = ["-f", str(page), "-l", str(page)] if page else []
        command = ["pdftotext", *pages, "-enc", "UTF-8", inside, "/work/source.txt"]
    elif kind == "pdf-image":
        command = ["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", "1536", "-jpeg",
                   "-singlefile", inside, "/work/preview"]
    elif kind == ".docx":
        command = ["python3", "/parser.py", inside, "/work/source.txt"]
    elif kind == ".doc":
        runtime = DATA / "bin" / "antiword-runtime" / "usr"
        if not (runtime / "bin/antiword").is_file():
            raise OperationError(Failure("parser_unavailable", "当前服务缺少旧版 Word 解析组件", "document_read"))
        argv[1:1] = ["--ro-bind", str(runtime), "/antiword"]
        env["ANTIWORDHOME"] = "/antiword/share/antiword"
        command = ["/antiword/bin/antiword", "-m", "UTF-8.txt", inside]
    else:
        command = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-filter_threads", "1",
                   "-max_alloc", "268435456", "-protocol_whitelist", "file,pipe", "-i", inside,
                   "-frames:v", "1", "-vf", f"scale='min({image_side},iw)':'min({image_side},ih)':force_original_aspect_ratio=decrease",
                   "-threads", "1", "-q:v", str(image_quality), "/work/preview.jpg"]
    if not os.path.isfile(argv[0]) or (kind != ".doc" and not shutil.which(command[0], path=env["PATH"])):
        raise OperationError(Failure("parser_unavailable", "当前服务缺少文件解析组件", "document_read"))
    try:
        if kind == ".doc":
            with output.open("wb") as out:
                result = run(argv + command, env=env, timeout=value("DOCUMENT_TIMEOUT_SECONDS"), check=check, stdout=out, stderr=subprocess.DEVNULL)
        else:
            result = run(argv + command, env=env, timeout=value("DOCUMENT_TIMEOUT_SECONDS"), check=check,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise OperationError(Failure("file_parse_timeout", "文件解析超时", "document_read")) from None
    if result.returncode or not output.is_file():
        raise OperationError(Failure("file_parse_failed", "文件无法解析，可能已损坏、加密或超出解析限制",
                                     "document_read", "请检查文件能否打开，或分拆后重新上传"))
    if kind not in DOCUMENT_TYPES and not 0 < output.stat().st_size <= MAX_PREVIEW:
        raise OperationError(Failure("image_preview_too_large", "图片预览超出识别大小限制", "document_read"))
    return output
