"""The cloud acceptance must reject defects between its former sample times."""
import unittest
from pathlib import Path

from real_video_edit import command, temporary_directory, verify


class VideoAcceptanceFrames(unittest.TestCase):
    @staticmethod
    def clip(bad_frame=None):
        frames = []
        for index in range(48):
            color = (0, 255, 0) if index == bad_frame else ((0, 0, 255) if index < 24 else (255, 0, 0))
            frame = bytearray(bytes(color) * (320 * 180))
            for y in range(8, 24):
                offset = (y * 320 + 8) * 3
                frame[offset:offset + 24 * 3] = bytes((255, 255, 255)) * 24
            frames.append(frame)
        with temporary_directory() as directory:
            target = Path(directory) / 'fixture.mp4'
            command(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                        '-s', '320x180', '-r', '12', '-i', 'pipe:0', '-f', 'lavfi',
                        '-i', 'sine=frequency=880:sample_rate=48000:duration=2', '-f', 'lavfi',
                        '-i', 'sine=frequency=440:sample_rate=48000:duration=2',
                        '-filter_complex_threads', '1', '-filter_complex', '[1:a][2:a]concat=n=2:v=0:a=1[a]',
                        '-map', '0:v', '-map', '[a]',
                        '-c:v', 'libx264', '-threads', '1', '-bf', '0', '-pix_fmt', 'yuv420p',
                        '-c:a', 'aac', '-movflags', '+faststart', str(target)], b''.join(frames))
            return target.read_bytes()

    def test_valid_video_checks_every_frame(self):
        self.assertEqual(verify(self.clip())['verified_frame_count'], 48)

    def test_green_first_frame_is_rejected(self):
        with self.assertRaisesRegex(AssertionError, 'segment order or source color'):
            verify(self.clip(bad_frame=0))

    def test_green_frame_at_cut_is_rejected(self):
        with self.assertRaisesRegex(AssertionError, 'segment order or source color'):
            verify(self.clip(bad_frame=23))


if __name__ == '__main__': unittest.main()
