"""The cloud acceptance must reject defects between its former sample times."""
import unittest
import uuid

from scripts.real_machine_hooks import DirectToolEvidence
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

    def check_clip(self, bad_frame=None):
        identity = {'execution_id': uuid.uuid4().hex}
        with DirectToolEvidence(self._testMethodName, identity) as trace:
            encoded, checked = [], []

            def encode():
                encoded.append(self.clip(bad_frame))
                return encoded[0]

            raw = trace.call('video.encode', encode,
                lambda data: dict(result_category='encoded', actual_bytes=len(data)))

            def inspect():
                checked.append(raw)
                return verify(raw)

            def summary(result):
                return dict(result_category='verified', result_count=result['verified_frame_count'])

            def failure(exc):
                if not isinstance(exc, AssertionError) or str(exc) != 'Edited segment order or source color is incorrect':
                    return {}
                return dict(error_code='video_color_mismatch', error_phase='verification',
                            reason='video_color_mismatch', data=dict(result_count=0))

            if bad_frame is None:
                result = trace.call('video.verify', inspect, summary)
                self.assertEqual(result['verified_frame_count'], 48)
            else:
                with self.assertRaisesRegex(AssertionError, 'segment order or source color'):
                    trace.call('video.verify', inspect, summary, failure=failure,
                               injection_point=self._testMethodName)

            def identity_check():
                self.assertIs(checked[0], encoded[0])
                self.assertGreater(len(checked[0]), 0)
                return dict(actual_bytes=len(checked[0]), expected_count=len(encoded[0]))

            def route():
                self.assertEqual([call['name'] for call in trace.calls], ['video.encode', 'video.verify'])
                self.assertEqual([call['outcome'] for call in trace.calls],
                                 ['completed', 'completed' if bad_frame is None else 'failed'])
                return dict(matched_count=len(trace.calls), expected_count=2)

            def unique():
                self.assertEqual((len(encoded), len(checked)), (1, 1))
                self.assertEqual(len({call['id'] for call in trace.calls}), 2)
                return dict(submit_count=len(encoded), result_count=len(checked))

            trace.assertion('original_identity_preserved', identity_check)
            trace.assertion('dedicated_tools_first', route)
            trace.assertion('no_duplicate_side_effects', unique)

    def test_valid_video_checks_every_frame(self):
        self.check_clip()

    def test_green_first_frame_is_rejected(self):
        self.check_clip(bad_frame=0)

    def test_green_frame_at_cut_is_rejected(self):
        self.check_clip(bad_frame=23)


if __name__ == '__main__': unittest.main()
