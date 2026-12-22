"""One versioned template binding. Paths identify the recipe, never authorize a read."""
import hashlib

MODE = 'template_to_video'
BLUEPRINT = 'bp_gesture_control_dance'
VARIANT = 'gesture_7s'
TARGET = 'shot_01'
CHARACTER = 'char_dafeiyu'
CLIP = 'blueprints/gesture_control_dance/clips/shot_01.mp4'
IMAGE = 'characters/char_dafeiyu/views/front.png'
TRANSFER = 'original_clip_audio_requested'
# Immutable platform template originals in wire order. A change needs a new probe.
ORIGINALS = (
    ('image', 806385, '9a1c6ac5a41a9bc46026a80151617e1825ee50e07ae3fad05d04628eeea475c8'),
    ('video', 1442005, '1323f3fe17c3d99aad998845270dc6887306f8b71b49316c46ab7ea3e79ccc71'),
)
MESSAGE = '请核对手势控舞模板、原图和原片。仅在同意完整原片含音轨外发后新建静音方案，并明确绑定两份原件'


def require(ok):
    if not ok:
        raise ValueError(MESSAGE)


def check_originals(refs):
    require(tuple((ref['kind'], ref['size'], ref['sha256']) for ref in refs) == ORIGINALS)


def check_bytes(blobs):
    require(len(blobs) == len(ORIGINALS))
    for raw, (_, size, sha) in zip(blobs, ORIGINALS, strict=True):
        require(type(raw) is bytes and len(raw) == size and hashlib.sha256(raw).hexdigest() == sha)


def check_binding(row):
    """Check authored facts both at binding and at delivery, before any conflicts are exempted."""
    spec = row.get('shot_spec')
    refs = row.get('ref_images')
    action = row.get('preprocess_actions')
    require(row.get(TRANSFER) is True and row.get('shot_id') == TARGET and row.get('duration_sec') == 5
            and row.get('generation_mode') == '原片视觉换角' and row.get('enable_audio', False) is False
            and type(action) is dict and action.get('strip_source_audio') is False
            and row.get('strip_source_audio', False) is False and row.get('trim_source_ms') is None
            and action.get('trim_source_ms') is None and row.get('source_trim_start_ms') is None
            and row.get('source_trim_end_ms') is None and type(spec) is dict
            and spec.get('blueprint_id') == BLUEPRINT and spec.get('shot_id') == TARGET
            and spec.get('mode') == '原片视觉换角' and spec.get('audio_enabled') is False
            and spec.get('strip_source_audio', False) is False and spec.get('trim_source_ms') is None
            and type(refs) is list and len(refs) == 1 and type(refs[0]) is dict)
    slots, image = spec.get('slot_bindings'), refs[0]
    require(type(slots) is dict and set(slots) == {'Slot_Dancer'}
            and type(slots['Slot_Dancer']) is list and len(slots['Slot_Dancer']) == 1
            and type(slots['Slot_Dancer'][0]) is dict and slots['Slot_Dancer'][0].get('pack_id') == CHARACTER
            and image.get('pack_id') == CHARACTER and image.get('path') == 'views/front.png'
            and image.get('cloud_asset_id') == 'local_asset://char_dafeiyu/views/front.png'
            and not any(image.get(k) for k in ('inactive_for_shot','uploaded_url','stage_ref','upload_id','asset_id'))
            and row.get('source_clip_asset_id') == 'local_asset://bp_gesture_control_dance/clips/shot_01.mp4'
            and not row.get('superseded_ref_images') and not row.get('custom_prompt_override'))


def check_template(state, row, route):
    from .objects import REPOSITORY
    check_binding(row)
    root = REPOSITORY + '/templates/'
    prompt, tiers = row.get('prompt'), row.get('adapter_routes')
    require(state.get('blueprint_id') == BLUEPRINT and state.get('variant_id') == VARIANT
            and state.get('aspect_ratio') == '9:16' and state.get('resolution') == '720p'
            and state.get('sound_mode') == '纯音乐后期贴回' and state.get('enable_audio', False) is False
            and row['ref_images'][0].get('local_path') == root + IMAGE and row.get('source_clip_local') == root + CLIP
            and route.ref.route_id == 'happywan' and route.model == 'happywan'
            and type(prompt) is str and prompt.startswith('【当前实绑参考索引】')
            and all(fragment in prompt for fragment in ('[参考视频1]', '[参考图1]', '前景', '手', '大肥鱼'))
            and type(tiers) is dict and 1 <= len(tiers) <= 3 and 'primary' in tiers)
    for tier in tiers.values():
        require(type(tier) is dict and tier.get('model') == 'happywan' and tier.get('params') == dict(
            generate_type='ref2v', mode='standard', duration=5, resolution='720P',
            aspect_ratio='9:16', sound=False, output_format='mp4'))
