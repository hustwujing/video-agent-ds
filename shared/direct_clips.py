"""Ordered, fully decoded attachments for observed video-reference profiles."""
import hashlib
from fractions import Fraction

from . import direct_gesture
from .errors import Failure, OperationError
from . import direct_chain


MIMES = {'tail': 'image/png', 'design': 'image/jpeg', 'image': 'image/png', 'video': 'video/mp4', 'audio': 'audio/wav'}
LIMITS = {'tail': 1_316_572, 'design': 8 * 1024 * 1024, 'image': 1_316_572, 'video': 4_000_000, 'audio': 256_000}
DUAL = 'dual_reference_to_video'
DUAL_SAMPLES = (('H1-D3', 2), ('H1-D4', 5))
DUAL_FIVE = 'happywan:dual:5'
MODES = {direct_gesture.MODE: 'video', 'continuation_to_video': 'tail', DUAL: 'video', 'design_to_video': 'design', 'image_to_video': 'image', 'reference_to_video': 'video'}


RATES = {'ark-video': 24000, 'happywan': 48000}


def dual_original_audio(route, spec):
    """The only dual-reference profile whose original MP4 must include AAC."""
    return (route == 'happywan' and spec.get('mode') == DUAL and spec.get('duration_sec') == 5
            and spec.get('resolution') == '480p' and spec.get('aspect_ratio') == '16:9'
            and spec.get('enable_audio') is False)


def profiles(route, samples):
    """Describe only the inputs of the caller's selected evidence or sale rows."""
    result = {}
    for row in samples:
        mode = row['mode']
        if mode not in MODES:
            continue
        kind = MODES[mode]
        visual = dict(kind=kind, media_type=MIMES[kind], max_bytes=LIMITS[kind], width=864, height=496)
        if kind == 'tail':
            visual.update(kind='image', source='selected_video_tail', role='first_frame', tail_offset_ms=80)
        if kind == 'design':
            visual.update(kind='image', width=2048, height=2048, source='confirmed_design')
        if kind == 'video':
            visual.update(codec='h264', duration_sec=2, fps=24, frames=48, audio_streams=0)
        if mode in (DUAL, direct_gesture.MODE):
            entry = dict(duration_sec=row['duration_sec'], video=visual,
                         image=dict(kind='image', media_type=MIMES['image'], max_bytes=LIMITS['image'],
                                    width=864, height=496))
            if row['duration_sec'] == 5:
                entry['image'].update(width=1200, height=800)
                visual.update(width=540, height=960, duration_sec=5, fps=30, frames=150,
                              audio_streams=1, audio_codec='aac', channels=2, sample_rate_hz=44100,
                              original_audio_sent=True, preserve_original=False)
            if dual_original_audio(route, row):
                entry['original_audio_consent_required'] = True
            if mode == direct_gesture.MODE:
                entry['image'].update(height=675)
                entry.update(template_id=direct_gesture.BLUEPRINT, variant=direct_gesture.VARIANT,
                             target=direct_gesture.TARGET, character=direct_gesture.CHARACTER,
                             exact_originals_required=True, original_audio_consent_required=True)
            result.setdefault(mode, dict(combinations=[]))['combinations'].append(entry)
            continue
        profile = result.setdefault(mode, dict(visual=visual))
        if row['reference_audios']:
            profile['audio'] = dict(media_type=MIMES['audio'], max_bytes=LIMITS['audio'], codec='pcm_s16le',
                                    channels=1, sample_rate_hz=RATES[route], duration_sec=2,
                                    purpose='reference', preserve_original=False)
    return result


def decoder(route, intent):
    # Keep the 5s portrait/AAC envelope separate from all original 2s silent references.
    if route == 'happywan' and intent.mode == direct_gesture.MODE:
        return direct_gesture.MODE
    return DUAL_FIVE if route == 'happywan' and intent.mode == DUAL and intent.duration_sec == 5 else route


def image_count(intent):
    return int(intent.mode in ('edit_image', direct_chain.MODE, 'design_to_video', 'image_to_video', 'continuation_to_video', DUAL, direct_gesture.MODE))


def image_resolution(intent):
    if intent.mode == direct_gesture.MODE:
        return '1200x675'
    return '1200x800' if intent.mode == DUAL and intent.duration_sec == 5 else '864x496'


def kinds(intent):
    if intent.mode in (DUAL, direct_gesture.MODE):
        return ('image', 'video')
    kind = MODES.get(intent.mode)
    return ((kind, 'audio') if intent.enable_audio else (kind,)) if kind else ()


def check_streams(streams, kind, route, frames):
    """Narrow to the observed transport envelope. Never convert an incompatible original."""
    five = route in (DUAL_FIVE, direct_gesture.MODE)
    height = 675 if route == direct_gesture.MODE else 800
    try:
        if five and kind == 'video':
            s, audio = streams
            if ((audio['codec_name'], audio['channels'], audio['sample_rate']) != ('aac', 2, '44100')
                    or Fraction(audio['duration']) != 5):
                raise ValueError('audio')
            frames = [f for f in frames if 'width' in f]
        else:
            s, = streams
        if kind == 'image':
            shape = s['codec_name'], s['width'], s['height']
            valid = shape == ('png', 1200, height) if five else (
                shape == ('png', 864, 496) or route == 'ark-video' and shape == ('mjpeg', 2048, 2048))
        elif kind == 'video':
            shape, fps, seconds = ((540, 960), 30, 5) if five else ((864, 496), 24, 2)
            valid = (s['codec_name'] == 'h264' and (s['width'], s['height']) == shape
                     and Fraction(s['avg_frame_rate']) == fps and Fraction(s['duration']) == seconds
                     and int(s['nb_frames']) == fps * seconds and s.get('sample_aspect_ratio', '1:1') == '1:1'
                     and not any(row.get('rotation', 0) for row in s.get('side_data_list', []))
                     and len(frames) == fps * seconds
                     and all((f['width'], f['height']) == shape
                             and abs(Fraction(f['best_effort_timestamp_time']) - Fraction(i, fps)) <= Fraction(1, 10**6)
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
        if five:
            guidance.update(image=f'请选择 1200×{height} PNG 图片',
                            video='请选择 540×960、30 帧每秒、5 秒的 H.264 MP4 原片，含 44100 Hz 双声道 AAC 音轨')
        raise OperationError(Failure('direct_input_format', '参考素材与模型已验证的规格不匹配',
                                     'input_validation', guidance[kind]))


def png_size(data):
    # Additional wire guard only. The host must fully decode authorized inputs and results.
    if type(data) is not bytes or not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or len(data) < 33:
        return None
    return f"{int.from_bytes(data[16:20], 'big')}x{int.from_bytes(data[20:24], 'big')}"


def design_jpeg(blob):
    # The input worker already decoded the original. Check the SOF at the
    # transport boundary too, without decoding or rewriting the payload.
    if not blob.startswith(b'\xff\xd8') or not blob.endswith(b'\xff\xd9'):
        return False
    offset = 2
    for _ in range(128):
        if offset + 9 > len(blob) or blob[offset] != 255:
            return False
        marker = blob[offset + 1]
        size = int.from_bytes(blob[offset + 2:offset + 4], 'big')
        if size < 2 or offset + size + 2 > len(blob):
            return False
        if marker in (0xc0, 0xc1, 0xc2):
            return size >= 8 and blob[offset + 5:offset + 9] == b'\x08\x00\x08\x00'
        if marker in (0xda, 0xd9):
            return False
        offset += 2 + size
    return False


def verify_transport(intent, kind, blob):
    if (type(blob) is not bytes or not 32 < len(blob) <= LIMITS[kind]
            or kind == 'design' and not design_jpeg(blob)
            or kind in ('image', 'tail') and png_size(blob) != image_resolution(intent)
            or kind == 'video' and blob[4:8] != b'ftyp'
            or kind == 'audio' and (blob[:4] != b'RIFF' or blob[8:12] != b'WAVE')):
        raise ValueError("参考素材与已验证的格式或尺寸不符")


def identities(intent, clips, owner, cid, route):
    from .direct_inputs import LoadedInput
    expected = kinds(intent)
    if not expected or type(clips) is not tuple or len(clips) != len(expected):
        raise ValueError('参考素材缺失或数量不符')
    refs = []
    for clip, kind in zip(clips, expected, strict=True):
        if kind == 'tail':
            from .direct_tail import Tail
            if (type(clip) is not Tail or route != 'ark-video' or clip.verified_for != route
                    or type(clip.data) is not bytes or clip.media_type != MIMES[kind]
                    or not 32 < clip.size <= LIMITS[kind] or hashlib.sha256(clip.data).hexdigest() != clip.sha256
                    or clip.bound.identity()['owner_id'] != owner or clip.bound.identity()['conversation_id'] != cid):
                raise ValueError('接续首帧与原件不一致')
            verify_transport(intent, kind, clip.data)
            refs.append(clip.identity())
            continue
        if type(clip) is not LoadedInput or clip.verified_for != decoder(route, intent):
            raise ValueError('参考素材未经当前模型校验')
        ref = clip.identity()
        if (ref['kind'] != ('image' if kind == 'design' else kind) or ref['owner_id'] != owner or ref['conversation_id'] != cid
                or ref['source'] != 'asset' or ref['media_type'] != MIMES[kind] or clip.media_type != MIMES[kind]
                or type(clip.data) is not bytes or not 0 < clip.size == ref['size'] <= LIMITS[kind]
                or clip.bound.identity()['sha256'] not in (None, clip.original_sha256 or clip.sha256)
                or hashlib.sha256(clip.data).hexdigest() != clip.sha256):
            raise ValueError('参考素材与原件不一致')
        verify_transport(intent, kind, clip.data)
        refs.append(ref)
    if len({ref['asset_id'] for ref in refs}) != len(refs):
        raise ValueError('参考素材身份重复')
    if intent.mode == direct_gesture.MODE:
        direct_gesture.check_originals(refs)
    return refs
