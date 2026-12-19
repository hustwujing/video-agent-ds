"""Only reuse technical measurements bound to the original full file."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import check_post_audio_expectation as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import post_assemble as post, video_read


class Levels(unittest.TestCase):
    def test_real_technical_audit_survives_restage_and_rejects_same_length_replacement(self):
        fixture = fixtures.PostAudioExpectation()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        audit = video_read.automatic_tech_check(fixture.clip, expect_audio=False)
        self.assertTrue(audit['tech_ok'])
        self.assertEqual(len(audit['media_sha256']), 64)
        take = {'local_path':str(fixture.clip), 'l0_tech_audit':audit}
        shot = {'takes':[take], 'shot_id':'voice'}
        staged = fixture.root / 'another-worker' / 'runs' / fixture.run / fixture.clip.name
        staged.parent.mkdir(parents=True)
        staged.write_bytes(fixture.clip.read_bytes())
        levels = post._extract_cached_audio_levels(shot, staged, run_id=fixture.run)
        self.assertEqual(levels, (audit['mean_volume_db'],audit['max_volume_db']))
        with patch.object(post, '_probe_audio_levels', side_effect=AssertionError('unexpected probe')):
            self.assertFalse(post._should_apply_clip_loudnorm(staged, cached_audio_levels=levels))
        with staged.open('r+b') as stream:
            stream.write(b'X')
        self.assertIsNone(post._extract_cached_audio_levels(shot, staged, run_id=fixture.run))

    def test_trims_and_truncations_measure_the_actual_window(self):
        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / 'clip.mp4'
            with patch.object(post, '_probe_audio_levels', return_value=(-55,-52)) as probe:
                levels = (-19.2, -2.4)
                self.assertTrue(post._should_apply_clip_loudnorm(clip, cached_audio_levels=levels))
                self.assertFalse(post._should_apply_clip_loudnorm(clip, cached_audio_levels=levels,
                                                                 is_silent_or_ambient_shot=True))
                probe.assert_not_called()
                for value in ({'trim_ms':(200,1600)}, {'max_duration_sec':1.5}):
                    self.assertFalse(post._should_apply_clip_loudnorm(clip, cached_audio_levels=levels, **value))
                self.assertEqual(probe.call_count, 2)

    def test_legacy_incomplete_or_nonfinite_audit_never_prevents_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / 'clip.mp4'
            clip.write_bytes(b'abc')
            audit = {'mean_volume_db':-21,'max_volume_db':-2,'file_size_bytes':3}
            shot = {'generated_local_path':str(clip),'l0_tech_audit':audit}
            self.assertIsNone(post._extract_cached_audio_levels(shot, clip))
            audit.update(media_sha256=post.sha256_file(clip), mean_volume_db=float('nan'))
            self.assertIsNone(post._extract_cached_audio_levels(shot, clip))


if __name__ == '__main__':
    unittest.main()
