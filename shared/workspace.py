"""Resolve conversation files by their persisted workspace names."""
from . import run_state
import mimetypes
import re
from pathlib import Path, PurePosixPath

from .business import checked_id
from .objects import WORKSPACE, portable_json


def asset_filename(name):
    # Copies retain the source conversation's storage name.
    return re.sub(r"^(?:[0-9a-f]{32}-|[0-9a-f]{8}-\d+-)", "", name, count=1)


def workspace_key(name):
    key = PurePosixPath(name)
    if (not key.parts or key.is_absolute() or ".." in key.parts or key.as_posix() != name
            or "\\" in name or any(ord(char) < 32 for char in name)):
        raise ValueError("请使用工作区文件清单中的相对路径")
    return name


def file_info(name, ref):
    return {"path": name, "size_bytes": ref["size"],
            "media_type": mimetypes.guess_type(name)[0] or "application/octet-stream"}


def metadata(manifest):
    return {name: ref for name, ref in manifest.items() if portable_json(name)}


def generation_inputs(value, *, job_id=None):
    """Archived output versions remain persisted but are not generation inputs."""
    if isinstance(value,dict):
        result={k:generation_inputs(v) for k,v in value.items() if k not in {'takes','receipt_replays'}}
        if 'video_shots' in value:
            from .video_continuation import graph, selected_take
            shots,parents=graph(value['video_shots'])
            selected=[]
            for source in set(parents.values()):
                if shots[source].get('status')=='completed':selected.append(selected_take(shots[source]))
                if job_id:
                    selected.extend(take for take in shots[source].get('takes', []) if take.get('media_job_id')==job_id)
            result['continuation_sources']=selected
        return result
    if isinstance(value,list):return [generation_inputs(v) for v in value]
    return value


def references(value, root, manifest):
    """Yield workspace names referenced by already-compiled run metadata."""
    if isinstance(value, dict):
        for child in value.values():
            yield from references(child, root, manifest)
    elif isinstance(value, list):
        for child in value:
            yield from references(child, root, manifest)
    elif isinstance(value, str):
        for prefix in (str(root) + "/", WORKSPACE + "/"):
            if value.startswith(prefix):
                name = value[len(prefix):]
                if name in manifest:
                    yield name
                break


def read_state(root, run_id):
    if not run_id:
        return {}
    path = root / "runs" / checked_id(run_id) / "run_state.json"
    return run_state.read(path) if path.is_file() else {}


def hydrate_named(store, manifest, root, names, progress=None):
    keys = {require_file(manifest, name) for name in names}
    chosen = {name: manifest[name] for name in sorted(keys) if not (root / name).is_file()}
    if progress:
        for index,(name,ref) in enumerate(chosen.items(),1):
            progress(index,len(chosen))
            store.hydrate({name:ref},root,portable=True)
    else:
        store.hydrate(chosen, root, portable=True)


def require_file(manifest, name):
    key = workspace_key(name)
    if key not in manifest:
        raise ValueError("当前对话工作区中没有该文件")
    return key


def pick_take(row, payload):
    """Use one selector for preflight and the local plan compiler."""
    takes = row.get('takes') or []
    take_id = str(payload.get('take_id') or '').strip()
    index = payload.get('take_index')
    version = payload.get('version')
    if (sum((bool(take_id), index is not None, version is not None)) != 1
            or (version is not None and type(version) is not int)):
        raise ValueError('请指定唯一版本编号或序号')
    if take_id:
        index = next((i for i, t in enumerate(takes) if t.get('take_id') == take_id), -1)
    elif version is not None:
        index = next((i for i, t in enumerate(takes) if t.get('version') == version), -1)
    if type(index) is not int or not 0 <= index < len(takes):
        raise ValueError('找不到指定版本，请刷新方案后核对版本')
    take = takes[index]
    path = take.get('local_path')
    if not isinstance(path, str) or not path.startswith(('/', WORKSPACE + '/')) or '..' in Path(path).parts:
        raise ValueError('所选版本缺少平台原件，请核对文件')
    return index, take


def _take_name(root, manifest, run, target, take, *, video):
    from .direct_execution import request_key
    from .direct_takes import asset_id
    version = take.get('version')
    job = take.get('media_job_id')
    name = next(references(take.get('local_path'), root, manifest), None)
    allowed = ('mp4',) if video else ('png', 'jpg')
    ref = manifest.get(name) if name else None
    if (type(version) is not int or version < 1 or take.get('take_id') != f'{target}_v{version}'
            or name not in {f'runs/{run}/generated/{target}_v{version}.{ext}' for ext in allowed}
            or not isinstance(job, str) or not re.fullmatch('[0-9a-f]{32}', job)
            or take.get('asset_id') != asset_id(job, target) or take.get('task_id') != request_key(job, target)
            or not isinstance(ref, dict) or not isinstance(ref.get('sha256'), str)
            or not re.fullmatch('[0-9a-f]{64}', ref['sha256']) or ref['sha256'] != take.get('sha256')
            or type(ref.get('size')) is not int or ref['size'] <= 0
            or type(take.get('size')) is not int or ref['size'] != take['size']):
        raise ValueError('所选版本的平台原件缺失或不一致，请核对文件')
    return workspace_key(name)


def require_take_selection(root, manifest, state, args):
    """Check each explicit choice against the original manifest before patching the plan."""
    from .research_selection import _design_operations
    selected = [op.get('payload', {}) for op in _design_operations(args) if op.get('stage') == 'select_take']
    if not selected:
        return
    from .direct_story import _index
    index = _index(state, retained=True)
    for payload in selected:
        target = str(payload.get('shot_id') or payload.get('design_id') or payload.get('target_id') or '').strip()
        if target not in index:
            raise ValueError('当前方案找不到指定的版本目标')
        role, row = index[target]
        _, take = pick_take(row, payload)
        _take_name(root, manifest, state['run_id'], target, take, video=role == 'video')


def video_names(root, manifest, state, source):
    """Stage the selected direct Take only. Never replace a missing result with source footage."""
    if source in {"post", "post_output", "final", "latest_post"}:
        outputs = state.get("post_outputs") or []
        return set(references(outputs[-1].get("output_video"), root, manifest)) if outputs else set()
    # Frame extraction accepts explicit source selectors. Video review uses the bare ID.
    kind, _, target = source.partition(':')
    if kind not in ('original', 'generated') or not target:
        kind, target = 'auto', source
    for shot in state.get('video_shots', []):
        if shot['shot_id'] != target:
            continue
        generated = shot.get('takes') or shot.get('generated_local_path') or shot.get('status') == 'completed'
        if kind == 'original' or kind == 'auto' and (shot.get('shot_state') == 'reuse_clean' or not generated):
            return set(references(shot.get('source_clip_local'), root, manifest))
        active = shot.get('active_take_index')
        if type(active) is not int:
            raise ValueError('请先选择当前镜头的已生成版本')
        _, take = pick_take(shot, {'take_index': active})
        if shot.get('generated_local_path') != take['local_path'] or shot.get('task_id') != take.get('task_id'):
            raise ValueError('镜头与所选版本不一致，请核对原件')
        return {_take_name(root, manifest, state['run_id'], target, take, video=True)}
    return set()
