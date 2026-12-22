"""Ordered, fully decoded attachments for observed video-reference profiles."""
import hashlib
from fractions import Fraction

from .errors import Failure, OperationError


MIMES = {'image': 'image/png', 'video': 'video/mp4', 'audio': 'audio/wav'}
LIMITS = {'image': 1_316_572, 'video': 4_000_000, 'audio': 256_000}
MODES = {'image_to_video': 'image', 'reference_to_video': 'video'}


RATES = {'ark-video': 24000, 'happywan': 48000}


def profiles(route, samples):
    """Describe only the inputs of the caller's selected evidence or sale rows."""
    result = {}
    for row in samples:
        mode = row['mode']
        if mode not in MODES:
            continue
        kind = MODES[mode]
        visual = dict(kind=kind, media_type=MIMES[kind], max_bytes=LIMITS[kind], width=864, height=496)
        if kind == 'video':
            visual.update(codec='h264', duration_sec=2, fps=24, frames=48, audio_streams=0)
        profile = result.setdefault(mode, dict(visual=visual))
        if row['reference_audios']:
            profile['audio'] = dict(media_type=MIMES['audio'], max_bytes=LIMITS['audio'], codec='pcm_s16le',
                                    channels=1, sample_rate_hz=RATES[route], duration_sec=2,
                                    purpose='reference', preserve_original=False)
    return result


def kinds(intent):
    kind = MODES.get(intent.mode)
    return ((kind, 'audio') if intent.enable_audio else (kind,)) if kind else ()


def check_streams(streams, kind, route, frames):
    """Narrow to the observed transport envelope. Never convert an incompatible original."""
    try:
        s, = streams
        if kind == 'image':
            valid = (s['codec_name'], s['width'], s['height']) == ('png', 864, 496)
        elif kind == 'video':
            valid = ((s['codec_name'], s['width'], s['height']) == ('h264', 864, 496)
                     and Fraction(s['avg_frame_rate']) == 24 and Fraction(s['duration']) == 2
                     and int(s['nb_frames']) == 48 and s.get('sample_aspect_ratio', '1:1') == '1:1'
                     and not any(row.get('rotation', 0) for row in s.get('side_data_list', []))
                     and len(frames) == 48
                     and all((f['width'], f['height']) == (864, 496)
                             and abs(Fraction(f['best_effort_timestamp_time']) - Fraction(i, 24)) <= Fraction(1, 10**6)
                             for i, f in enumerate(frames)))
        else:
            rate = str(RATES[route])
            valid = (s['codec_name'] == 'pcm_s16le' and s['channels'] == 1
                     and s['sample_rate'] == rate and Fraction(s['duration']) == 2)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, AttributeError):
        valid = False
    if not valid:
        guidance = {'image': '请选择 864×496 PNG 图片',
                    'video': '请选择 864×496、24 帧每秒、2 秒的无声 H.264 MP4 原片',
                    'audio': f'请选择 {RATES.get(route, 0)} Hz、2 秒、单声道 16 位 PCM WAV 音频'}
        raise OperationError(Failure('direct_input_format', '参考素材与模型已验证的规格不匹配',
                                     'input_validation', guidance[kind]))


def identities(intent, clips, owner, cid, route):
    from .direct_inputs import LoadedInput
    expected = kinds(intent)
    if not expected or type(clips) is not tuple or len(clips) != len(expected):
        raise ValueError('参考素材缺失或数量不符')
    refs = []
    for clip, kind in zip(clips, expected, strict=True):
        if type(clip) is not LoadedInput or clip.verified_for != route:
            raise ValueError('参考素材未经当前模型校验')
        ref = clip.identity()
        if (ref['kind'] != kind or ref['owner_id'] != owner or ref['conversation_id'] != cid
                or ref['source'] != 'asset' or ref['media_type'] != MIMES[kind] or clip.media_type != MIMES[kind]
                or type(clip.data) is not bytes or not 0 < clip.size == ref['size'] <= LIMITS[kind]
                or clip.bound.identity()['sha256'] not in (None, clip.sha256)
                or hashlib.sha256(clip.data).hexdigest() != clip.sha256):
            raise ValueError('参考素材与原件不一致')
        refs.append(ref)
    if len({ref['asset_id'] for ref in refs}) != len(refs):
        raise ValueError('参考素材身份重复')
    return refs
