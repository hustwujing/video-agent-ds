"""Bounded continuation graph and exact selected Take; no SQL or I/O."""
from .business import checked_id
from .runtime_config import OPTIONS, value
import re


def graph(shots, *, retained=False):
    limit = OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2] if retained else value('GENERATION_SCOPE_TARGET_LIMIT')
    if len(shots) > limit:
        raise ValueError('接续镜头数量超过计划上限')
    indexed = {}
    for shot in shots:
        identifier = checked_id(shot.get('shot_id'))
        if identifier in indexed:
            raise ValueError('接续镜头编号重复：' + identifier)
        indexed[identifier] = shot
    parents = {}
    for identifier, shot in indexed.items():
        source = shot.get('continue_from_shot')
        if source is None or source == '':
            continue
        if not isinstance(source, str):
            raise ValueError(f'镜头 {identifier} 的接续来源须为镜头编号')
        source = checked_id(source)
        if source not in indexed:
            raise ValueError(f'镜头 {identifier} 缺少接续来源 {source}')
        parents[identifier] = source
    done = set()
    for identifier in parents:
        chain = set()
        current = identifier
        while current in parents and current not in done:
            if current in chain:
                raise ValueError(f'接续镜头存在循环：{identifier} → {current}')
            chain.add(current)
            current = parents[current]
        done.update(chain)
    return indexed, parents


def selected_take(shot):
    takes = shot.get('takes') or []
    index = shot.get('active_take_index')
    if shot.get('status') != 'completed' or type(index) is not int or not 0 <= index < len(takes):
        raise ValueError(f"接续来源 {shot['shot_id']} 尚无明确选中的已完成 Take")
    take = takes[index]
    if not all(take.get(key) for key in ('take_id', 'task_id', 'local_path')) or type(take.get('version')) is not int:
        raise ValueError(f"接续来源 {shot['shot_id']} 的 Take 缺少原请求、版本或文件身份")
    return {key: take.get(key) for key in ('take_id', 'version', 'task_id', 'media_job_id', 'local_path', 'result_url')}


def receipt_binding(binding, job_id):
    """Only bounded identity evidence enters the original provider receipt."""
    if binding.get('version') != 1 or binding.get('media_job_id') != job_id:
        raise ValueError('接续证据不属于本次原媒体任务')
    source = checked_id(binding.get('source_shot_id'))
    take = binding.get('source_take') or {}
    result = {'version': 1, 'media_job_id': job_id, 'source_shot_id': source,
              'source_take': {key: take.get(key) for key in ('take_id', 'version', 'task_id', 'media_job_id')}}
    for key in ('take_id', 'task_id'):
        if not isinstance(take.get(key), str) or not 0 < len(take[key]) <= 128:
            raise ValueError(f'接续来源 Take 缺少有效 {key}')
    if type(take.get('version')) is not int or take['version'] < 1:
        raise ValueError('接续来源 Take 版本无效')
    if take.get('media_job_id') is not None:
        checked_id(take['media_job_id'])
    for key in ('source_sha256', 'tail_sha256'):
        if not isinstance(binding.get(key), str) or not re.fullmatch('[0-9a-f]{64}', binding[key]):
            raise ValueError(f'接续证据缺少有效 {key}')
        result[key] = binding[key]
    if binding.get('tail_offset_sec') != .08:
        raise ValueError('接续尾帧提取参数不一致')
    result['tail_offset_sec'] = .08
    return result
