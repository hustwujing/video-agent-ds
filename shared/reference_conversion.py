"""Bounded, offline conversion of a verified source. Run only in a validation slot."""
import io
import json
import os
import subprocess
import sys
import time
import wave
from contextlib import contextmanager
from fractions import Fraction


def _image(width, height, limit):
    # Executed only in the address-space and time limited child below.
    from PIL import Image, ImageOps
    from pillow_heif import register_heif_opener

    register_heif_opener(decode_threads=1, thumbnails=False)
    Image.MAX_IMAGE_PIXELS = 16 * 1024 * 1024
    formats = ('JPEG', 'PNG', 'WEBP', 'GIF', 'BMP', 'TIFF', 'HEIF', 'AVIF')
    with Image.open(sys.stdin.buffer, formats=formats) as source:
        if max(source.size) > 8192 or source.width * source.height > Image.MAX_IMAGE_PIXELS:
            return 2
        if getattr(source, 'n_frames', 1) != 1:
            return 3
        source.load()
        image = ImageOps.exif_transpose(source).convert('RGBA')
        ratio = min(width/image.width, height/image.height)
        fitted = (max(1, round(image.width*ratio)), max(1, round(image.height*ratio)))
        image = image.resize(fitted, Image.Resampling.LANCZOS)
    # Start with a fresh canvas to exclude metadata and pad without cropping.
    canvas = Image.new('RGB', (width, height), 'white')
    canvas.paste(image, ((width-image.width)//2, (height-image.height)//2), image)
    output = io.BytesIO()
    canvas.save(output, 'PNG', compress_level=6)
    if output.tell() > limit:
        output = io.BytesIO()
        canvas.quantize(colors=256, method=Image.Quantize.MEDIANCUT).save(output, 'PNG')
    if output.tell() > limit:
        return 2
    sys.stdout.buffer.write(output.getbuffer())
    return 0


if __name__ == '__main__':
    sys.exit(_image(*map(int, sys.argv[1:])))


from . import process
from .errors import Failure, OperationError


def _fail(message, guidance, code='direct_input_format'):
    raise OperationError(Failure(code, message, 'input_validation', guidance))


_IMAGES = ((b'\xff\xd8\xff', 'jpeg'), (b'\x89PNG\r\n\x1a\n', 'png'), (b'GIF87a', 'gif'),
           (b'GIF89a', 'gif'), (b'BM', 'bmp'), (b'II*\0', 'tiff'), (b'MM\0*', 'tiff'))
_ASF = bytes.fromhex('3026b2758e66cf11a6d900aa0062ce6c')
_FORMATS = {
    'video/mp4':'mov', 'video/quicktime':'mov', 'video/x-m4v':'mov', 'video/3gpp':'mov',
    'video/3gpp2':'mov', 'video/x-matroska':'matroska', 'video/webm':'matroska',
    'video/x-msvideo':'avi', 'video/x-flv':'flv', 'video/mpeg':'mpeg', 'video/mp2t':'mpegts',
    'video/x-ms-wmv':'asf', 'video/ogg':'ogg', 'audio/mpeg':'mp3', 'audio/aac':'aac',
    'audio/mp4':'mov', 'audio/flac':'flac', 'audio/wav':'wav', 'audio/ogg':'ogg',
    'audio/opus':'ogg', 'audio/x-ms-wma':'asf', 'audio/aiff':'aiff', 'audio/amr':'amr',
    'audio/webm':'matroska',
}


def detect(data: bytes, kind: str) -> str:
    """Sniff a container to force the decoder. The decoder validates actual streams."""
    head = data[:512]
    brand = head[8:12] if head[4:8] == b'ftyp' else b''
    if kind == 'image':
        for magic, suffix in _IMAGES:
            if head.startswith(magic):
                return 'image/' + suffix
        if head.startswith(b'RIFF') and head[8:12] == b'WEBP':
            return 'image/webp'
        if brand in (b'avif', b'avis'):
            return 'image/avif'
        if brand in (b'heic', b'heix', b'hevc', b'hevx'):
            return 'image/heic'
        if brand in (b'mif1', b'msf1'):
            return 'image/heif'
    if kind in ('video', 'audio'):
        if head.startswith(_ASF):
            return 'video/x-ms-wmv' if kind == 'video' else 'audio/x-ms-wma'
        if head.startswith(b'OggS'):
            if kind == 'video':
                return 'video/ogg'
            return 'audio/opus' if b'OpusHead' in head else 'audio/ogg'
        if head.startswith(b'\x1aE\xdf\xa3'):
            if kind == 'audio':
                return 'audio/webm'
            return 'video/webm' if b'webm' in head else 'video/x-matroska'
        if brand:
            if kind == 'audio':
                return 'audio/mp4'
            if brand.startswith(b'3gp'):
                return 'video/3gpp'
            if brand.startswith(b'3g2'):
                return 'video/3gpp2'
            return {b'qt  ':'video/quicktime', b'M4V ':'video/x-m4v'}.get(brand, 'video/mp4')
    if kind == 'video':
        if head.startswith(b'RIFF') and head[8:12] == b'AVI ':
            return 'video/x-msvideo'
        if head.startswith(b'FLV'):
            return 'video/x-flv'
        if head.startswith(b'\0\0\1\xba'):
            return 'video/mpeg'
        if head[0:1] == head[188:189] == b'G' or head[4:5] == head[196:197] == b'G':
            return 'video/mp2t'
        if head[4:8] in (b'moov', b'mdat', b'wide'):
            return 'video/quicktime'
    if kind == 'audio':
        if head.startswith(b'ID3') and len(head) >= 10 and max(head[6:10]) < 128:
            offset = 10
            for i, byte in enumerate(head[6:10]):
                offset += byte << (7 * (3 - i))
            if data[offset:offset+2] in (b'\xff\xf1', b'\xff\xf9', b'\xff\xf0', b'\xff\xf8'):
                return 'audio/aac'
        if head.startswith(b'RIFF') and head[8:12] == b'WAVE':
            return 'audio/wav'
        if head.startswith(b'FORM') and head[8:12] in (b'AIFF', b'AIFC'):
            return 'audio/aiff'
        if head.startswith((b'#!AMR\n', b'#!AMR-WB\n')):
            return 'audio/amr'
        if head.startswith(b'fLaC'):
            return 'audio/flac'
        if len(head) > 1 and head[0] == 255 and head[1] & 246 == 240:
            return 'audio/aac'
        if head.startswith(b'ID3') or (len(head) > 1 and head[0] == 255 and head[1] & 224 == 224):
            return 'audio/mpeg'
    _fail('无法识别参考素材格式', '请选择完整的图片、视频或音频文件，请勿只修改扩展名')


@contextmanager
def _file(name):
    fd = os.memfd_create(name)
    try:
        yield fd
    finally:
        os.close(fd)


def _run(argv, fd, deadline, limit, *, out=None, image=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(argv[0], 0)
    os.lseek(fd, 0, os.SEEK_SET)
    args = ['prlimit', '--as=1073741824', '--cpu=12', f'--fsize={limit}', '--', *argv]
    result = process.run(args, stdin=fd, pass_fds=(() if out is None else (out,)),
                         env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'OPENBLAS_NUM_THREADS':'1'},
                         on_stderr=lambda _: None, output_limit=limit+16384, timeout=remaining)
    if image and result.returncode in (2, 3):
        if result.returncode == 3:
            _fail('参考图包含多个画面', '请明确选择一帧或一页后再作为静态图片使用')
        _fail('参考图片超过尺寸或大小限制', '请降低原图分辨率后再试', 'direct_input_size')
    if result.returncode or result.stderr:
        raise subprocess.CalledProcessError(result.returncode, argv[0], stderr=result.stderr[:2048])
    return result.stdout


def _media(fd, fmt, deadline, *, width, height, fps, seconds, rate, audio, limit):
    # A seekable anonymous descriptor supports MOV with a trailing index. Force
    # one demuxer and disallow MOV external data references, playlists and URLs.
    options = ['-v','error','-threads','1','-max_streams','4','-max_pixels','16777216',
               '-max_alloc','67108864','-protocol_whitelist','file','-err_detect','explode','-f',fmt]
    if fmt == 'mov':
        options += ['-enable_drefs','0','-use_absolute_path','0']
    src = '/proc/self/fd/0'
    count = ['-count_frames'] if fmt == 'mpeg' else []
    probe = ['ffprobe', *options, *count, '-show_entries',
             'format=duration:stream=codec_type,width,height,duration,nb_read_frames,avg_frame_rate:stream_disposition=attached_pic',
             '-of','json',src]
    report = json.loads(_run(probe, fd, deadline, 16384))
    streams = [s for s in report['streams'] if not s['disposition']['attached_pic']]
    videos = [s for s in streams if s['codec_type'] == 'video']
    audios = [s for s in streams if s['codec_type'] == 'audio']
    if len(videos) != int(not rate) or len(audios) != int(bool(rate or audio)):
        _fail('参考素材的画面或音轨数量与所选模式不匹配', '请按所选模式提供相应音轨，不会自动删除或添加声音')
    args = ['ffmpeg','-nostdin','-xerror','-abort_on','empty_output_stream','-filter_threads','1',
            *options,'-i',src,'-map_metadata','-1','-map_chapters','-1']
    if rate:
        result = _run([*args,'-map','0:a:0','-ac','1','-ar',str(rate),'-t',str(seconds+0.2),'-f','s16le','pipe:1'],
                      fd, deadline, limit)
        size = rate * seconds * 2
        # Some lossy formats expose encoder priming/padding as decoded samples.
        tolerance = rate // 5 if fmt in ('aac','amr','mp3','asf','mov') else 0
        if abs(len(result)-size) > tolerance:
            _fail('参考音频时长与所选模式不匹配', f'请提供 {seconds} 秒音频')
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as writer:
            writer.setparams((1, 2, rate, 0, 'NONE', ''))
            writer.writeframes(result[:size].ljust(size, b'\0'))
        return buffer.getvalue()
    length = float(videos[0].get('duration', report['format'].get('duration', 0)))
    # MPEG-PS often reports only a single field duration from the pack header.
    if fmt == 'mpeg':
        length = int(videos[0]['nb_read_frames']) / Fraction(videos[0]['avg_frame_rate'])
    if not abs(length-seconds) < 1/fps:
        _fail('参考视频时长与所选模式不匹配', f'请提供 {seconds} 秒视频，不会自动裁切或变速')
    vf = (f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
          f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={fps},format=yuv420p')
    with _file('reference-mp4') as out:
        args += ['-map','0:V:0','-vf',vf,'-c:v','libx264','-threads','1','-preset','veryfast',
                 '-crf','20','-maxrate','5M','-bufsize','2M','-frames:v',str(fps*seconds+1)]
        if audio:
            sound_length = float(audios[0].get('duration', report['format'].get('duration', 0)))
            if not abs(sound_length-seconds) < 0.1:
                _fail('参考视频音轨时长不匹配', '请确认声音与画面覆盖相同的时间范围')
            args += ['-map','0:a:0','-af',f'aresample=44100,apad=whole_dur={seconds},atrim=end={seconds}',
                     '-c:a','aac','-ac','2','-ar','44100','-threads:a','1']
        args += ['-f','mp4','-y',f'/proc/self/fd/{out}']
        _run(args, fd, deadline, limit, out=out)
        return os.pread(out, limit+1, 0)


def convert(data: bytes, kind: str, *, width: int = 0, height: int = 0, limit: int,
            fps: int = 0, seconds: int = 0, audio: bool = False, rate: int = 0) -> bytes:
    if type(data) is not bytes or not 0 < len(data) <= 128 * 1024 * 1024:
        _fail('参考素材大小超出转换限制', '请使用不超过 128 MiB 的完整文件', 'direct_input_size')
    if not (all(type(v) is int for v in (width,height,limit,fps,seconds,rate)) and
            0 < limit <= 16*1024*1024 and type(audio) is bool and
            ((kind == 'audio' and rate in (24000,48000) and seconds == 2) or
             (kind in ('image','video') and 0 < width <= 4096 and 0 < height <= 4096 and rate == 0
              and (kind == 'image' or (fps in (24,30) and seconds in (2,5)))))):
        _fail('目标参考规格未支持', '请核对模型支持的参考规格')
    mime = detect(data, kind)
    deadline = time.monotonic()+15
    try:
        with _file('reference-source') as fd:
            if os.write(fd, data) != len(data):
                raise OSError('short write')
            if kind == 'image':
                args = [sys.executable,'-I',os.path.abspath(__file__),str(width),str(height),str(limit)]
                result = _run(args, fd, deadline, limit, image=True)
            else:
                result = _media(fd, _FORMATS[mime], deadline, width=width, height=height, fps=fps,
                                seconds=seconds, rate=rate, audio=audio, limit=limit)
    except subprocess.TimeoutExpired as exc:
        raise OperationError(Failure('direct_input_timeout', '参考素材转换超时', 'input_validation',
                                     '请降低原文件分辨率或码率')) from exc
    except (ValueError, OSError, KeyError, TypeError, ArithmeticError, subprocess.CalledProcessError,
            process.OutputLimitExceeded) as exc:
        raise OperationError(Failure('direct_input_decode', '无法完整转换参考素材', 'input_validation',
                                     '请检查文件是否完整并核对所选参考规格')) from exc
    if not 0 < len(result) <= limit:
        _fail('转换结果超过所选规格的大小上限', '请降低原文件复杂度后重试', 'direct_input_size')
    return result
