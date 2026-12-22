"""Explicit, per-shot platform selectors. Never infer permission from a clip, mix or path."""
import re


IMAGE = 'image_reference_asset_id'
VIDEO = 'video_reference_asset_id'
AUDIO = 'audio_reference_asset_id'
CLEAR = 'clear_video_references'
FIELD = 'direct_video_refs'
KEYS = frozenset((IMAGE, VIDEO, AUDIO, CLEAR))
_SHOT = re.compile('[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
_ASSET = re.compile('[a-f0-9]{32}')
_CONFLICTS = ('source_clip_asset_id','source_clip_local','source_segment_sec','uploaded_clip_url',
              'preprocessed_clip_local','requires_source_video','continue_from_shot','continuation_binding',
              'ref_images','ref_audios','ref_videos','explicit_ref_audios','source_refs','slot_bindings',
              'source_ref_specs','depends_on_design_id','depends_on_design_ids','native_bgm',
              'reference_videos','reference_video','reference_images','reference_image','reference_audios',
              'reference_audio','ref_video','ref_image','ref_audio','source_video','source_audio','source_image',
              'video_url','image_url','audio_url','video_urls','image_urls','audio_urls','require_source_refs',
              'upload_id','asset_id','cloud_asset_id','first_frame','last_frame','stage_ref')


def _ids(selector):
    if type(selector) is not dict or set(selector) not in (
            {VIDEO}, {IMAGE}, {VIDEO,AUDIO}, {IMAGE,AUDIO}, {IMAGE,VIDEO}):
        raise ValueError('可选一张 PNG 或一段 MP4 搭配一段 WAV，也可选 PNG 和 MP4 双参考静音重拍')
    ids = tuple(selector[key] for key in (IMAGE, VIDEO, AUDIO) if key in selector)
    if (any(type(item) is not str or not _ASSET.fullmatch(item) for item in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('直连视频参考只接受本对话内不同的附件编号，请从素材清单重新选择')
    return ids


def request(payload, *, limit):
    """Return None for ordinary uploads, otherwise the exact targets and ordered asset IDs."""
    if type(payload) is not dict:
        raise ValueError('计划修改需要有效的附件参数')
    if not KEYS.intersection(payload):
        return None
    shots = payload.get('shot_ids')
    if (type(shots) is not list or not 1 <= len(shots) <= limit
            or any(type(s) is not str or not _SHOT.fullmatch(s) for s in shots)
            or len(set(shots)) != len(shots)):
        raise ValueError(f'请明确选择 1 至 {limit} 个不重复的待拍镜头')
    if CLEAR in payload:
        if set(payload) != {'shot_ids', CLEAR} or payload[CLEAR] is not True:
            raise ValueError('解绑参考请只传镜头列表和 clear_video_references=true')
        return tuple(shots), ()
    return tuple(shots), _ids({k:v for k,v in payload.items() if k != 'shot_ids'})


def attachments(row):
    """Return explicit reference IDs in provider order (image, video, audio)."""
    if type(row) is not dict or KEYS.intersection(row):
        raise ValueError('镜头参考字段无效，请按镜头重新绑定')
    spec = row.get('shot_spec', {})
    if type(spec) is dict and (FIELD in spec or KEYS.intersection(spec)):
        raise ValueError('请使用独立的镜头参考绑定，不能在拍摄规格内指定附件')
    if FIELD not in row:
        return ()
    entry = row[FIELD]
    target = row.get('shot_id')
    if (type(target) is not str or not _SHOT.fullmatch(target) or type(entry) is not dict
            or entry.get('shot_id') != target or type(spec) is not dict):
        raise ValueError('直连参考与原镜头不匹配，请核对绑定的目标')
    ids = _ids({k:v for k,v in entry.items() if k != 'shot_id'})
    from . import direct_gesture as gesture
    if gesture.TRANSFER in row:
        gesture.check_binding(row)
        gesture.require(set(entry) == {'shot_id', IMAGE, VIDEO})
        row = {k:v for k,v in row.items() if k not in ('source_clip_local','source_clip_asset_id','ref_images')}
        spec = {k:v for k,v in spec.items() if k != 'slot_bindings'}
    if any(r.get(name) for r in (row,spec) for name in _CONFLICTS):
        raise ValueError('镜头已有其他生成素材、音轨要求或接续关系，请先核对原绑定')
    expected = AUDIO in entry
    if (spec.get('audio_enabled',row.get('enable_audio')) is not expected
            or any(source.get(key,expected) is not expected for source in (row,spec)
                   for key in ('enable_audio','audio_enabled'))):
        raise ValueError('参考声音须选择有声镜头，未指定声音参考则须选择静音镜头，请核对逐镜声音设置')
    return ids
