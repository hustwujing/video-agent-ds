"""Bound the actual plan body independently from object manifest sizes."""
import json
import os
import re
import tempfile
from pathlib import Path

from .errors import Failure, OperationError
from .runtime_config import OPTIONS, value

HARD_BYTES = OPTIONS['STORYBOARD_REVISION_STATE_BYTES'][2]
# Limit decoded container/element pressure even for compact arrays of empty objects.
MAX_MARKERS = HARD_BYTES // 64
# Bound nested references before sending, independently from prompt byte length.
TAKE_INPUT_MARKERS = 2048
_MARKERS = re.compile(rb'\\.|["{},\[\]]')


def _limit():
    return OperationError(Failure('run_state_limit', '方案或历史版本超过安全处理上限',
        'workspace', '原方案和生成记录已保留，请联系管理员核对历史版本和原任务',
        False, 'unknown' if os.getenv('XIAOBAI_MEDIA_JOB_ID') else 'none'))


def check_structure(raw):
    if sum(raw.count(m) for m in (b'{', b'[', b',')) <= MAX_MARKERS:
        return
    # Count only outside strings, including escaped quotes in actual prompts.
    quoted = False
    count = 0
    for match in _MARKERS.finditer(raw):
        token = match.group()
        if token == b'"':
            quoted = not quoted
        elif not quoted and token in (b'{', b'[', b','):
            count += 1
            if count > MAX_MARKERS:
                raise _limit()


def decode(raw):
    if len(raw) > HARD_BYTES:
        raise _limit()
    check_structure(raw)
    state = json.loads(raw.decode('utf-8'))
    if not isinstance(state, dict):
        raise ValueError('方案正文格式无效')
    return state


def read(path):
    with path.open('rb') as stream:
        if os.fstat(stream.fileno()).st_size > HARD_BYTES:
            raise _limit()
        return decode(stream.read(HARD_BYTES + 1))


def measure(state, maximum, *, stream=None, marker_limit=MAX_MARKERS):
    size = markers = 0
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    for token in encoder.iterencode(state):
        if len(token) > maximum - size:
            raise _limit()
        chunk = token.encode('utf-8')
        size += len(chunk)
        # iterencode may combine the opening bracket or comma with a scalar.
        if chunk.startswith((b'{', b'[', b',')):
            markers += 1
        if size > maximum or markers > marker_limit:
            raise _limit()
        if stream is not None:
            stream.write(chunk)
    return size, markers


def write(path, state, *, recovery=False):
    maximum = HARD_BYTES if recovery else value('STORYBOARD_REVISION_STATE_BYTES')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.run_state.', suffix='.tmp',
                                     delete=False) as stream:
        temporary = Path(stream.name)
        try:
            measure(state, maximum, stream=stream)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def reserve_generation(state, designs, shots, control):
    """Check the whole selection before admitting any new side effect."""
    if control.original is not None or not (designs or shots):
        return
    targets = {'design:' + item['design_id'] for item in designs}
    bindings = sum(1 for group in ('video_shots', 'design_image_stage')
                   for item in state.get(group, []) for ref in item.get('ref_images') or []
                   if ref.get('stage_ref') in targets) if targets else 0
    # The frozen input includes both prompt forms. Budget extra space for
    # receipt metadata, local paths, URL fan-out, project and summary changes.
    reserve = (len(designs) + len(shots)) * (value('GENERATION_INPUT_MAX_BYTES') + 16384)
    reserve += bindings * 8192 + 16384
    size, markers = measure(state, HARD_BYTES)
    # Each result also writes its receipt, attempts, audit, and summary.
    marker_reserve = (len(designs) + len(shots)) * (TAKE_INPUT_MARKERS + 1024)
    marker_reserve += bindings * 2 + 4096
    if (size + reserve <= value('STORYBOARD_REVISION_STATE_BYTES')
            and markers + marker_reserve <= MAX_MARKERS):
        return
    control.stop_new()
    if not control.original:
        raise OperationError(Failure('generation_state_capacity', '方案历史较多，本批生成没有足够的保存空间',
            'admission', '请减少本次生成数量或联系管理员核对方案容量，原版本已保留'))
