"""Immutable wire inputs, referenced only by the original provider request ledger."""
from copy import deepcopy
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from time import monotonic

from . import generation_channel, run_state, storyboard_storage
from .objects import ObjectStore
from .runtime_config import OPTIONS, value
from .settings import DATA
from .storage_budget import require_space


SCHEMA = 'xiaobai.generation_input/v1'
FIELDS = {'schema', 'job_id', 'request_key', 'media_kind', 'item_id', 'tier',
          'model', 'prompt', 'params', 'take_input'}


def _identity(job_id, key, kind, item_id, tier):
    from .business import checked_id
    if kind not in {'image', 'video'}:
        raise ValueError('生成原输入的类别或路由无效')
    return {'job_id': checked_id(job_id), 'request_key': checked_id(key), 'media_kind': kind,
            'item_id': checked_id(item_id), 'tier': checked_id(tier)}


def _directory(directory):
    if generation_channel.FD_ENV in os.environ:
        return Path(os.environ['TMPDIR'])
    if os.getenv('XIAOBAI_SERVICE') == 'edit-cli' and os.getenv('XIAOBAI_MEDIA_JOB_ID'):
        raise ValueError('生成原输入存储通道不可用')
    return Path(directory) if directory is not None else DATA


def _option(command, name, *, required=False):
    count = command.count(name)
    if count == 0 and not required:
        return None
    if count != 1 or command.index(name) + 1 >= len(command):
        raise ValueError('生成原输入缺少唯一参数：' + name)
    result = command[command.index(name) + 1]
    if not isinstance(result, str):
        raise ValueError('生成原输入参数必须为文本：' + name)
    return result


def _body(command, identity, take_input):
    maximum = value('GENERATION_INPUT_MAX_BYTES')
    model = _option(command, '--model', required=True)
    prompt = _option(command, '--prompt')
    if not model or len(model) > 100 or prompt is not None and len(prompt) > maximum:
        raise ValueError('生成原输入超过上限')
    parameters = _option(command, '--params-json')
    params = None
    if parameters is not None:
        with Path(parameters).open('rb') as stream:
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError('生成参数超过原输入归档上限')
        params = json.loads(raw)
        if not isinstance(params, dict):
            raise ValueError('生成参数必须为对象')
    if take_input is not None:
        try:
            run_state.measure(take_input, maximum, marker_limit=run_state.TAKE_INPUT_MARKERS)
        except run_state.OperationError as error:
            raise ValueError('生成 Take 的引用数量或正文超过上限') from error
    take_input = deepcopy({} if take_input is None else take_input)
    if (not isinstance(take_input, dict) or set(take_input) - {'prompt', 'ref_images'}
            or 'prompt' in take_input and not isinstance(take_input['prompt'], str)
            or 'ref_images' in take_input and (not isinstance(take_input['ref_images'], list)
                or len(take_input['ref_images']) > 100)):
        raise ValueError('生成 Take 的原输入形状无效')
    body = {'schema': SCHEMA, **identity, 'model': model, 'prompt': prompt, 'params': params,
            'take_input': take_input}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    if len(raw) > maximum:
        raise ValueError('生成原输入超过归档字节上限')
    return raw


@contextmanager
def prepared(command, job_id, key, kind, item_id, tier, *, take_input=None, store=None, directory=None, video_input=None):
    """Freeze before intent; submit from the same snapshot, never a mutable params file."""
    identity = _identity(job_id, key, kind, item_id, tier)
    command = list(command)
    raw = _body(command, identity, take_input)
    isolated = generation_channel.FD_ENV in os.environ
    parent = _directory(directory)
    parent.mkdir(parents=True, exist_ok=True)
    require_space(parent, 2 * len(raw) + 32768)
    deadline = monotonic() + value('GENERATION_INPUT_STORAGE_SECONDS')
    with tempfile.TemporaryDirectory(prefix='generation-input-', dir=parent) as directory_name:
        path = Path(directory_name) / 'input.json'
        if isolated:
            ref = json.loads(generation_channel.exchange(b'P' + raw, deadline))
            if ref != {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}:
                raise ValueError('生成原输入归档摘要不匹配')
        else:
            path.write_bytes(raw)
            ref = storyboard_storage.run(store or ObjectStore(), 'put', path, deadline=deadline,
                                         purpose='generation_input')
        frozen = list(command)
        body = json.loads(raw)
        if kind == 'video' and video_input is not None:
            from .video_policy import identity as video_identity
            video_input.update(video_identity(body))
        if body['params'] is not None:
            params = Path(directory_name) / 'params.json'
            params.write_text(json.dumps(body['params'], ensure_ascii=False, allow_nan=False), encoding='utf-8')
            frozen[frozen.index('--params-json') + 1] = str(params)
        yield ref, frozen


def freeze(command, job_id, key, kind, item_id, tier, *, take_input=None, store=None, directory=None):
    """Archive-only helper; paid submissions use prepared until the command returns."""
    with prepared(command, job_id, key, kind, item_id, tier,
                  take_input=take_input, store=store, directory=directory) as (ref, _):
        return ref


def restore(ref, job_id, key, kind, item_id, tier, *, store=None, directory=None):
    """Recover exact original input; never fall back to a current plan or command."""
    identity = _identity(job_id, key, kind, item_id, tier)
    maximum = OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]
    if not isinstance(ref, dict) or type(ref.get('size')) is not int or not 0 < ref['size'] <= maximum:
        raise ValueError('生成原输入对象超过读取上限')
    isolated = generation_channel.FD_ENV in os.environ
    parent = _directory(directory)
    parent.mkdir(parents=True, exist_ok=True)
    require_space(parent, 2 * ref['size'] + 32768)
    deadline = monotonic() + value('GENERATION_INPUT_STORAGE_SECONDS')
    if isolated:
        request = json.dumps({**identity, 'ref': ref}).encode()
        raw = generation_channel.exchange(b'G' + request, deadline)
        if len(raw) != ref['size'] or hashlib.sha256(raw).hexdigest() != ref.get('sha256'):
            raise ValueError('生成原输入读取摘要不匹配')
    else:
        with tempfile.TemporaryDirectory(prefix='generation-input-', dir=parent) as directory_name:
            path = Path(directory_name) / 'input.json'
            storyboard_storage.run(store or ObjectStore(), 'get', path, ref=ref, deadline=deadline,
                                   purpose='generation_input')
            raw = path.read_bytes()
    if len(raw) > maximum:
        raise ValueError('生成原输入对象超过读取上限')
    return validate_body(json.loads(raw), identity)


def validate_body(body, identity):
    if (not isinstance(body, dict) or set(body) != FIELDS or body['schema'] != SCHEMA
            or any(body.get(field) != expected for field, expected in identity.items())):
        raise ValueError('生成原输入对象与原请求身份不符')
    if (not isinstance(body['model'], str) or not 0 < len(body['model']) <= 100
            or body['prompt'] is not None and not isinstance(body['prompt'], str)
            or body['params'] is not None and not isinstance(body['params'], dict)
            or not isinstance(body['take_input'], dict)
            or set(body['take_input']) - {'prompt', 'ref_images'}
            or 'prompt' in body['take_input'] and not isinstance(body['take_input']['prompt'], str)
            or 'ref_images' in body['take_input'] and (not isinstance(body['take_input']['ref_images'], list)
                or len(body['take_input']['ref_images']) > 100)):
        raise ValueError('生成原输入对象内容无效')
    return body


def take_metadata(ref, job_id, key, kind, item_id, tier):
    """Called after provider completion; an archive fault never permits a paid retry."""
    if ref is None:
        # Pre-migration requests may have no recorded input. Do not invent one.
        return {'input_history_status': 'unavailable', 'model': None, 'prompt': None,
                **({'submitted_prompt': None, 'ref_images': []} if kind == 'video' else {})}
    try:
        original = restore(ref, job_id, key, kind, item_id, tier)
    except Exception as error:
        from .errors import Failure, OperationError
        from . import telemetry
        telemetry.event('generation_input.restore_failed', level=40, job_id=job_id, request_key=key,
                        media_kind=kind, item_id=item_id, error_code='generation_input_unavailable',
                        error_phase='collection', side_effect_state='completed',
                        reason=storyboard_storage.error_detail(error), expected_count=1, result_count=0)
        raise OperationError(Failure('generation_input_unavailable', '生成已完成，原始输入暂未归档',
                                    'collection', '恢复原输入对象后继续收集，不能重新生成',
                                    True, 'completed')) from error
    metadata = {'model': original['model'], 'generation_input_ref': ref,
                'input_history_status': 'recorded' if original['prompt'] is not None else 'unavailable'}
    if kind == 'image':
        return {**metadata, 'prompt': original['prompt']}
    return {**metadata, 'prompt': original['take_input'].get('prompt'),
            'submitted_prompt': original['prompt'], 'ref_images': original['take_input'].get('ref_images', [])}
