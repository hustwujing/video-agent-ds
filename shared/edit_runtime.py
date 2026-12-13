"""Identity of the deployed editing runner and its measured remote capabilities."""
import hashlib
import re

from . import db
from .settings import ROOT, MAX_INPUT_FILES
from .task_contract import validate_input_mode

RUNNER_FILES = ("remote_worker.py", "edit_kit.py")
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm"}
VIDEO_TARGETS = {"post_output", "shot_take"}


def validate_script_inputs(spec):
    """Validate bounded selection before admission; never infer files from code."""
    selections = []
    for field in ('upload_ids', 'workspace_paths'):
        items = spec.get(field, [])
        if (not isinstance(items, list) or len(items) > MAX_INPUT_FILES
                or any(not isinstance(item, str) or not 1 <= len(item) <= 1000 for item in items)):
            raise ValueError(f'{field} 须为文件引用列表，每次最多选择 {MAX_INPUT_FILES} 个文件')
        selections.append(set(items))
    count = sum(len(items) for items in selections)
    if count > MAX_INPUT_FILES:
        raise ValueError(f'每次脚本任务最多选择 {MAX_INPUT_FILES} 个文件')
    validate_input_mode(spec.get('input_mode'), bool(count), 'workspace_paths 或 upload_ids')
    from .edit_selectors import validate_selectors
    validate_selectors(spec)


def bundle():
    files = {name: (ROOT / "edit-worker" / name).read_bytes() for name in RUNNER_FILES}
    version = hashlib.sha256(b"\0".join(files.values())).hexdigest()
    return files, version


def profile():
    _, version = bundle()
    with db.tx() as cur:
        cur.execute("SELECT capabilities FROM edit_runtime_profiles WHERE runner=%s AND is_deleted=0 ORDER BY checked_at DESC LIMIT 1",
                    (version,))
        row = cur.fetchone()
    return db.decode(row["capabilities"]) if row else {"source": "aliyun", "verified": False, "runner": version}


def checked_extension(ext, target):
    valid = isinstance(ext, str) and re.fullmatch(r"\.[a-z0-9]{1,12}", ext)
    if not valid or (target in {"post_output", "shot_take"} and ext not in VIDEO_EXTENSIONS):
        raise ValueError("成片或镜头输出必须是 MP4、MOV 或 WebM。其他文件请选择普通产物")
    return ext


def script_output(target=None, extension=None):
    target = (target or "artifact").strip().lower()
    if target not in VIDEO_TARGETS | {"artifact", "report"}:
        raise ValueError("请选择有效的脚本交付方式")
    extension = (extension or "").strip().lower()
    if target == "report" and extension:
        raise ValueError("报告任务通过 edit_kit.report() 返回结果，无需设置文件扩展名")
    if not extension:
        return target, ".mp4" if target in VIDEO_TARGETS else ""
    if not extension.startswith("."):
        extension = "." + extension
    return target, checked_extension(extension, target)
