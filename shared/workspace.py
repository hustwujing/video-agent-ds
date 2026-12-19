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


def video_names(root, manifest, state, source):
    """Resolve the same active shot or assembled output as video-read."""
    if source in {"post", "post_output", "final", "latest_post"}:
        outputs = state.get("post_outputs") or []
        return set(references(outputs[-1].get("output_video"), root, manifest)) if outputs else set()
    for shot in state.get("video_shots", []):
        if shot["shot_id"] == source:
            for field in ("generated_local_path", "source_clip_local"):
                value = shot.get(field)
                names = set(references(value, root, manifest))
                if names or (value and Path(value).is_absolute() and Path(value).is_file()):
                    return names
    return set()
