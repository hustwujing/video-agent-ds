"""Real local FFmpeg checks; no model, network, SQL or sandbox submission."""
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from real_video_edit import command, samples, temporary_directory, verify, verify_source, MEDIA_BYTES


class EditAudioFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = temporary_directory()
        cls.root = Path(cls.directory.name)
        # Generate exactly once; every positive/negative edit uses these bytes.
        cls.source = samples()['source.mp4']
        cls.path = cls.root / 'source.mp4'
        cls.path.write_bytes(cls.source)
        print(json.dumps({'fixture_sha256': hashlib.sha256(cls.source).hexdigest(),
                          'fixture_bytes': len(cls.source), 'source': verify_source(cls.source)}), flush=True)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def edited(self, variant='valid', rate=48000):
        intervals = ((0, 2), (4, 6)) if variant == 'wrong_order' else ((4, 6), (0, 2))
        if variant == 'one_segment_twice': intervals = ((4, 6), (4, 6))
        if variant == 'early_cut_100ms': intervals = ((4, 5.9), (0, 2.1))
        graph = ('[0:v]split=2[v0][v1];[v0]trim=start=4:end=6,setpts=PTS-STARTPTS[b];'
                 '[v1]trim=start=0:end=2,setpts=PTS-STARTPTS[r];'
                 '[b][r]concat=n=2:v=1:a=0,scale=320:180,drawbox=x=8:y=8:w=24:h=16:color=white:t=fill[v];'
                 '[0:a]asplit=2[a0][a1];')
        for i, (start, end) in enumerate(intervals):
            graph += f'[a{i}]atrim=start={start}:end={end},asetpts=PTS-STARTPTS[t{i}];'
        graph += '[t0][t1]concat=n=2:v=0:a=1'
        suffix = {'silent': ',volume=0', 'missing_segment': ',atrim=end=2',
                  'short_96ms': ',atrim=end=3.904', 'middle_silence': ",volume=0:enable='between(t,1,1.2)'",
                  'silent_tail_96ms': ",volume=0:enable='gte(t,3.904)'",
                  'cut_silence': ",volume=0:enable='between(t,1.98,2.02)'",
                  'shifted_pts': ',asetpts=PTS+0.1/TB'}.get(variant, '')
        graph += suffix + '[a]'
        target = self.root / f'{self._testMethodName}-{rate}.mp4'
        command(['ffmpeg', '-v', 'error', '-i', str(self.path), '-filter_complex_threads', '1',
                 '-filter_complex', graph, '-map', '[v]', '-map', '[a]', '-c:v', 'libx264',
                 '-threads', '1', '-bf', '0', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ar', str(rate),
                 '-b:a', '64k', '-movflags', '+faststart', '-fs', str(MEDIA_BYTES), str(target)])
        return target.read_bytes()

    def test_valid_exact_source_cut_order(self):
        result = verify(self.edited())
        self.assertEqual(result['verified_frame_count'], 48)
        self.assertEqual(result['audio_order_hz'], [880, 440])
        self.assertEqual(result['audio_duration_seconds'], 4)
        self.assertGreaterEqual(result['audio_checked_windows'], 190)
        print(json.dumps({'valid_output': result}), flush=True)

    def test_valid_lossy_resampling_keeps_order_and_duration(self):
        result = verify(self.edited(rate=44100))
        self.assertEqual(result['audio_order_hz'], [880, 440])
        self.assertGreaterEqual(result['audio_min_tone_energy_ratio'], .8)

    def reject(self, variant, reason):
        with self.assertRaisesRegex(AssertionError, reason) as caught:
            verify(self.edited(variant))
        print(json.dumps({'negative': variant, 'actual_rejection': str(caught.exception)}), flush=True)

    def test_wrong_order(self): self.reject('wrong_order', 'Audio segment invalid')
    def test_only_one_segment_repeated(self): self.reject('one_segment_twice', 'Audio segment invalid')
    def test_silence(self): self.reject('silent', 'Audio segment invalid')
    def test_missing_segment(self): self.reject('missing_segment', 'Audio timeline mismatch')
    def test_short_96ms(self): self.reject('short_96ms', 'Audio timeline mismatch')
    def test_internal_silence(self): self.reject('middle_silence', 'Audio segment invalid')
    def test_silent_tail_not_excused_by_mux_duration(self): self.reject('silent_tail_96ms', 'Audio segment invalid')
    def test_nonzero_audio_pts(self): self.reject('shifted_pts', 'Audio timeline mismatch')
    def test_early_frequency_cut(self): self.reject('early_cut_100ms', 'Audio segment invalid')
    def test_silence_at_cut_not_exempted(self): self.reject('cut_silence', 'Audio segment invalid')

    def test_media_byte_limit(self):
        with self.assertRaisesRegex(ValueError, '1048576'):
            verify(b'x' * (MEDIA_BYTES + 1))

    def test_system_partition_tmpdir_rejected_before_creation(self):
        # The project's real storage check must reject a configured root disk.
        # No mkdir or encoder starts before it, even for a nonexistent child.
        target = Path('/tmp/v6-edit-audio-must-not-create')
        with patch.dict(os.environ, {'TMPDIR': str(target), 'XIAOBAI_STORAGE_REQUIRE_DATA_DISK': '1'}):
            with self.assertRaisesRegex(RuntimeError, 'data filesystem'):
                temporary_directory()
        self.assertFalse(target.exists())


if __name__ == '__main__':
    unittest.main()
