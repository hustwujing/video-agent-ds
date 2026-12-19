"""In-memory template and segment adaptation after DSH resolves authoritative revisions."""
from copy import deepcopy
import math
from pathlib import Path

from shared.runtime_config import value


def load_inputs(path, cid):
    from .loader import WORKSPACE_ROOT
    source = Path(path).resolve(strict=True)
    if not source.is_relative_to(WORKSPACE_ROOT.resolve()):
        raise ValueError('混编分镜必须位于当前工作区')
    limit = value('STORYBOARD_REVISION_STATE_BYTES')
    with source.open('rb') as stream:
        data = stream.read(limit+1)
    if len(data)>limit:
        raise ValueError('混编分镜文件超过方案上限')
    from shared import run_state
    payload = run_state.decode(data)
    if 'artifact' in payload:
        identity = payload.get('identity')
        if not isinstance(identity,dict) or set(identity) != {'storyboard_task_id','storyboard_revision'}:
            raise ValueError('分镜任务标识不完整')
        return payload
    inputs = payload['inputs']
    if not 0 < len(payload['segments']) <= value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('分段数量超过计划镜头上限')
    for segment in payload['segments']:
        if '_storyboard' in segment:
            raise ValueError('分镜原件由服务管理')
        task = segment.get('storyboard_task_id')
        if task:
            record = inputs[task]
            if 'lineage' in record and record['lineage']['conversation_id'] != cid:
                raise ValueError('分镜原稿不属于当前会话')
            segment['_storyboard'] = record
    return payload


STORYBOARD_FIELDS = frozenset({
    'shot_id','title','duration_sec','is_hero_smoke_shot','requires_source_video',
    'native_bgm','native_subtitles','scene','visual_action','speakers','dialogue_lines',
    'voice_direction','qc_must_keep','present_slots','continue_from_shot','blocking',
    'beats','dialogue_mode','enable_audio','raw_prompt','source_scene_ids','dialogue_refs',
    'action_refs','allowed_visual_texts','script_review_required',
})
_TEMPLATE_FIELDS = STORYBOARD_FIELDS | {'prompt','dialogue','speaker'}


def template(state, rows, staging, shared):
    from . import orchestrator as plans
    from .design_bindings import cast_bindings, resolve_slots
    if state.get('template_category') not in {'借壳改写','角色自由演绎'} or not state.get('script_stage'):
        raise ValueError('该模板没有可回填的剧本，请选择可改写版本')
    shots = state['video_shots']
    if not rows or len(rows) != len(shots) or any(s['shot_state'] != 'generate' for s in shots):
        raise ValueError('模板分镜必须逐一对应全部生成镜头，不得截断或覆盖复用镜头')
    if any(not isinstance(row,dict) or set(row) - _TEMPLATE_FIELDS for row in rows):
        raise ValueError('模板分镜包含未授权字段，素材绑定和执行记录必须由原计划提供')
    aliases = {}
    targets = {s['shot_id'] for s in shots}
    cast = cast_bindings(state)
    items = resolve_slots(deepcopy(rows),cast)
    for item, shot in zip(items,shots,strict=True):
        sid = shot['shot_id']
        key = item.get('shot_id')
        if not key or key in aliases or key in targets and key != sid:
            raise ValueError('模板分镜编号重复或顺序与原镜头不符')
        duration = item.pop('duration_sec',None)
        if type(duration) not in (int,float) or not math.isclose(duration,float(shot['duration_sec'])):
            raise ValueError(f"模板镜头 {sid} 时长必须为 {shot['duration_sec']} 秒")
        parent = item.get('continue_from_shot')
        if parent:
            if parent not in aliases:
                raise ValueError('模板接力只能来自前面的分镜')
            item['continue_from_shot'] = aliases[parent]
        aliases[key] = sid
        item['shot_id'] = sid
        spec = shot.get('shot_spec') or {}
        fixed = set(spec.get('slot_bindings') or {})
        present = set(item.get('present_slots') or [])
        if not present <= cast.keys() or fixed and fixed != present:
            raise ValueError(f'模板镜头 {sid} 的出场角色与绑定不符')
        audio = spec.get('audio_enabled',shot.get('generation_mode') == '多图配干声重拍')
        if not audio and (item.get('dialogue_lines') or item.get('dialogue')):
            raise ValueError(f'模板镜头 {sid} 未启用对白')
        if 'enable_audio' in item and item['enable_audio'] != audio:
            raise ValueError(f'模板镜头 {sid} 的声音设置发生变化')
        if item.get('requires_source_video') and not (shot.get('source_clip_local') or shot.get('source_clip_asset_id')):
            raise ValueError(f'模板镜头 {sid} 缺少分镜依赖的原片')
        item['qc_must_keep'] = list(dict.fromkeys([*(spec.get('base_must_keep') or []),*(item.get('qc_must_keep') or [])]))
        item['is_hero_smoke_shot'] = shot['is_hero_smoke_shot']
    timeline = deepcopy(state['post_assembly']['video_sequence'])
    plans._apply_patch_stage_in_memory(state,shared,'script',{'items':items,'staging_bible':staging})
    if timeline != state['post_assembly']['video_sequence']:
        raise ValueError('模板分镜改变了原时间轴')
    for shot, item in zip(shots,items,strict=True):
        item['duration_sec'] = shot['duration_sec']
        for field in ('source_scene_ids','dialogue_refs','action_refs','allowed_visual_texts','script_review_required'):
            if field in item:
                shot[field] = deepcopy(item[field])
        if (item.get('raw_prompt') and shot.get('raw_prompt') != item['raw_prompt'] or
                any(line['text'] not in shot['prompt'] or line['text'] not in shot.get('dialogue_text','')
                    for line in item.get('dialogue_lines') or [])):
            raise ValueError(f"模板镜头 {shot['shot_id']} 未能完整保留分镜或台词")
    state['script_output'] = items
    plans._sync_script(state,{})
    plans._recompute_summary(state)
    if state['summary'].get('missing_reference_video_shot_ids') or state.get('dialogue_timing_warnings'):
        raise ValueError('模板分镜缺少参考视频或对白超时，请调整分镜')


def segment_script(segment, state, prefix, elapsed):
    board = segment.get('_storyboard')
    if not board:
        return [], [], {}
    info = {key:segment[key] for key in ('storyboard_task_id','storyboard_revision')}
    if board.get('lineage'):
        info['script_lineage'] = board['lineage']
    rows = deepcopy(state.get('script_output') or [])
    if not rows or len(rows) != len(board['artifact']['script_shots']):
        raise ValueError('混编分镜缺失或被裁剪，请检查每段的镜头数')
    for item,shot in zip(rows,state['video_shots'],strict=True):
        if item['shot_id'] != shot['shot_id']:
            raise ValueError('分段分镜顺序与实际镜头不符')
        if 'lineage' in board:
            for field in ('source_scene_ids','dialogue_refs','action_refs','allowed_visual_texts','script_review_required'):
                shot[field] = deepcopy(item[field])
            if item.get('raw_prompt') != shot.get('raw_prompt') or any(
                    line['text'] not in shot.get('dialogue_text','') or line['text'] not in shot['prompt']
                    for line in item.get('dialogue_lines') or []):
                raise ValueError('分段分镜未能完整保留原稿提示词或台词')
        item['shot_id'] = prefix + item['shot_id']
        if item.get('continue_from_shot'):
            item['continue_from_shot'] = prefix + item['continue_from_shot']
    cues = [{**cue,'shot_id':prefix+cue['shot_id'],'start_ms':elapsed+cue['start_ms'],
             'end_ms':elapsed+cue['end_ms']} for cue in state.get('subtitles') or []]
    return rows,cues,info
