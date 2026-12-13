"""Resolve the planned post audio against a pinned view and owned file index."""
import json
from pathlib import Path

from shared.post_audio import MAX_AUDIO_INDEX_BYTES, MAX_AUDIO_ITEMS, MAX_AUDIO_PATH_BYTES, availability, input_paths
from shared.workspace import workspace_key
from .loader import WORKSPACE_ROOT, allowed_local_media_path, load_shared_assets
from .orchestrator import load_run_state


def file_available(path):
    return allowed_local_media_path(path) and path.is_file()


def resolve_sfx(cue, catalog, available=file_available):
    for value in (cue.get('local_path'), (catalog.get(str(cue.get('asset_id') or '')) or {}).get('local_path')):
        if isinstance(value, str) and value.strip():
            path = Path(value.strip())
            if available(path): return path
    return None


def resolve_audio(state, preset, catalog, *, available=file_available, bgm_override=None):
    input_paths(state)
    pa = state.get('post_assembly') or {}
    aligned = pa.get('aligned_audio_track') or {}
    bgm_expected = bool(bgm_override or aligned or any(x.get('track_type') == '背景音乐' for x in pa.get('audio_tracks', [])))
    raw = bgm_override or aligned.get('local_path')
    bgm = Path(raw) if raw else None
    if bgm is not None and not available(bgm): bgm = None
    active = {s.get('shot_id') for s in state.get('video_shots', []) if s.get('shot_state') != 'skip'}
    cues = [(cue, resolve_sfx(cue, catalog, available)) for cue in pa.get('sfx_cues', [])
            if preset.get('burn_sfx', True) and cue.get('at_shot_id') in active]
    report = availability(preset['preset_id'], bgm_expected=bgm_expected, bgm_available=bgm is not None,
                          sfx_expected=len(cues), sfx_available=sum(path is not None for _, path in cues))
    return report, bgm, cues


def preflight(run_id, workspace_index):
    # The index contains only referenced audio files, already intersected with
    # the authoritative manifest. It never triggers a media download.
    with Path(workspace_index).open('rb') as stream:
        raw = stream.read(MAX_AUDIO_INDEX_BYTES + 1)
    if len(raw) > MAX_AUDIO_INDEX_BYTES: raise ValueError('音频文件清单过大')
    names = json.loads(raw)
    if (not isinstance(names, list) or len(names) > MAX_AUDIO_ITEMS + 1
            or any(not isinstance(name, str) or len(name.encode('utf-8')) > MAX_AUDIO_PATH_BYTES for name in names)):
        raise ValueError('音频文件清单格式无效或过大')
    names = {workspace_key(name) for name in names}
    def available(path):
        if path.is_relative_to(WORKSPACE_ROOT):
            return path.relative_to(WORKSPACE_ROOT).as_posix() in names
        return file_available(path)
    state = load_run_state(run_id)
    shared = load_shared_assets()
    preset_id = state.get('editing_preset_id') or 'edit_mv_beat_sync'
    preset = shared['editing_presets'].get(preset_id)
    if preset is None: raise ValueError('后期剪辑预设不存在，请重新选择')
    return resolve_audio(state, preset, shared.get('audio_sfx') or {}, available=available)[0]
