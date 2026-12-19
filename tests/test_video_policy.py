"""Video input refusal never grants permission for a submission."""
import copy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from core import executor
from shared import video_policy as policy
from shared.errors import media_failure


class Moderation(unittest.TestCase):
    def setUp(self):
        self.params = {'duration':5, 'aspect_ratio':'16:9', 'generate_type':'t2v'}
        self.item = {'shot_id':'one','shot_state':'generate','duration_sec':5,
                     'prompt':'A quiet harbour','ref_images':[], 'adapter_routes':{
                         tier:{'params':self.params,'model':'paiwo-v7'}
                         for tier in ('primary','fallback_1','fallback_2')}}
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sent = []
        self.enterContext(patch.dict(os.environ,XIAOBAI_MEDIA_JOB_ID=''))

    def shoot(self, item):
        def upstream(command):
            self.sent.append(command)
            return {'ok':False,'error':{'code':'CONTENT_POLICY'}}
        return executor._execute_single_video_shot('film',self.directory,item,{},'owned',False,upstream,is_repair=True)

    def test_repair_with_identical_input_is_blocked_until_wire_changes(self):
        first = self.shoot(self.item)
        self.assertEqual(len(self.sent),1)
        self.item['attempts'] = first['attempts']
        for change in (None, 'model_label', 'resolution'):
            if change:
                self.params[change] = 'unrelated'
            blocked = self.shoot(self.item)
            self.assertTrue(blocked['content_policy_unchanged_input'])
            self.assertEqual(blocked['error']['code'],policy.UNCHANGED)
            failure = media_failure({'ok':False,'video_results':[blocked]},'run_generation')
            self.assertEqual(failure.code, 'video_input_previously_rejected')
            self.assertFalse(failure.retryable)
            self.assertEqual(len(self.sent),1)
        self.item['prompt'] = 'A hilltop at dawn'
        self.shoot(self.item)
        self.assertEqual(len(self.sent),2)

    def test_ordered_image_video_audio_and_actual_prompt_affect_identity(self):
        params = dict(self.params, ref_images=['a','b'], ref_videos=['c'], audio_urls=['d'])
        original = policy.fingerprint('framing',params)
        alias = dict(self.params,image_urls=['a','b'],video_urls=['c'],ref_audios=['d'])
        self.assertEqual(policy.fingerprint(' framing ',alias), original)
        for key,value in (('duration',6),('aspect_ratio','9:16'),('generate_type','ref2v'),
                          ('ref_images',['b','a']),('ref_videos',['e']),('audio_urls',['f'])):
            self.assertNotEqual(policy.fingerprint('framing',{**params,key:value}),original)
        self.assertNotEqual(policy.fingerprint('edited',params),original)

    def test_uncertain_history_is_never_used_to_invent_a_rejection(self):
        self.item['attempts'] = [{'model':'paiwo-v7','status':'failed',
                                  'input_fingerprint':policy.fingerprint(self.item['prompt'],self.params),
                                  'error':{'code':'SUBMISSION_UNKNOWN'}},
                                 {'model':'paiwo-v7','status':'failed','error':{'code':'CONTENT_POLICY'}}]
        self.assertFalse(policy.rejected_inputs(self.item['attempts']))
        first = self.shoot(self.item)
        self.assertEqual(len(self.sent),1)
        prior = copy.deepcopy(first['attempts'][0])
        prior['input_fingerprint'] = prior['input_fingerprint'][:16]
        self.item['attempts'] = [prior]
        self.assertTrue(self.shoot(self.item)['content_policy_unchanged_input'])
        self.assertEqual(len(self.sent),1)
        prior['model'] = 'another-model'
        self.shoot(self.item)
        self.assertEqual(len(self.sent),2)

    def test_mixed_terminal_reasons_are_not_a_unanimous_policy_failure(self):
        attempts = [{'route':'primary','model':'a','error':{'code':'TASK_FAILED'}},
                    {'route':'fallback_1','model':'a','error':{'code':policy.UNCHANGED},
                     'error_category':'content_policy'},
                    {'route':'fallback_2','model':'b','error':{'code':'UNSUPPORTED_DURATION'}}]
        result = policy.aggregate('one',attempts)
        self.assertNotIn('content_policy_blocked',result)
        self.assertEqual(result['error']['code'],'TASK_FAILED')

    def test_terminal_moderation_metadata_is_bounded_by_known_fields(self):
        for detail in ({'error_code':'CONTENT_POLICY'}, {'error':{'details':{'backend_code':'CONTENT_POLICY'}}},
                       {'error':{'data':{'backend_code':'content_policy'}}}, {'message':'审核未通过'}):
            self.assertTrue(policy.terminal_policy(detail,{}))
        self.assertFalse(policy.terminal_policy({'error':'CONTENT_POLICY','details':[]},{}))
        self.assertFalse(policy.terminal_policy({'other':{'message':'CONTENT_POLICY'}},{}))
