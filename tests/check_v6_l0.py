"""Actual FFmpeg L0 checks; intentional missing-file and parser fault injections."""
import copy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import check_post_audio_expectation as fixtures
from shared import generation_scope
from v6_boundary_hooks import l0_evidence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import video_read


class AutomaticL0(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PostAudioExpectation()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def result(self):
        return {'shot_id': 'shot_01', 'status': 'completed', 'task_id': 'original-provider-task',
                'local_path': str(self.fixture.clip), 'version': 1}

    @l0_evidence(calls=['video_read.generation_tech_fields', 'video_read.generation_tech_fields'])
    def test_silent_intent_passes_technical_check_without_semantic_claim_or_model(self):
        result = video_read.generation_tech_fields(self.result(), {'duration_sec': 1.5, 'dialogue_text': ''})
        self.assertTrue(result['tech_ok'])
        self.assertFalse(result['l0_tech_audit']['semantic_reviewed'])
        self.assertEqual(result['task_id'], 'original-provider-task')
        with patch.object(video_read, 'run_tech_audit', side_effect=AssertionError('must reuse')):
            self.assertIs(video_read.generation_tech_fields(result, {}), result)

    @l0_evidence(calls=['video_read.generation_tech_fields'])
    def test_required_dialogue_missing_is_reported_but_does_not_regenerate(self):
        result = video_read.generation_tech_fields(self.result(), {'duration_sec': 1.5, 'dialogue_text': '早上好'})
        self.assertFalse(result['tech_ok'])
        self.assertTrue(any('静音' in text for text in result['tech_blockers']))
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['version'], 1)

    @l0_evidence(calls=['video_read.generation_tech_fields'] * 3)
    def test_route_sound_without_dialogue_requires_audio_and_preserves_original_take(self):
        for sound in (True, False, 'false'):
            with self.subTest(sound=sound):
                shot = {'duration_sec':1.5, 'dialogue_text':'', 'native_bgm':False,
                        'adapter_routes':{'primary':{'params':{'sound':sound}}}}
                original = self.result()
                result = video_read.generation_tech_fields(original.copy(), shot)
                self.assertEqual({key: result[key] for key in original}, original)
                self.assertIs(result['tech_ok'], sound is not True)
                if sound is True:
                    self.assertTrue(any('静音' in text for text in result['tech_blockers']))

    @l0_evidence(calls=['video_read.automatic_tech_check'])
    def test_black_frozen_output_is_a_technical_blocker(self):
        clip = self.fixture.root / 'black.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=128x96:d=2',
                        '-c:v', 'libx264', '-threads', '1', str(clip)], check=True, capture_output=True, timeout=15)
        report = video_read.automatic_tech_check(clip, expect_audio=False)
        self.assertFalse(report['tech_ok'])
        self.assertTrue(any('黑屏' in text or '冻结' in text for text in report['tech_blockers']))

    @l0_evidence(calls=['video_read.automatic_tech_check', 'video_read.summarize_tech_audit'])
    def test_unavailable_and_partial_checks_are_never_reported_as_pass(self):
        unavailable = video_read.automatic_tech_check(self.fixture.root / 'missing.mp4')
        self.assertIsNone(unavailable['tech_ok'])
        self.assertEqual(unavailable['error_code'], 'video_tech_check_unavailable')
        partial = video_read.summarize_tech_audit({'checks_complete': False, 'blockers': [], 'warnings': ['检查超时']})
        self.assertIsNone(partial['tech_ok'])

    @l0_evidence(calls=['generation_scope.prepare', 'generation_scope.prepare', 'generation_scope.prepare'])
    def test_l0_observations_do_not_invalidate_authorized_generation_inputs(self):
        state = {'run_id': 'test', 'plan_version': 1, 'video_shots': [
            {'shot_id': 'shot_01', 'shot_state': 'generate', 'prompt': '推门进入', 'duration_sec': 5}]}
        before = generation_scope.prepare(state, {})
        changed = copy.deepcopy(state)
        changed['video_shots'][0].update(l0_tech_audit={'tech_ok': True}, tech_ok=True,
                                         tech_blockers=[], tech_warnings=[])
        after = generation_scope.prepare(changed, {})
        self.assertEqual(before['targets']['video'], after['targets']['video'])
        changed['video_shots'][0]['prompt'] = '转身离开'
        self.assertNotEqual(before['targets']['video'], generation_scope.prepare(changed, {})['targets']['video'])


if __name__ == '__main__':
    unittest.main()
