"""Host-only, read-only bindings for authorized conversation media.

Parent, asset rows, run state and root come from the fenced worker, never tool
arguments. Persist the identities, not this transient read authority or its bytes.
"""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import BoundedSemaphore
from time import monotonic

from . import db, direct_bos, run_state, storyboard_storage
from .business import IDENTIFIER
from .discovery_contract import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, validate_image_dimensions
from .direct_local import limit_io, run_local, run_storage
from .direct_outputs import CollectionError, _probe
from .direct_storage import transfer
from .errors import Failure, OperationError
from .objects import ObjectStore, WORKSPACE
from .runtime_config import allocation, value
from .settings import DATA
from .storage_budget import require_data_path, require_space
from .workspace import workspace_key


# Conservative input envelope, independent of the selected adapter's tighter limits.
_SLOTS = BoundedSemaphore(allocation('PROVIDER_INFLIGHT_LIMIT', 'MEDIA_WORKER_COUNT')
                          if value('MEDIA_WORKER_COUNT') else 0)
_BYTES = {'image': MAX_IMAGE_BYTES, 'video': 50_000_000, 'audio': 15_000_000}
_DIGEST = re.compile('[0-9a-f]{64}')


def _require(condition, code='direct_input_invalid', message='原始素材身份或版本无效'):
    if not condition:
        raise OperationError(Failure(code, message, 'input_validation',
                                     '请核对原始素材、版本与使用权限后重新确认'))


def _id(raw) -> bool:
    return type(raw) is str and raw not in ('.', '..') and bool(re.fullmatch(IDENTIFIER, raw))


def _digest(raw) -> bool:
    return type(raw) is str and bool(_DIGEST.fullmatch(raw))


def _decode(raw, maximum: int) -> dict:
    if isinstance(raw, (str, bytes)):
        _require(len(raw) <= maximum)
        try:
            if isinstance(raw, str):
                _require(len(raw.encode()) <= maximum)
            raw = db.decode(raw)
        except (ValueError, RecursionError):
            _require(False)
    _require(type(raw) is dict)
    return raw


def _object(raw, kind: str, *, attachment=False) -> dict:
    _require(type(kind) is str and kind in _BYTES)
    row = _decode(raw, 16384)
    ref = {k: row[k] for k in ('size', 'sha256', 'storage', 'prefix', 'object_id', 'etag') if k in row}
    size = ref.get('size')
    _require(type(size) is int and 0 < size <= min(_BYTES[kind], value('MAX_UPLOAD_BYTES')),
             'direct_input_size', '原始素材大小无效或超出读取上限')
    _require(ref.get('storage') in (None, 'bos'))
    if 'prefix' in ref:
        _require(ref.get('storage') == 'bos' and type(ref['prefix']) is str
                 and re.fullmatch(r'[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*', ref['prefix'])
                 and len(ref['prefix']) <= 512)
    if 'object_id' in ref:
        # Direct BOS uploads bind a verified ETag. A SHA-256 is computed before approval.
        _require(attachment and ref.get('storage') == 'bos' and 'prefix' in ref
                 and type(ref['object_id']) is str and re.fullmatch('[0-9a-f]{32}', ref['object_id'])
                 and type(ref.get('etag')) is str
                 and re.fullmatch(r'("[a-zA-Z0-9._-]{1,128}"|[a-zA-Z0-9._-]{1,128})', ref['etag'])
                 and ('sha256' not in ref or _digest(ref['sha256'])))
    else:
        _require(_digest(ref.get('sha256')) and 'etag' not in ref)
    return ref


@dataclass(frozen=True, slots=True, repr=False)
class BoundInput:
    _scope: object
    _relative: str | None
    _object_json: str
    _identity_json: str

    def identity(self) -> dict:
        return json.loads(self._identity_json)


@dataclass(frozen=True, slots=True, repr=False)
class LoadedInput:
    bound: BoundInput
    data: bytes
    sha256: str
    media_type: str
    verified_for: str | None = None
    original_sha256: str | None = field(default=None, kw_only=True)

    @property
    def size(self) -> int:
        return len(self.data)

    def identity(self) -> dict:
        ref = self.bound.identity()
        if self.original_sha256 is not None:
            _require(_digest(self.original_sha256) and ref.get('sha256') in (None, self.original_sha256)
                     and ref['source'] == 'asset', 'direct_input_changed', '转换前的原件版本不一致')
            ref['original'] = dict(sha256=self.original_sha256, media_type=ref['media_type'], size=ref['size'])
            ref.update(media_type=self.media_type, size=self.size)
        return {**ref, 'sha256': self.sha256}


def _relative(local, root, run_id):
    _require(type(local) is str and len(local) <= 4096)
    prefix = WORKSPACE + '/'
    if not local.startswith(prefix):
        _require(root is not None and Path(root).is_absolute())
        prefix = str(Path(root)) + '/'
    _require(local.startswith(prefix))
    name = local[len(prefix):]
    _require(len(name) <= 1000 and name.startswith(
        (f'runs/{run_id}/', 'runs/uploads/', 'runs/_inputs/', 'runs/_research/', 'runs/_scratch/style_frames/')))
    try:
        return workspace_key(name)
    except ValueError:
        _require(False)


def _one(rows, key, match, limit):
    _require(type(rows) is list and len(rows) <= limit)
    found = None
    for row in rows:
        _require(type(row) is dict)
        if row.get(key) == match:
            _require(found is None)
            found = row
    _require(found is not None, 'direct_input_missing', '找不到所选原始素材或历史版本')
    return found


def _item(state, run_id, item_id, stage):
    _require(_id(run_id) and _id(item_id) and type(state) is dict and state.get('run_id') == run_id)
    key = 'design_id' if stage == 'design_image_stage' else 'shot_id'
    return _one(state.get(stage), key, item_id, value('GENERATION_SCOPE_TARGET_LIMIT'))


@dataclass(frozen=True, slots=True, repr=False)
class InputScope:
    _owner: str
    _conversation: str
    _manifest: dict
    _token: object

    @classmethod
    def from_parent(cls, parent, *, owner_id: str, conversation_id: str) -> 'InputScope':
        _require(_id(owner_id) and _id(conversation_id) and type(parent) is dict
                 and parent.get('id') == conversation_id and parent.get('owner_id') == owner_id
                 and parent.get('is_deleted', 0) == 0 and parent.get('deletion_state', 'active') == 'active',
                 'direct_input_denied', '无权使用此对话中的原始素材')
        raw = parent.get('workspace')
        manifest = {} if raw is None else _decode(raw, value('MEDIA_WORKSPACE_MANIFEST_BYTES'))
        _require(len(manifest) <= value('CONVERSATION_WORKSPACE_MAX_FILES'))
        return cls(owner_id, conversation_id, manifest, object())

    def _bind(self, kind, source, ref, relative=None, **selector) -> BoundInput:
        digest = db.fingerprint({'object': ref, 'key': relative})
        identity = dict(schema='direct-input/v1', owner_id=self._owner, conversation_id=self._conversation,
                        source=source, kind=kind, ref_digest=digest, sha256=ref.get('sha256'),
                        size=ref['size'], **selector)
        identity.setdefault('version', digest)
        return BoundInput(self._token, relative, db.encode(ref), db.encode(identity))

    def asset(self, row: dict, *, kind: str) -> BoundInput:
        """Bind a completed assets row, never a ticket or an external URL."""
        _require(type(row) is dict and row.get('conversation_id') == self._conversation
                 and row.get('is_deleted', 0) == 0 and 'expires_at' not in row
                 and type(row.get('id')) is str and re.fullmatch('[0-9a-f]{32}', row['id']),
                 'direct_input_denied', '附件不属于当前对话或已失效')
        ref = _object(row.get('object_ref'), kind, attachment=True)
        mime = row.get('media_type')
        _require(type(mime) is str and mime.startswith(kind + '/') and len(mime) <= 96)
        mime = {'audio/x-wav': 'audio/wav', 'image/jpg': 'image/jpeg'}.get(mime, mime)
        return self._bind(kind, 'asset', ref, asset_id=row['id'], media_type=mime)

    def take(self, state: dict, *, run_id: str, kind: str, item_id: str, take_id: str,
             version: int, root=None) -> BoundInput:
        _require(kind in ('image', 'video') and type(version) is int and 0 < version < 2**63
                 and _id(item_id) and take_id == f'{item_id}_v{version}')
        stage = 'design_image_stage' if kind == 'image' else 'video_shots'
        item = _item(state, run_id, item_id, stage)
        take = _one(item.get('takes'), 'take_id', take_id, run_state.MAX_MARKERS)
        _require(type(take.get('version')) is int and take['version'] == version)
        name = _relative(take.get('local_path'), root, run_id)
        extension = 'png' if kind == 'image' else 'mp4'
        _require(name == f'runs/{run_id}/generated/{take_id}.{extension}')
        ref = _object(self._manifest.get(name), kind)
        return self._bind(kind, 'take', ref, name, run_id=run_id, item_id=item_id,
                          take_id=take_id, version=version)

    def reference(self, state: dict, *, run_id: str, item_id: str, kind: str,
                  index: int = 0, root=None, stage: str = 'video_shots') -> BoundInput:
        _require(stage == 'video_shots' or (stage == 'design_image_stage' and kind == 'image'))
        _require(type(kind) is str and kind in _BYTES and type(index) is int and index >= 0)
        item = _item(state, run_id, item_id, stage)
        if kind == 'video':
            _require(index == 0)
            row = {'local_path': item.get('source_clip_local')}
        else:
            rows = item.get('ref_images' if kind == 'image' else 'ref_audios')
            _require(type(rows) is list and index < len(rows) <= run_state.TAKE_INPUT_MARKERS)
            row = rows[index]
            _require(type(row) is dict and not row.get('inactive_for_shot'))
        name = _relative(row.get('local_path'), root, run_id)
        ref = _object(self._manifest.get(name), kind)
        _require(row.get('sha256', ref['sha256']) == ref['sha256']
                 and type(row.get('size_bytes', ref['size'])) is int
                 and row.get('size_bytes', ref['size']) == ref['size'])
        return self._bind(kind, 'reference', ref, name, run_id=run_id, stage=stage, item_id=item_id, index=index)

    def _authorize(self, bound, max_bytes, deadline, expected_sha256):
        _require(type(bound) is BoundInput and bound._scope is self._token, 'direct_input_denied',
                 '请重新核对当前对话的素材授权')
        _require(type(bound._identity_json) is str and type(bound._object_json) is str)
        identity = _decode(bound._identity_json, 16384)
        _require(identity.get('schema') == 'direct-input/v1' and identity.get('source') in ('asset', 'reference', 'take')
                 and (identity['source'] == 'asset') == (bound._relative is None)
                 and identity.get('owner_id') == self._owner and identity.get('conversation_id') == self._conversation)
        _require(type(max_bytes) is int and type(identity.get('size')) is int and 0 < identity['size'] <= max_bytes,
                 'direct_input_size', '原始素材超过本次可读字节上限')
        _require(expected_sha256 is None or _digest(expected_sha256))
        _require(type(deadline) in (int, float) and 0 < deadline < math.inf)
        deadline = min(deadline, monotonic() + value('VIDEO_REVIEW_TIMEOUT_SECONDS'))
        _remaining(deadline)
        ref = _decode(bound._object_json, 16384)
        _require(ref == _object(ref, identity.get('kind'), attachment=identity['source'] == 'asset')
                 and identity.get('ref_digest') == db.fingerprint({'object': ref, 'key': bound._relative})
                 and identity['size'] == ref['size'] and 'sha256' in identity
                 and identity['sha256'] == ref.get('sha256'))
        _require(expected_sha256 is None or identity['sha256'] in (None, expected_sha256),
                 'direct_input_changed', '原始素材内容与已选版本不一致')
        if bound._relative is not None:
            _require(ref == _object(self._manifest.get(bound._relative), identity['kind']),
                     'direct_input_changed', '原始素材归档版本发生变化')
        return identity, ref, deadline

    async def async_load(self, bound: BoundInput, *, max_bytes: int, deadline: float,
                         expected_sha256: str | None = None, root=None, store=None, check=None, clip_route=None,
                         normalize=False) -> LoadedInput:
        """Load one host-bound input outside SQL. No provider calls, writes to storage or retries."""
        identity, ref, deadline = self._authorize(bound, max_bytes, deadline, expected_sha256)
        _require(root is None or bound._relative is not None)
        _require(_SLOTS.acquire(blocking=False), 'direct_input_busy', '原始素材读取暂时繁忙')
        stack = ExitStack()
        try:
            async with asyncio.timeout(deadline - monotonic()):
                await _checkpoint(check, deadline)
                if check is not None:
                    self._authorize(bound, max_bytes, deadline, expected_sha256)
                path = await run_local(_temporary_path, stack, ref['size'])
                if root is None:
                    await _fetch_input(store, ref, path, deadline)
                else:
                    await run_local(_copy_from_root, root, bound._relative, ref['size'], path)
                await _checkpoint(check, deadline)
                fd, stamp, data, sha = await run_local(_read_input, stack, path, identity, expected_sha256)
                original = None
                if normalize:
                    from .reference_formats import prepare
                    _require(identity['source'] == 'asset')
                    converted = await prepare(stack, fd, data, identity, clip_route, deadline, check)
                    if converted:
                        original = sha
                        data, sha, mime = converted
                    else:
                        mime = identity['media_type']
                else:
                    mime = await _async_decode(fd, data, identity['kind'], deadline, check, clip_route)
                    _require(identity.get('media_type', mime) == mime, 'direct_input_format', '附件格式与声明不一致')
                await _checkpoint(check, deadline)
                await run_local(_unchanged, fd, stamp)
                self._authorize(bound, max_bytes, deadline, expected_sha256)
                return LoadedInput(bound, data, sha, mime, clip_route, original_sha256=original)
        except TimeoutError:
            _require(False, 'direct_input_timeout', '读取或校验原始素材超时')
        except direct_bos.VersionChanged:
            _require(False, 'direct_input_changed', '原始素材内容与已选版本不一致')
        except OSError:
            _require(False, 'direct_input_read', '原始素材不可读或校验输出超限')
        finally:
            try:
                await run_local(stack.close)
            finally:
                _SLOTS.release()


async def _checkpoint(check, deadline):
    _remaining(deadline)
    if check is not None:
        if inspect.iscoroutinefunction(check):
            await check()
        else:
            result = await run_local(check)
            if inspect.isawaitable(result):
                await result
        _remaining(deadline)


def _temporary_path(stack, size):
    require_data_path(DATA)
    DATA.mkdir(parents=True, exist_ok=True)
    require_space(DATA, size + 65536)
    folder = stack.enter_context(tempfile.TemporaryDirectory(dir=DATA.resolve(strict=True), prefix='direct-input-'))
    return Path(folder) / 'media'


async def _fetch_input(store, ref, path, deadline):
    end = min(deadline, monotonic() + value('TRANSFER_SECONDS'))
    async with asyncio.timeout(end - monotonic()), limit_io('storage', end):
        if ref.get('storage') == 'bos':
            await direct_bos.fetch_bos(ref, path, end)
            return
        bucket = os.getenv('XIAOBAI_BOS_BUCKET')
        if store is None and not bucket:
            store = await run_local(ObjectStore)
        _require(type(store) is ObjectStore and store.profile is None and not store.prefix
                 and store.bucket == bucket, 'direct_input_denied', '原始素材存储绑定无效')
        if bucket:
            await transfer(store, 'GET', {'size': ref['size'], 'sha256': ref['sha256']}, path, end)
            return
        # Isolated fixtures only. Recheck the environment before spawning the existing helper.
        try:
            returned = await run_storage(_fixture_get, store, ref, path, end)
        except OperationError as error:
            if error.failure.phase != 'plan_upload':
                raise
            raise OperationError(Failure('direct_input_read', '原始素材归档暂不可读',
                                         'input_validation', '请核对原始素材与版本')) from error
        _require(returned == ref, 'direct_input_changed', '原始素材归档版本不一致')


def _fixture_get(store, ref, path, deadline):
    _require(not store.bucket and not os.getenv('XIAOBAI_BOS_BUCKET') and ref.get('storage') is None)
    return storyboard_storage.run(store, 'get', path, ref=ref, deadline=deadline, purpose='plan_upload')


def _copy_from_root(root, relative, size, path):
    data = _read(root, relative, size)
    with path.open('xb') as output:
        os.fchmod(output.fileno(), 0o600)
        _require(output.write(data) == size)


def _read_input(stack, path, identity, expected_sha256):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = stack.enter_context(os.fdopen(fd, 'rb'))
    info = os.fstat(fd)
    size = identity['size']
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
             and info.st_size == size, 'direct_input_size', '原始素材文件类型或大小与归档不一致')
    data = stream.read(size + 1)
    sha = hashlib.sha256(data).hexdigest()
    _require(len(data) == size and all(d is None or d == sha for d in (identity['sha256'], expected_sha256)),
             'direct_input_changed', '原始素材内容与已选版本不一致')
    _unchanged(fd, info.st_ctime_ns)
    return fd, info.st_ctime_ns, data, sha


def _unchanged(fd, stamp):
    _require(os.fstat(fd).st_ctime_ns == stamp, 'direct_input_changed', '读取期间原始素材发生变化')


def _remaining(deadline):
    remaining = deadline - monotonic()
    _require(remaining > 0, 'direct_input_timeout', '读取或校验原始素材超时')
    return remaining


def _read(root, relative, size):
    """Open each component without following symlinks, including after a directory swap."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    _require(Path(root).is_absolute())
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        parts = relative.split('/')
        _require(all(part not in ('', '.', '..') for part in parts))
        for component in parts[:-1]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        stream = os.open(parts[-1], flags, dir_fd=fd)
        with os.fdopen(stream, 'rb') as file:
            info = os.fstat(stream)
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == size,
                     'direct_input_size', '原始素材文件类型或大小与归档不一致')
            data = file.read(size + 1)
            _require(len(data) == size and os.fstat(stream).st_ctime_ns == info.st_ctime_ns,
                     'direct_input_changed', '读取期间原始素材发生变化')
            return data
    finally:
        os.close(fd)


def _commands(path, data: bytes, kind: str, *, clip_route=None):
    """Force a single local demuxer before probing. Never let a playlist select secondary inputs."""
    header = data[:16]
    if (kind == 'image' and header.startswith(b'\x89PNG\r\n\x1a\n')
            and data.endswith(b'\0\0\0\0IEND\xaeB`\x82')):
        fmt, mime = 'png_pipe', 'image/png'
    elif kind == 'image' and header.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9'):
        fmt, mime = 'jpeg_pipe', 'image/jpeg'
    elif (kind == 'video' and header[4:8] == b'ftyp'
          and header[8:12] in (b'isom', b'iso2', b'iso3', b'iso4', b'iso5', b'iso6', b'mp41', b'mp42', b'avc1')):
        fmt, mime = 'mov', 'video/mp4'
    elif kind == 'audio' and header.startswith(b'RIFF') and header[8:12] == b'WAVE':
        fmt, mime = 'wav', 'audio/wav'
    elif kind == 'audio' and (header.startswith(b'ID3') or header[:2] in (b'\xff\xfb', b'\xff\xf3', b'\xff\xf2')):
        fmt, mime = 'mp3', 'audio/mpeg'
    else:
        _require(False, 'direct_input_format', '原始素材格式未支持或与用途不符')

    options = ['-v', 'error', '-threads', '1', '-err_detect', 'crccheck+explode', '-max_streams', '2',
               '-protocol_whitelist', 'file',
               '-max_pixels', str(MAX_IMAGE_PIXELS), '-max_alloc', str(4 * MAX_IMAGE_PIXELS), '-f', fmt]
    if fmt == 'mov':
        options += ['-enable_drefs', '0', '-use_absolute_path', '0']

    count = ['-count_packets'] if kind == 'image' else []
    frames = 'frame=best_effort_timestamp_time,width,height:' if clip_route and kind == 'video' else ''
    probe = ['ffprobe', *options, *count, '-show_entries', frames + 'stream=codec_type,width,height,nb_read_packets,'
             'codec_name,sample_rate,channels,avg_frame_rate,nb_frames,duration,sample_aspect_ratio:stream_side_data=rotation',
             '-of', 'json', str(path)]
    decode = ['ffmpeg', '-nostdin', '-xerror', '-abort_on', 'empty_output_stream', '-filter_threads', '1',
              '-filter_complex_threads', '1', *options, '-i', str(path), '-map', '0', '-threads', '1',
              '-f', 'null', '-']
    return mime, probe, decode


def _validate_streams(raw, kind, clip_route=None):
    try:
        report = json.loads(raw)
        streams = report['streams']
        video = [s for s in streams if s['codec_type'] == 'video']
        audio = [s for s in streams if s['codec_type'] == 'audio']
        if video:
            validate_image_dimensions(video[0]['width'], video[0]['height'])
    except (KeyError, TypeError, ValueError):
        _require(False, 'direct_input_decode', '原始素材的媒体信息无效')
    _require(len(streams) == len(video) + len(audio)
             and len(video) == int(kind != 'audio')
             and (kind != 'image' or video[0].get('nb_read_packets') == '1')
             and (len(audio) <= 1 if kind == 'video' else len(audio) == int(kind == 'audio')),
             'direct_input_format', '原始素材的媒体流与用途不一致')

    if clip_route is not None:
        from .direct_clips import check_streams
        check_streams(streams, kind, clip_route, report.get('frames', ()))


async def _async_decode(fd, data, kind, deadline, check, clip_route=None):
    mime, probe, decode = _commands(f'/proc/self/fd/{fd}', data, kind, clip_route=clip_route)
    prefix = ['prlimit', '--as=1073741824', '--']
    try:
        from . import direct_gesture
        from .direct_clips import DUAL_FIVE
        # The two-stream portrait original reports 150 video frames plus AAC timestamps.
        maximum = 65536 if kind == 'video' and clip_route in (DUAL_FIVE, direct_gesture.MODE) else 16384
        raw = await _probe(prefix + probe, fd, deadline, output_limit=maximum)
        _validate_streams(raw, kind, clip_route)
        await _checkpoint(check, deadline)
        await _probe(prefix + decode, fd, deadline, output_limit=16384)
    except CollectionError:
        _require(False, 'direct_input_decode', '原始素材无法完整解码')
    return mime
