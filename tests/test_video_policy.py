"""Video moderation history and direct receipts grant no resubmission authority."""
from dataclasses import replace
import unittest

from shared import video_policy as policy
from shared.direct_batch import compile_batch
from shared.errors import OperationError, media_failure
from shared.media_reconciliation import direct_reader
from shared.media_routes import ApprovedQuote, RouteAccess, RouteChoice, RouteRegistry
from test_direct_media_adapters import PROMPT, adapter, fake, intents
from test_direct_snapshot import plan


class Moderation(unittest.TestCase):
    def setUp(self):
        self.params = {'duration':5, 'aspect_ratio':'16:9', 'generate_type':'t2v'}

    def test_rejected_input_identity_requires_a_material_change(self):
        prompt = 'A quiet harbour'
        key = policy.fingerprint(prompt, self.params)
        attempt = dict(model='paiwo-v7', route='primary', status='failed',
                       input_fingerprint=key, error=dict(code=policy.TERMINAL))
        rejected = policy.rejected_inputs([attempt])
        for changes in ({}, dict(model_label='unrelated'), dict(resolution='720p')):
            self.assertIn(('paiwo-v7', policy.fingerprint(prompt, self.params | changes)), rejected)
        self.assertNotIn(('paiwo-v7', policy.fingerprint('A hilltop at dawn', self.params)), rejected)
        blocked = policy.aggregate('one', [dict(attempt, error=dict(code=policy.UNCHANGED),
                                                error_category='content_policy')])
        self.assertTrue(blocked['content_policy_unchanged_input'])
        failure = media_failure(dict(ok=False, video_results=[blocked]), 'run_generation')
        self.assertEqual(failure.code, 'video_input_previously_rejected')
        self.assertFalse(failure.retryable)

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
        key = policy.fingerprint('A quiet harbour', self.params)
        prior = dict(model='paiwo-v7', status='failed', input_fingerprint=key)
        self.assertFalse(policy.rejected_inputs([dict(prior, error=dict(code='SUBMISSION_UNKNOWN')),
            dict(prior, error=dict(code='CONTENT_POLICY'), input_fingerprint=None)]))
        for length in (16, 64):
            with self.subTest(length=length):
                rejected = policy.rejected_inputs([dict(prior, error=dict(code='CONTENT_POLICY'),
                                                        input_fingerprint=key[:length])])
                self.assertEqual(rejected, {('paiwo-v7', key[:length])})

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


class DirectModeration(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_video_is_not_reissued_and_repair_needs_new_approval(self):
        initial = plan('ark-video')
        route = initial.route
        registry = RouteRegistry(routes=(route,), adapters=(route.adapter,), limit=1,
            access=(RouteAccess(route, 'test', True, True, True),), reconcilers=(direct_reader(route),))
        choice = RouteChoice(role='video', explicit=route.ref, selection_revision=initial.selection_revision)
        quote, = compile_batch([initial]).quotes
        approved = ApprovedQuote(quote, 'a'*32)
        self.assertEqual(registry.authorize_submission(choice, approved=approved, scope_digest=quote.scope_digest,
                                                       quote_digest=quote.quote_digest,
                                                       video_policy_key=quote.video_policy_key), route)
        api = adapter('ark-video')
        post = fake(dict(id='accepted-1'))
        sent = await api.submit(initial.intent, post)
        poll = fake(dict(id='accepted-1', status='failed', error=dict(code='content_policy_violation')))
        failed = await api.query(sent.accepted, poll, prompt=initial.intent.prompt)
        self.assertEqual(failed.state, 'failed')
        self.assertEqual(failed.incident.failure().code, 'provider_content_rejected')
        self.assertFalse(failed.incident.private_record()['allow_resubmit'])
        changed = replace(initial, intent=replace(initial.intent, prompt='A hilltop at dawn'))
        revised = changed.compile().quote
        self.assertNotEqual(quote.scope_digest, revised.scope_digest)
        with self.assertRaises(OperationError) as caught:
            registry.authorize_submission(choice, approved=approved, scope_digest=revised.scope_digest,
                                          quote_digest=revised.quote_digest, video_policy_key=revised.video_policy_key)
        self.assertEqual(caught.exception.failure.code, 'generation_reconfirmation_required')
        post.send.assert_awaited_once()
        poll.send.assert_awaited_once()

    async def test_prompt_substring_does_not_hide_known_moderation_or_expose_echo(self):
        api = adapter('ark-video')
        for prompt in ('policy', 'e'):
            intent = replace(next(intents('ark-video')), prompt=prompt)
            sent = await api.submit(intent, fake(dict(id='accepted-1')))
            for known in (True, False):
                code = 'content_policy_violation' if known else 'unknown_' + prompt
                poll = fake(dict(id='accepted-1', status='failed', error=dict(code=code, message=prompt)))
                failed = await api.query(sent.accepted, poll, prompt=prompt)
                cause, = failed.incident.causes
                self.assertEqual(cause.reason_status, 'filtered')
                self.assertEqual(cause.code_status, 'present' if known else 'filtered')
                self.assertEqual(failed.incident.failure().code,
                                 'provider_content_rejected' if known else 'provider_unclassified_error')

    async def test_unconfirmed_moderation_message_cannot_prove_rejection(self):
        transport = fake(dict(error=dict(code='content_policy_violation', message=PROMPT)), 503)
        result = await adapter('ark-video').submit(next(intents('ark-video')), transport)
        transport.send.assert_awaited_once()
        self.assertEqual(result.state, 'unknown')
        self.assertEqual(result.incident.failure().code, 'provider_submission_unknown')
        self.assertFalse(result.incident.private_record()['allow_resubmit'])
