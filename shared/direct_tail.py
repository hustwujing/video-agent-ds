"""A single delivered Ark text shot can supply one exact, host-derived first frame."""
import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import re
from time import monotonic

from . import db, direct_inputs as inputs, direct_outputs as outputs, video_continuation
from .direct_local import run_local
from .runtime_config import OPTIONS, value

MODE = 'continuation_to_video'
MAX_SOURCE = 50_000_000
MAX_FRAME = 1_316_572


def _require(condition):
    if not condition:
        raise ValueError('请核对接续来源及已交付的 5 秒静音镜头版本')


def _hex(raw, size=64):
    return type(raw) is str and len(raw) == size and re.fullmatch('[a-f0-9]+', raw)


@dataclass(frozen=True, slots=True, repr=False)
class Original:
    shot: str
    parent: str
    version: int
    job: str
    sha256: str
    size: int

    @property
    def asset(self):
        from .direct_takes import asset_id
        return asset_id(self.job, self.parent)

    def take(self):
        from .direct_execution import request_key
        take = dict(take_id=f'{self.parent}_v{self.version}', version=self.version,
                    task_id=request_key(self.job, self.parent), media_job_id=self.job)
        return take

    def metadata(self):
        return dict(source_shot_id=self.parent, tail_offset_ms=80, **self.take())

    def check(self, identity):
        _require(identity['asset_id'] == self.asset and identity['sha256'] == self.sha256
                 and identity['size'] == self.size and identity['media_type'] == 'video/mp4'
                 and identity['source'] == 'asset' and identity['kind'] == 'video'
                 and identity['version'] == identity['ref_digest'] == db.fingerprint(
                     {'object': {'sha256': self.sha256, 'size': self.size}, 'key': None}))

    def verify(self, cur, owner, cid, run, identity):
        """Use the same original key twice to preserve both unique indexes across different charsets."""
        from . import direct_snapshot
        self.check(identity)
        _require(identity['owner_id'] == owner and identity['conversation_id'] == cid)
        cur.execute("""SELECT j.payload FROM media_jobs j
                       JOIN direct_execution_bindings b FORCE INDEX(uk_direct_target)
                         ON b.job_id=%s AND b.target=%s AND b.delivery_digest=%s AND b.is_deleted=0
                       WHERE j.id=%s AND j.conversation_id=%s AND j.owner_id=%s AND j.run_id=%s
                         AND j.generation_domain='video' AND j.kind='run_generation'
                         AND j.status='completed' AND j.phase='done' AND j.is_deleted=0
                         AND JSON_STORAGE_SIZE(j.payload)<=%s LIMIT 1""",
                    (self.job, self.parent, self.sha256, self.job, cid, owner, run, OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]))
        row = cur.fetchone()
        _require(row)
        args = db.decode(row['payload'])
        batch, entries = direct_snapshot._approved(args.get('_direct_snapshot'), args.get('quote_digest'))
        _require((batch.owner_id, batch.conversation_id, batch.run_id) == (owner, cid, run)
                 and batch.targets == (self.parent,) and batch.route.ref.route_id == 'ark-video'
                 and batch.route.model == 'sed2' and entries[0][1] is None)
        intent = entries[0][0]
        _require(intent.mode == 'text_to_video' and intent.duration_sec == 5 and intent.enable_audio is False
                 and intent.resolution == '480p' and intent.aspect_ratio == '16:9')


def original(row, index, run, manifest, root):
    from . import direct_takes
    from .objects import WORKSPACE
    parent = row.get('continue_from_shot')
    _require(type(parent) is str and parent != row['shot_id'] and parent in index and index[parent][0] == 'video')
    shot = index[parent][1]
    takes, _ = direct_takes._versions(shot, 0)
    selected = video_continuation.selected_take(shot)
    take = takes[shot['active_take_index']]
    version, job = selected['version'], selected['media_job_id']
    _require(_hex(job, 32) and 0 < version < 2**31 and shot.get('shot_state') == 'generate'
             and not any(shot.get(k) for k in ('active_task_id', 'needs_regen', 'result_url', 'stale_reason',
                                               'continue_from_shot', 'continuation_binding'))
             and shot.get('selected_take') in (None, take['take_id'])
             and shot.get('selected_take_version') in (None, version)
             and take.get('prompt') == shot.get('prompt') and shot.get('duration_sec') == 5
             and shot.get('enabled', True) is True and shot.get('enable_audio', False) is False
             and take.get('model') == shot.get('model_used') == 'sed2'
             and take.get('route_used') == shot.get('route_used') == 'ark-video'
             and take.get('input_history_status') == 'recorded' and not take.get('result_url'))
    source = Original(row['shot_id'], parent, version, job, take.get('sha256'), take.get('size'))
    key = f'runs/{run}/generated/{parent}_v{version}.mp4'
    _require(all(take.get(k) == v for k, v in source.take().items())
             and shot.get('task_id') == take['task_id'] and take.get('asset_id') == source.asset
             and take['local_path'] == shot.get('generated_local_path')
             and take['local_path'] in (WORKSPACE + '/' + key, str(root) + '/' + key)
             and type(source.size) is int and 32 < source.size <= MAX_SOURCE and _hex(source.sha256)
             and manifest.get(key) == dict(sha256=source.sha256, size=source.size))
    return source


def validate(ref, target):
    """Parse only the bounded, versioned selector reproduced from the approved quote."""
    meta = ref.get('continuation')
    _require(type(meta) is dict and set(meta) == {
        'source_shot_id', 'task_id', 'take_id', 'version', 'media_job_id', 'tail_offset_ms', 'tail_sha256', 'tail_size'})
    parent = meta['source_shot_id']
    _require(type(parent) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', parent)
             and target != parent and type(meta.get('version')) is int and 0 < meta['version'] < 2**31
             and _hex(meta.get('media_job_id'), 32) and type(meta['tail_offset_ms']) is int
             and type(meta['tail_size']) is int and 32 < meta['tail_size'] <= MAX_FRAME and _hex(meta['tail_sha256'])
             and _hex(ref['sha256']) and type(ref['size']) is int and 32 < ref['size'] <= MAX_SOURCE)
    source = Original(target, parent, meta['version'], meta['media_job_id'], ref['sha256'], ref['size'])
    source.check(ref)
    _require(dict(source.metadata(), tail_size=meta['tail_size'], tail_sha256=meta['tail_sha256']) == meta)
    return source


def binding(ref, job):
    meta = ref['continuation']
    return video_continuation.receipt_binding(dict(
        version=1, media_job_id=job, source_shot_id=meta['source_shot_id'], source_take=meta,
        source_sha256=ref['sha256'], tail_sha256=meta['tail_sha256'], tail_offset_sec=.08), job)


@dataclass(frozen=True, slots=True, repr=False)
class Tail(inputs.LoadedInput):
    original: Original | None = None

    def identity(self):
        _require(type(self.original) is Original)
        ref = self.bound.identity()
        self.original.check(ref)
        return dict(ref, continuation=dict(self.original.metadata(), tail_size=self.size, tail_sha256=self.sha256))


def _finish(stack, parent, path, bound, source, expected):
    from .direct_clips import png_size
    file = outputs._open_existing(stack, parent, path)
    data = file.read(MAX_FRAME + 1)
    inputs._require(32 < len(data) <= MAX_FRAME and png_size(data) == '864x496',
                    'direct_input_format', '接续首帧格式不符合要求')
    tail = Tail(bound, data, hashlib.sha256(data).hexdigest(), 'image/png', 'ark-video', source)
    inputs._require(expected is None or tail.identity() == expected, 'direct_input_changed', '接续首帧与已确认版本不一致')
    return tail


async def load(scope, bound, source, *, store, deadline, expected=None):
    """Only before the initial intent. A repeated read must reproduce the exact approved PNG."""
    deadline = min(deadline, monotonic() + 25)
    identity, ref, deadline = scope._authorize(bound, min(MAX_SOURCE, value('MAX_UPLOAD_BYTES')), deadline, source.sha256)
    source.check(identity)
    inputs._require(inputs._SLOTS.acquire(blocking=False), 'direct_input_busy', '原始素材读取暂时繁忙')
    stack = ExitStack()
    try:
        async with asyncio.timeout(deadline - monotonic()):
            path = await run_local(inputs._temporary_path, stack, ref['size'] + MAX_FRAME)
            await inputs._fetch_input(store, ref, path, deadline)
            parent = await run_local(stack.enter_context, outputs._directory(path.parent))
            file = await run_local(outputs._open_existing, stack, parent, path)
            spec = outputs._Spec('h264', 'mov', 'video/mp4', 'mp4', MAX_SOURCE, 864, 496, 5, 0)
            stamp, _ = await run_local(outputs._hash_file, file, spec, source.sha256, deadline, True)
            inputs._require(stamp.st_size == ref['size'], 'direct_input_changed', '接续原片大小与已选版本不一致')
            fd = file.fileno()
            await outputs._decode(fd, spec, deadline)
            out = path.with_suffix('.png')
            await outputs._probe(['prlimit', '--as=1073741824', f'--fsize={MAX_FRAME}', '--',
                                  'ffmpeg', '-v', 'error', '-nostdin', '-n', '-protocol_whitelist', 'file',
                                  '-sseof', '-0.080', '-threads', '1', '-max_alloc', '67108864',
                                  '-max_pixels', '8294400', '-xerror', '-f', 'mov', '-i', f'/proc/self/fd/{fd}',
                                  '-frames:v', '1', '-filter_threads', '1', '-threads', '1', str(out)], fd, deadline)
            await run_local(outputs._confirm, parent, path, file, stamp, True, deadline)
            return await run_local(_finish, stack, parent, out, bound, source, expected)
    except TimeoutError:
        inputs._require(False, 'direct_input_timeout', '读取接续素材超时')
    except outputs.CollectionError as exc:
        if exc.issue == 'storage':
            inputs._require(False, 'direct_input_read', '接续原片暂时无法读取')
        inputs._require(False, 'direct_input_format', '接续原片与已交付版本或所需规格不符')
    except OSError:
        inputs._require(False, 'direct_input_read', '接续素材暂时无法读取')
    finally:
        try:
            await run_local(stack.close)
        finally:
            inputs._SLOTS.release()
