"""Restore only explicitly referenced uploads before the local plan compiler."""
import json
from pathlib import Path
import re
import tempfile
from time import monotonic

from shared import db
from shared.runtime_config import value
from shared.storage_budget import require_space
from shared.storyboard_storage import run as transfer
from shared.workspace import workspace_key


# Upload index wire limits also enforced by core.uploads; not a second cache.
INDEX_BYTES = 4 * 1024 * 1024
INDEX_ITEMS = 2048
MAX_REFERENCES = 64
UPLOAD_ID = re.compile(r'upl_[0-9a-f]{8,16}', re.IGNORECASE)


def selected(arguments, root, manifest):
    root = Path(root).resolve()
    ids, paths = set(), set()
    pending = [arguments]
    visited = 0
    while pending:
        visited += 1
        if visited > 10000:
            raise ValueError('上传引用超过结构校验上限')
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(child for key, child in item.items()
                           if key not in {'remove_refs', 'remove_characters'})
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            parts = [part.strip() for part in item.split(',')]
            if parts and all(part.startswith('upload:') or UPLOAD_ID.fullmatch(part) for part in parts):
                for part in parts:
                    token = part.removeprefix('upload:')
                    if not UPLOAD_ID.fullmatch(token):
                        raise ValueError('上传引用格式无效')
                    ids.add(token)
            elif item.startswith(str(root / 'runs/uploads') + '/'):
                paths.add(workspace_key(item[len(str(root)) + 1:]))
        if len(ids) + len(paths) > MAX_REFERENCES:
            raise ValueError('本次上传引用超过 64 个')
    if not ids and not paths:
        return {}
    index = root / 'runs/uploads/index.json'
    if not index.is_file():
        raise ValueError('当前对话缺少原上传索引，请重新选择附件')
    with index.open('rb') as stream:
        raw = stream.read(INDEX_BYTES + 1)
    if len(raw) > INDEX_BYTES:
        raise ValueError('上传索引超过 4 MiB 上限')
    data = json.loads(raw)
    rows = data.get('items') if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > INDEX_ITEMS:
        raise ValueError('上传索引结构或数量无效')
    chosen, seen, matched = {}, set(), set()
    for row in rows:
        token = row.get('upload_id') if isinstance(row, dict) else None
        if not isinstance(token, str) or not UPLOAD_ID.fullmatch(token) or token in seen:
            raise ValueError('上传索引身份无效或重复')
        seen.add(token)
        local = row.get('local_path')
        name = local[len(str(root)) + 1:] if isinstance(local, str) and local.startswith(str(root) + '/') else None
        if token not in ids and name not in paths:
            continue
        if not name or not name.startswith('runs/uploads/'):
            raise ValueError('原上传路径不属于当前对话工作区')
        name = workspace_key(name)
        if not (root / name).resolve().is_relative_to(root):
            raise ValueError('原上传路径不能跳出当前对话工作区')
        # The authenticated, fenced SQL workspace is the authority. A permitted
        # conversation copy retains the original index's conversation IDs;
        # those historical fields must not become a second permission system.
        ref = manifest.get(name)
        if (not isinstance(ref, dict) or len(db.encode(ref).encode()) > 16384
                or type(ref.get('size')) is not int or not 0 < ref['size'] <= value('MAX_UPLOAD_BYTES')
                or ref.get('sha256') != row.get('sha256') or ref['size'] != row.get('size_bytes')
                or not isinstance(ref.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', ref['sha256'])):
            raise ValueError('原上传文件缺失或与已保存的准确对象不一致，请重新选择附件')
        chosen[name] = ref
        matched.add(token)
    if ids - matched or paths - chosen.keys():
        raise ValueError('当前对话找不到指定上传素材，请重新选择附件')
    return chosen


def hydrate(arguments, root, manifest, store, *, check, deadline):
    chosen = selected(arguments, root, manifest)
    # Always fetch the exact immutable object. Existence of a local same-name
    # file is not proof of identity, including after a failed previous compiler.
    for name, ref in sorted(chosen.items()):
        if check:
            check()
        if monotonic() >= deadline:
            raise TimeoutError('上传参考恢复已到工具总时限')
        require_space(root, ref['size'])
        target = Path(root) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.plan-upload-', dir=root) as folder:
            stage = Path(folder) / 'media'
            transfer(store, 'get', stage, ref=ref, check=check, deadline=deadline, purpose='plan_upload')
            if check:
                check()
            stage.replace(target)
    return chosen
