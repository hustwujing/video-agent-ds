"""Normalize authorized references only. Provider wire profiles remain unchanged."""
import hashlib
import re
import tempfile

from . import direct_clips as clips, direct_inputs as inputs
from .attachment_types import MEDIA_SUFFIXES
from .direct_local import limit_io, run_local
from .errors import OperationError
from .reference_conversion import convert, detect


INPUT_TYPES = frozenset(MEDIA_SUFFIXES.values()) | {
    'image/jpg', 'audio/x-wav', 'audio/x-aiff', 'audio/x-m4a', 'audio/opus',
    'video/x-m4v', 'video/3gpp2',
}
_FAMILIES = (
    ('image/heic', 'image/heif'), ('video/mp4','video/quicktime','video/x-m4v','video/3gpp','video/3gpp2'),
    ('audio/ogg','audio/opus'), ('audio/mp4','audio/x-m4a'), ('audio/aiff','audio/x-aiff'),
    ('video/x-matroska','video/webm'),
)


def source_limit(kind):
    return inputs._BYTES[kind]


def valid_original(ref, kind):
    return (kind in ('image','video','audio') and type(ref) is dict
            and set(ref) == {'sha256','media_type','size'}
            and type(ref['media_type']) is str and ref['media_type'] in INPUT_TYPES
            and ref['media_type'].startswith(kind + '/')
            and type(ref['size']) is int and 0 < ref['size'] <= source_limit(kind)
            and type(ref['sha256']) is str and re.fullmatch('[a-f0-9]{64}',ref['sha256']) is not None)


def _target(kind, route):
    five = route == clips.DUAL_FIVE
    if kind == 'image':
        width, height = (1024,1024) if route is None else ((1200,800) if five else (864,496))
        return dict(width=width, height=height)
    if kind == 'video':
        return (dict(width=540,height=960,fps=30,seconds=5,audio=True) if five else
                dict(width=864,height=496,fps=24,seconds=2))
    inputs._require(route in clips.RATES, 'direct_input_format', '当前模式不接受独立音频')
    return dict(rate=clips.RATES[route],seconds=2)


def _staged(stack, data, kind, target):
    output = convert(data, kind, limit=clips.LIMITS[kind], **target)
    file = stack.enter_context(tempfile.TemporaryFile(dir=inputs.DATA))
    file.write(output)
    file.flush()
    file.seek(0)
    return output, hashlib.sha256(output).hexdigest(), file.fileno()


async def prepare(stack, fd, data, ref, route, deadline, check):
    kind, mime = ref['kind'], ref['media_type']
    inputs._require(route is not None or kind == 'image', 'direct_input_format', '定妆参考需要静态图片')
    actual = detect(data, kind)
    inputs._require(actual == mime or any(actual in group and mime in group for group in _FAMILIES),
                    'direct_input_format', '附件内容与声明格式不一致')
    target = _target(kind, route)
    wire = clips.MIMES[kind]
    if (mime == wire and len(data) <= clips.LIMITS[kind] and (kind != 'image' or b'acTL' not in data) and
            (kind != 'image' or clips.png_size(data) == f"{target['width']}x{target['height']}")):
        try:
            decoded = await inputs._async_decode(fd, data, kind, deadline, check, route)
            if decoded == wire:
                return None
        except OperationError as exc:
            if exc.failure.code != 'direct_input_format' or kind == 'image':
                raise
    await inputs._checkpoint(check, deadline)
    async with limit_io('verify', deadline):
        output, sha, out_fd = await run_local(_staged, stack, data, kind, target)
    await inputs._checkpoint(check, deadline)
    decoded = await inputs._async_decode(out_fd, output, kind, deadline, check, route)
    inputs._require(decoded == wire, 'direct_input_format', '转换结果未通过模型规格校验')
    return output, sha, wire
