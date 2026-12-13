"""Bounded post-audio metadata and public availability notices (no media I/O)."""
MAX_AUDIO_ITEMS = 4096
MAX_AUDIO_PATH_BYTES = 4096
MAX_AUDIO_INDEX_BYTES = (MAX_AUDIO_ITEMS + 1) * (2 * MAX_AUDIO_PATH_BYTES + 4)


def input_paths(state):
    """Only audio references, never an entire workspace or arbitrary nested plan."""
    pa = state.get('post_assembly') or {}
    if not isinstance(pa, dict): raise ValueError('后期音频方案格式无效')
    for items in (state.get('video_shots', []), pa.get('sfx_cues', []), pa.get('audio_tracks', [])):
        if not isinstance(items, list) or len(items) > MAX_AUDIO_ITEMS or any(not isinstance(x, dict) for x in items):
            raise ValueError('后期镜头、音轨或音效清单格式无效或超过 4096 项')
    aligned = pa.get('aligned_audio_track') or {}
    if not isinstance(aligned, dict): raise ValueError('背景音乐方案格式无效')
    paths = []
    for item in [aligned, *pa.get('sfx_cues', [])]:
        value = item.get('local_path')
        if value is None or value == '': continue
        if (not isinstance(value, str) or len(value.encode('utf-8')) > MAX_AUDIO_PATH_BYTES
                or any(ord(c) < 32 for c in value)):
            raise ValueError('后期音频文件路径无效或过长')
        paths.append(value)
    return paths


def availability(preset_id, *, bgm_expected, bgm_available, sfx_expected, sfx_available):
    bgm_missing = bool(bgm_expected and not bgm_available)
    sfx_missing = sfx_expected - sfx_available
    codes, warnings = [], []
    if bgm_missing:
        codes.append('post_bgm_missing')
        warnings.append('计划中的背景音乐文件缺失，本次合片不包含该背景音乐。')
    if sfx_missing:
        codes.append('post_sfx_missing')
        warnings.append(f'计划中的 {sfx_missing} 处音效文件缺失，本次合片不包含这些音效。')
    return {'editing_preset_id': preset_id, 'check': 'file_presence_only',
            'bgm_expected': bool(bgm_expected), 'bgm_available': bool(bgm_available),
            'bgm_missing': bgm_missing, 'sfx_expected': sfx_expected,
            'sfx_available': sfx_available, 'sfx_missing': sfx_missing,
            'warning_codes': codes, 'warnings': warnings}
