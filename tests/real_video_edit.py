"""Synthetic video and independent decoded-output checks for real cloud editing."""
import array
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time

from shared.storage_budget import require_data_path

MEDIA_BYTES = 1024 * 1024
COMMAND_BYTES = 16 * 1024 * 1024
AUDIO_RATE = 48000
FREQUENCIES = (440, 660, 880)


def temporary_directory():
    root = Path(os.environ.get('TMPDIR') or Path(__file__).resolve().parents[1] / '.data' / 'real-video-edit-tmp')
    require_data_path(root)
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=root)


def command(args, raw=None):
    if raw is not None and len(raw) > COMMAND_BYTES:
        raise ValueError('Command input exceeds 16 MiB')
    with temporary_directory() as directory:
        with open(Path(directory) / 'input', 'w+b') as source, open(Path(directory) / 'out', 'w+b') as output, open(Path(directory) / 'err', 'w+b') as error:
            source.write(raw or b''); source.seek(0)
            process = subprocess.Popen(args, stdin=source, stdout=output, stderr=error)
            deadline = time.monotonic() + 30
            try:
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(args, 30)
                    if os.fstat(output.fileno()).st_size > COMMAND_BYTES or os.fstat(error.fileno()).st_size > MEDIA_BYTES:
                        raise ValueError('Command output exceeds bounded capture')
                    time.sleep(.02)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
            output.seek(0); error.seek(0)
            result = output.read(COMMAND_BYTES + 1)
            diagnostic = error.read(MEDIA_BYTES + 1)
            if len(result) > COMMAND_BYTES or len(diagnostic) > MEDIA_BYTES:
                raise ValueError('Command output exceeds bounded capture')
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, args, result, diagnostic)
            return result


def samples():
    args = ['ffmpeg', '-v', 'error']
    for color in ('red', 'lime', 'blue'):
        args += ['-f', 'lavfi', '-i', f'color=c={color}:s=160x90:r=12:d=2']
    for frequency in FREQUENCIES:
        args += ['-f', 'lavfi', '-i', f'sine=frequency={frequency}:sample_rate={AUDIO_RATE}:duration=2']
    args += ['-filter_complex_threads', '1', '-filter_complex',
             '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v];[3:a][4:a][5:a]concat=n=3:v=0:a=1[a]',
             '-map', '[v]', '-map', '[a]', '-c:v', 'libx264', '-threads', '1', '-bf', '0',
             '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-movflags', '+faststart', '-fs', str(MEDIA_BYTES)]
    # Seekable MP4 records AAC encoder delay with its edit list; verify the actual
    # source timestamps instead of inferring them from the encoder arguments.
    with temporary_directory() as directory:
        target = Path(directory) / 'source.mp4'
        command(args + [str(target)])
        raw = target.read_bytes()
    verify_source(raw)
    return {'source.mp4': raw}


PROMPT = ('请立即用一个通用沙箱剪辑任务处理附件 source.mp4，不需要生成素材、建立方案或追问。'
          '这是需要自定义 FFmpeg 滤镜的视频剪辑验收，请实际编写和执行代码完成，交付唯一文件 result.mp4。'
          '输入视频6秒：前2秒红色配440Hz音轨、中间2秒绿色配660Hz音轨、最后2秒蓝色配880Hz音轨。'
          '截取原视频[4,6)秒作为第一段，再拼接原视频[0,2)秒作为第二段；删除中间绿色片段。'
          '两段原音频也必须按相同时间区间和顺序截取拼接，每段2秒，先880Hz再440Hz，不能缺段或插入静音。'
          '音视频均从0秒开始，成片4秒、48帧，先蓝后红，不能保留绿色。'
          '画面缩放到320x180、12fps；在成片每帧左上角坐标(8,8)叠加24x16像素纯白色不透明矩形，'
          '其他画面保持原颜色。输出 H.264/yuv420p 视频和 AAC 音频的 MP4。'
          '保存后重新读取成片，实际检查分辨率、时长、48帧、片段顺序、白色矩形与两段音频顺序及非静音。'
          '音频为有损AAC，请按时间戳、有效时长和分段频率检查，不要求逐PCM样本相同；检查通过再交付下载文件。')


def probe(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MEDIA_BYTES:
        raise ValueError('Media must contain 1..1048576 bytes')
    return json.loads(command(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', 'pipe:0'], raw))


def audio_check(raw, audio, frequencies):
    duration = len(frequencies) * 2
    rate = int(audio['sample_rate'])
    # One AAC-LC frame is the maximum mux/decoder tail padding, not permission
    # to omit programme audio. Strict stream duration and interior windows below
    # independently reject missing content.
    if audio.get('codec_name') != 'aac' or audio.get('profile') != 'LC' or not 8000 <= rate <= 96000:
        raise AssertionError('Expected AAC-LC with bounded sample rate')
    start = float(audio.get('start_time', 'nan'))
    stream_duration = float(audio.get('duration', 'nan'))
    if not abs(start) <= 1 / rate or not abs(stream_duration - duration) <= 1 / rate + .001:
        raise AssertionError(f'Audio timeline mismatch: start={start}, duration={stream_duration}, expected={duration}')
    pcm = command(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-map', '0:a:0', '-ac', '1', '-ar', '8000',
                   '-t', str(duration + .3), '-threads', '1', '-f', 'f32le', 'pipe:1'], raw)
    values = array.array('f'); values.frombytes(pcm)
    seconds = len(values) / 8000
    padding = 1024 / rate
    if not duration - 1 / 8000 <= seconds <= duration + padding + 2 / 8000:
        raise AssertionError(f'Decoded audio length mismatch: seconds={seconds}, expected={duration}, padding_limit={padding}')
    # 20ms windows: phase-independent quadrature energy, not waveform equality.
    # A boundary may straddle at most one AAC frame. Every other window must
    # retain the expected tone and non-silence, including the final programme.
    window = 160
    basis = {f: [(math.cos(2 * math.pi * f * i / 8000), math.sin(2 * math.pi * f * i / 8000)) for i in range(window)] for f in FREQUENCIES}
    minima = []; ratios = []
    for offset in range(0, duration * 8000, window):
        center = (offset + window / 2) / 8000
        chunk = values[offset:offset + window]
        energy = sum(float(x) ** 2 for x in chunk)
        rms = math.sqrt(energy / window)
        if not .02 < rms < .5:
            raise AssertionError(f'Audio segment invalid: time={center:.3f}, rms={rms:.6f}')
        minima.append(rms)
        if any(abs(center - cut) <= min(padding, .024) + .01 for cut in range(0, duration + 1, 2)):
            continue
        expected = frequencies[min(int(center // 2), len(frequencies) - 1)]
        powers = {f: 2 * (sum(x * c for x, (c, _) in zip(chunk, table)) ** 2 + sum(x * s for x, (_, s) in zip(chunk, table)) ** 2) / window for f, table in basis.items()}
        ratio = powers[expected] / max(energy, 1e-15)
        if ratio < .8 or max(powers, key=powers.get) != expected:
            raise AssertionError(f'Audio segment invalid: time={center:.3f}, expected_hz={expected}, rms={rms:.6f}, tone_ratio={ratio:.6f}')
        ratios.append(ratio)
    return {'audio_rms': round(math.sqrt(sum(float(x) ** 2 for x in values[:duration * 8000]) / (duration * 8000)), 6),
            'audio_order_hz': list(frequencies), 'audio_duration_seconds': stream_duration,
            'audio_decoded_seconds': seconds, 'audio_padding_limit_seconds': padding,
            'audio_checked_windows': len(ratios), 'audio_rms_windows': len(minima), 'audio_min_window_rms': round(min(minima), 6),
            'audio_min_tone_energy_ratio': round(min(ratios), 6),
            'audio_evidence': 'segment_frequency_order_duration_non_silence_not_waveform_identity'}


def verify_source(raw):
    info = probe(raw)
    streams = info['streams']
    if len(streams) != 2 or [s['codec_type'] for s in streams] != ['video', 'audio']:
        raise AssertionError('Source must have exactly one video and audio stream')
    video, audio = streams
    if (video['width'], video['height'], video['codec_name'], video['pix_fmt'], video['avg_frame_rate'], int(video.get('nb_frames', 0))) != (160, 90, 'h264', 'yuv420p', '12/1', 72):
        raise AssertionError('Source video contract mismatch')
    if float(video.get('start_time', 'nan')) != 0 or float(video.get('duration', 'nan')) != 6:
        raise AssertionError('Source video must start at zero and last six seconds')
    pixels = command(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-map', '0:v:0', '-vf', 'scale=1:1',
                      '-frames:v', '73', '-vsync', '0', '-threads', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1'], raw)
    if len(pixels) != 72 * 3:
        raise AssertionError('Source must decode to exactly 72 frames')
    for frame in range(72):
        color = pixels[frame * 3:(frame + 1) * 3]
        expected = frame // 24
        if color[expected] < 200 or any(color[c] > 45 for c in range(3) if c != expected):
            raise AssertionError(f'Source color order mismatch at frame {frame}')
    return audio_check(raw, audio, FREQUENCIES)


def verify(raw):
    info = probe(raw)
    videos = [s for s in info['streams'] if s['codec_type'] == 'video']
    audios = [s for s in info['streams'] if s['codec_type'] == 'audio']
    if len(videos) != 1 or len(audios) != 1:
        raise AssertionError('Expected one video and one audio stream')
    video, audio = videos[0], audios[0]
    duration = float(info['format'].get('duration', video.get('duration', 0)))
    if (video['width'], video['height'], video['codec_name'], video['pix_fmt']) != (320, 180, 'h264', 'yuv420p'):
        raise AssertionError('Unexpected video size or encoding')
    numerator, denominator = map(int, video['avg_frame_rate'].split('/'))
    if abs(numerator / denominator - 12) > .01 or not 3.85 <= duration <= 4.2 or audio['codec_name'] != 'aac':
        raise AssertionError('Unexpected duration, frame rate or audio encoding')
    if not abs(float(video.get('start_time', 'nan'))) <= .001 or not abs(float(video.get('duration', 'nan')) - 4) <= .001:
        raise AssertionError('Output video must start at zero and last four seconds')
    # Decode once, with a hard frame bound; sparse samples miss bad boundary frames.
    decoded = command(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-map', '0:v:0',
                       '-frames:v', '49', '-vsync', '0', '-threads', '1', '-pix_fmt', 'rgb24',
                       '-f', 'rawvideo', 'pipe:1'], raw)
    frame_bytes = 320 * 180 * 3
    if len(decoded) != 48 * frame_bytes:
        raise AssertionError('Expected exactly 48 decodable output frames')
    colors = []
    for frame in range(48):
        channel = 2 if frame < 24 else 0
        pixels = decoded[frame * frame_bytes:(frame + 1) * frame_bytes]
        def pixel(x, y): return list(pixels[(y * 320 + x) * 3:(y * 320 + x + 1) * 3])
        center = pixel(160, 90)
        if center[channel] < 200 or any(center[i] > 45 for i in range(3) if i != channel):
            raise AssertionError('Edited segment order or source color is incorrect')
        for x, y in ((12, 12), (28, 20)):
            if min(pixel(x, y)) < 220: raise AssertionError('White overlay is missing')
        for x, y in ((2, 2), (40, 32)):
            if pixel(x, y)[channel] < 200 or any(pixel(x, y)[i] > 45 for i in range(3) if i != channel):
                raise AssertionError('Overlay changes pixels outside its declared rectangle')
        if frame in (6, 18, 30, 42): colors.append(center)
    audio_result = audio_check(raw, audio, (880, 440))
    return {'duration_seconds':duration, 'size':[320,180], 'fps':12, 'video_codec':'h264',
            'audio_codec':'aac', **audio_result, 'sampled_colors':colors,
            'segment_order':'blue,blue,red,red', 'verified_frame_count':48,
            'overlay_inside_and_outside_verified':True}
