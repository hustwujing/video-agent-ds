"""Synthetic video and independent decoded-output checks for real cloud editing."""
import array
import json
import math
import subprocess


def command(args, raw=None):
    return subprocess.run(args, input=raw, capture_output=True, check=True, timeout=30).stdout


def samples():
    args = ['ffmpeg', '-v', 'error']
    for color in ('red', 'lime', 'blue'):
        args += ['-f', 'lavfi', '-i', f'color=c={color}:s=160x90:r=12:d=2']
    args += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=16000:duration=6',
             '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]', '-map', '[v]', '-map', '3:a',
             '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
             '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1']
    return {'source.mp4': command(args)}


PROMPT = ('请立即用一个通用沙箱剪辑任务处理附件 source.mp4，不需要生成素材、建立方案或追问。'
          '这是需要自定义 FFmpeg 滤镜的视频剪辑验收，请实际编写和执行代码完成，交付唯一文件 result.mp4。'
          '输入视频约6秒：前2秒红色、中间2秒绿色、最后2秒蓝色，带连续440Hz音轨。'
          '截取原视频[4,6)秒作为第一段，再拼接原视频[0,2)秒作为第二段；删除中间绿色片段。'
          '两段原音频也必须按相同顺序截取拼接，保留有声结果。成片约4秒，先蓝后红，不能保留绿色。'
          '画面缩放到320x180、12fps；在成片每帧左上角坐标(8,8)叠加24x16像素纯白色不透明矩形，'
          '其他画面保持原颜色。输出 H.264/yuv420p 视频和 AAC 音频的 MP4。'
          '保存后重新读取成片，检查分辨率、时长、片段顺序、白色矩形与非静音音轨，再交付下载文件。')


def verify(raw):
    info = json.loads(command(['ffprobe', '-v', 'error', '-show_streams', '-show_format',
                               '-of', 'json', 'pipe:0'], raw))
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
    pcm = command(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-vn', '-ac', '1', '-ar', '8000',
                   '-f', 'f32le', 'pipe:1'], raw)
    values = array.array('f'); values.frombytes(pcm)
    if not 3.85 <= len(values) / 8000 <= 4.25:
        raise AssertionError('Edited audio duration is incorrect')
    rms = math.sqrt(sum(float(x) ** 2 for x in values) / len(values))
    if not .02 < rms < .5: raise AssertionError('Output audio is silent or corrupted')
    return {'duration_seconds':duration, 'size':[320,180], 'fps':12, 'video_codec':'h264',
            'audio_codec':'aac', 'audio_rms':round(rms,6), 'sampled_colors':colors,
            'segment_order':'blue,blue,red,red', 'verified_frame_count':48,
            'overlay_inside_and_outside_verified':True}
