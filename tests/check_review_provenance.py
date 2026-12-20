"""Real media/report persistence with controlled model and speech responses."""
import json
import subprocess
import unittest

import check_post_audio_expectation as fixtures


class ReviewProvenance(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PostAudioExpectation()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        fixtures.observe(self, self.fixture)
        self.fixture.patch({'expect_audio': False})

    def review(self, model='review-model-fixture', speech=None, rubric=True):
        self.fixture.env['XIAOBAI_VIDEO_REVIEW_MODEL'] = model
        return self.fixture.execute('''
from unittest.mock import patch
from core import video_read as review
shared_default=review._shared_vision.__defaults__[0]
def reply(messages, model=None, *, request_id=None, max_tokens=None):
 assert (model or shared_default) == args['model']
 assert request_id is None and max_tokens is None
 if not args['rubric']:return json.dumps({'verdict':'pass','summary':'受控叙述检查结果','issues':[]})
 questions=json.loads(messages[0]['content'][-1]['text'].rsplit('\\n',1)[-1])
 answers={key:{'noul':.1 if key.startswith('has_') else .9} for key in questions}
 answers.update(verdict={'choice':'pass','confidence':.8},visual_score={'score':4},motion_score={'score':4})
 return json.dumps({'answers':answers})
with patch.object(review,'_shared_vision',side_effect=reply) as vision, patch.object(review,'transcribe_audio_local',return_value={'ok':True,'text':args['speech'] or '', 'engine':'fixture-asr'}):
 result=review.read_video('post_output',run_id=args['run'],mode='understand' if args['speech'] is not None else 'qc_audit',provider=review.DECISION_MODEL if args['rubric'] else args['model'],include_refs=False)
from core.orchestrator import load_run_state
print(json.dumps({'report':result,'saved':load_run_state(args['run'])['qc_reports'][-1],'model_calls':vision.call_count}))
''', model=model, speech=speech, rubric=rubric)

    def test_configured_model_and_technical_only_scope_survive_persistence(self):
        for model in ('review-model-fixture', 'another-configured-model'):
            with self.subTest(model=model):
                result = self.review(model)
                report = result['report']
                self.assertTrue(report['passed'])
                self.assertEqual(report['engine'], 'bilibili-gateway/'+model+':decision_rubric')
                self.assertEqual(result['model_calls'], 1)
                self.assertEqual(report['audio_evidence'], 'technical_only')
                self.assertIn('未听验台词及口型同步', report['audit_scope'])
                self.assertEqual(result['saved']['audit_scope'], report['audit_scope'])
                public = json.dumps(report, ensure_ascii=False)
                for claim in ('Gemini Decision 1', '零输出 token', '单次前向原生音画'):
                    self.assertNotIn(claim, public)

    def test_audio_scope_requires_meaningful_transcription(self):
        clip = self.fixture.clip
        clip.unlink()
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=128x96:rate=12:duration=1.5',
                        '-f','lavfi','-i','sine=frequency=440:duration=1.5','-c:v','libx264','-threads','1',
                        '-preset','ultrafast','-c:a','aac','-shortest',str(clip)],check=True,capture_output=True,timeout=20)
        for rubric in (True, False):
            for speech, evidence in (('', 'technical_only'), ('今天我们一起出发', 'asr')):
                with self.subTest(evidence=evidence, rubric=rubric):
                    result = self.review(speech=speech, rubric=rubric)
                    report = result['report']
                    self.assertEqual(result['model_calls'], 1)
                    self.assertEqual(report['audio_evidence'], evidence)
                    self.assertEqual('台词转写核对' in report['audit_scope'], evidence=='asr')
                    self.assertEqual(result['saved']['audit_scope'], report['audit_scope'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
