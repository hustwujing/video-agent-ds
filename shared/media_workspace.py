"""Immutable submission base and bounded, atomic research workspace merge."""
import json
from pathlib import PurePosixPath

from . import db
from .runtime_config import value


KINDS = frozenset(('reference_analyze', 'image_search', 'reference_discover'))
PROTOCOL = 1
PREFIXES = ('runs/_research/', 'runs/_inputs/', 'runs/_scratch/style_frames/', 'runs/uploads/')


class Conflict(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def bounded(manifest):
    if not isinstance(manifest, dict) or len(manifest) > value('CONVERSATION_WORKSPACE_MAX_FILES'):
        raise Conflict('media_workspace_file_limit')
    if any(not isinstance(path, str) or not 1 <= len(path) <= 1000 or not isinstance(ref, dict)
           for path, ref in manifest.items()):
        raise Conflict('media_workspace_manifest_invalid')
    encoded = db.encode(manifest)
    if len(encoded.encode()) > value('MEDIA_WORKSPACE_MANIFEST_BYTES'):
        raise Conflict('media_workspace_byte_limit')
    return encoded


def capture(job_id, conversation_id, manifest):
    base = json.loads(bounded(manifest))
    return {'protocol': PROTOCOL, 'job_id': job_id, 'conversation_id': conversation_id,
            'base_hash': db.fingerprint(base), 'base': base}


def original(scope, job_id, conversation_id):
    if (not isinstance(scope, dict) or type(scope.get('protocol')) is not int
            or scope['protocol'] != PROTOCOL or scope.get('job_id') != job_id
            or scope.get('conversation_id') != conversation_id):
        raise Conflict('media_workspace_scope_invalid')
    base = scope.get('base')
    bounded(base)
    if scope.get('base_hash') != db.fingerprint(base):
        raise Conflict('media_workspace_base_changed')
    return base


def merge(base, produced, current):
    """Return a new manifest; no caller-owned object is mutated, even on failure."""
    for manifest in (base, produced, current):bounded(manifest)
    paths = base.keys() | produced.keys()
    changes = {path: produced.get(path) for path in paths if base.get(path) != produced.get(path)}
    if len(changes) > value('MEDIA_WORKSPACE_WRITE_LIMIT'):
        raise Conflict('media_workspace_write_limit')
    for path, target in changes.items():
        parsed = PurePosixPath(path)
        if (not path.startswith(PREFIXES) or str(parsed) != path or '..' in parsed.parts
                or '\\' in path or any(ord(char) < 32 for char in path)):
            raise Conflict('media_workspace_path_forbidden')
        if current.get(path) != base.get(path) and current.get(path) != target:
            raise Conflict('media_workspace_conflict')
    merged = dict(current)
    for path, target in changes.items():
        if target is None:merged.pop(path, None)
        else:merged[path] = target
    bounded(merged)
    return merged, changes


def admit(cur, cid, kind):
    # The caller holds the conversation row. Every submit/finish/cancel follows
    # the same parent-first order; no second conversation scheduler is added.
    probe = ("(SELECT id,kind,JSON_EXTRACT(payload,'$._workspace.protocol') AS protocol "
             "FROM media_jobs FORCE INDEX(ix_media_conversation_active) WHERE conversation_id=%s "
             "AND is_deleted=0 AND status=%s LIMIT 3)")
    cur.execute(probe + " UNION ALL " + probe + " LIMIT 3", (cid,'queued',cid,'running'))
    active = cur.fetchall()
    if not active:return
    allowed = (value('MEDIA_RESEARCH_PARALLEL_ENABLED') and len(active) == 1
               and str(active[0]['protocol']) == str(PROTOCOL)
               and ((kind == 'reference_analyze' and active[0]['kind'] in KINDS - {'reference_analyze'})
                    or (active[0]['kind'] == 'reference_analyze' and kind in KINDS - {'reference_analyze'})))
    if not allowed:
        raise ValueError('当前对话已有媒体任务在运行；仅支持一个视频解析与一个独立素材搜索并行')
