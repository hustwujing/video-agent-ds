"""Local conversion of synthetic inputs only. No SQL, network or provider."""
import io
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from PIL import Image
from pillow_heif import register_heif_opener
from shared.errors import OperationError
from shared.reference_conversion import convert, detect


class Conversion(unittest.TestCase):
    @staticmethod
    def sample(suffix, *args):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/('input.'+suffix)
            subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-threads','1','-filter_threads','1',
                            *args,'-threads','1',str(path)], timeout=10,check=True)
            return path.read_bytes()

    def image(self, data):
        png = convert(data, 'image', width=1024, height=1024, limit=1316572)
        self.assertLessEqual(len(png),1316572)
        self.assertEqual(detect(png,'image'),'image/png')
        return Image.open(io.BytesIO(png)).convert('RGB')

    def test_images(self):
        register_heif_opener(decode_threads=1)
        for fmt in ('JPEG','PNG','GIF','WEBP','BMP','TIFF','AVIF','HEIF'):
            with self.subTest(fmt=fmt):
                data = io.BytesIO()
                Image.new('RGB',(48,96),'red').save(data,fmt)
                result = self.image(data.getvalue())
                self.assertEqual(result.size,(1024,1024))
                self.assertEqual(result.getpixel((0,0)),(255,255,255))
                self.assertGreater(result.getpixel((500,500))[0],200)

    def test_large_noisy_image(self):
        data = io.BytesIO()
        Image.effect_noise((1024,1024),100).convert('RGB').save(data,'PNG')
        self.image(data.getvalue())

    def test_multiframe_and_invalid(self):
        for fmt in ('GIF','WEBP','PNG','TIFF'):
            data = io.BytesIO()
            Image.new('RGB',(20,20),'red').save(data,fmt,save_all=True,
                                                 append_images=[Image.new('RGB',(20,20),'blue')])
            with self.subTest(fmt=fmt),self.assertRaisesRegex(OperationError,'多个画面'):
                self.image(data.getvalue())
        for data in (b'\xff\xd8\xffbroken',b'#EXTM3U\nfile:/etc/passwd', b''):
            with self.assertRaises(OperationError):
                self.image(data)

    def test_audio(self):
        for ext in ('flac','wav','mp3','aac','m4a','ogg','opus','wma','aiff','weba','amr'):
            with self.subTest(ext=ext):
                data = (b'#!AMR\n'+(b'\x3c'+bytes(31))*100 if ext == 'amr' else
                        self.sample('webm' if ext == 'weba' else ext,'-f','lavfi','-i','sine=frequency=880:duration=2'))
                result = convert(data, 'audio', rate=24000, seconds=2, limit=256000)
                with wave.open(io.BytesIO(result)) as sound:
                    self.assertEqual(sound.getparams()[:4],(1,2,24000,48000))

    def test_video(self):
        for ext in ('mp4','mov','mkv','webm','avi','flv','ts','mpg','wmv','m4v','m2ts','3gp'):
            with self.subTest(ext=ext):
                args = ['-c:v','h263'] if ext == '3gp' else []
                data = self.sample(ext,'-f','lavfi','-i','color=red:size=176x144:duration=2:rate=24',*args)
                result = convert(data, 'video', width=864,height=496,limit=4000000,seconds=2,fps=24)
                self.assertEqual(detect(result,'video'),'video/mp4')
                self.assertIn(b'avc1',result)

    def test_duration_and_resource_guards(self):
        wav = self.sample('wav','-f','lavfi','-i','sine=frequency=880:duration=1')
        with self.assertRaisesRegex(OperationError,'时长'):
            convert(wav,'audio',seconds=2,rate=48000,limit=256000)
        data = io.BytesIO()
        Image.new('RGB',(8193,1),'blue').save(data,'PNG')
        with self.assertRaisesRegex(OperationError,'超过尺寸'):
            self.image(data.getvalue())
        with self.assertRaises(OperationError):
            convert(data.getvalue(),'image',width=1024,height=1024,limit=2**30)

    def test_audio_cannot_be_silently_removed(self):
        data = self.sample('mov','-f','lavfi','-i','color=red:size=144x96:duration=5:rate=30',
                           '-f','lavfi','-i','sine=frequency=888:duration=5')
        options = dict(width=540,height=960,limit=4000000,seconds=5,fps=30)
        with self.assertRaisesRegex(OperationError,'音轨'):
            convert(data,'video',**options)
        result = convert(data,'video',**options,audio=True)
        self.assertIn(b'mp4a',result)
