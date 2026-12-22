"""Pure compiler choices and the stricter direct PixVerse contract. No network."""
from copy import deepcopy
from dataclasses import replace
import json
import os
import unittest
from unittest.mock import Mock, patch

from shared import direct_execution, video_policy
from shared.direct_batch import compile_batch
from shared.errors import OperationError
from shared.media_reconciliation import direct_reader
from shared.media_routes import AcceptedRequest, RouteAccess, RouteChoice, RouteRegistry
from test_direct_media_adapters import adapter, fake
from test_direct_story import build
from test_generation_settings import loader, orchestrator, settings


class PixVerseRoutes(unittest.TestCase):
    def setUp(self):
        self.policy = loader.load_adapter_policy()

    def routes(self, mode='原片视觉换角', duration=5, sound='纯音乐后期贴回', risk='standard', resolution='720p'):
        return orchestrator._resolve_video_routes(self.policy, mode, risk, duration, resolution, '9:16', sound)

    def test_modes_duration_resolution_and_fallbacks(self):
        for mode in ('原片视觉换角', '多图配干声重拍', '定妆图生视频', '文生视频'):
            for risk in ('standard', 'high_copyright_ip'):
                for duration in (3, 5, 45, 60):
                    for resolution in ('480p', '720p', '1080p'):
                        with self.subTest(mode=mode, risk=risk, duration=duration, resolution=resolution):
                            routes = self.routes(mode, duration, risk=risk, resolution=resolution)
                            main = routes['primary']
                            self.assertEqual(main['model'], 'paiwo-v7')
                            self.assertEqual(main['params']['duration'], duration)
                            self.assertEqual(main['params']['resolution'], resolution)
                            self.assertEqual(main['params']['generate_type'], 't2v' if mode == '文生视频' else 'ref2v')
                            self.assertTrue({'mode', 'output_format', 'keep_original_sound', 'prompt_extend'}.isdisjoint(main['params']))
                            self.assertEqual(routes['fallback_1']['model'], 'wan-3.0-enhanced')

    def test_audio_swap_and_explicit_alias(self):
        routes = self.routes(sound='原生配音')
        self.assertTrue(routes['primary']['params']['sound'])
        self.assertTrue(routes['primary']['reference_limits']['supports_audio_url'])
        for alias in ('paiwo-v7', 'PixVerse V7', 'pixverse-v7', '拍我v7'):
            self.assertEqual(orchestrator._resolve_prefer_route(alias, routes), 'primary')

    def test_explicit_two_second_plan_is_rejected_before_authorization(self):
        state = {'blueprint_id': 'free_create', 'video_shots': [{
            'shot_id': 'short', 'shot_state': 'generate', 'duration_sec': 2,
            'duration_explicit': True, 'adapter_routes': self.routes(duration=2)}]}
        with self.assertRaisesRegex(ValueError, '支持 3～60 秒'):
            orchestrator._refresh_shot_timing(state)

    def test_full_wire_identity(self):
        digest = video_policy.wire_digest
        fields = dict(sound=True, resolution='720p', ref_images=['a','b'], seed=1)
        key = digest('one','prompt',fields)
        self.assertEqual(key,digest('one','prompt',dict(reversed(list(fields.items())))))
        for change in [dict(sound=False),dict(resolution='1080p'),dict(ref_images=['b','a']),dict(seed=2)]:
            self.assertNotEqual(key,digest('one','prompt',{**fields,**change}))
        self.assertNotEqual(key,digest('two','prompt',fields))
        self.assertNotEqual(key,digest('one','other',fields))

    def test_pixverse_terminal_receipts(self):
        cases = [
            ({'ErrCode':500063, 'Error':{'Type':'TEXT_CONTENT_REJECTED'}}, 'TASK_CONTENT_POLICY'),
            ({'provider_error_code':'500052'}, 'TASK_CONTENT_POLICY'),
            ({'error':{'details':{'provider_error_type':'AUDIO_CONTENT_REJECTED'}}}, 'TASK_CONTENT_POLICY'),
            ({'error':{'data':{'reason_code':'IMAGE_CONTENT_REJECTED'}}}, 'TASK_CONTENT_POLICY'),
            ({'reason_code':'VIDEO_CONTENT_REJECTED'}, 'TASK_CONTENT_POLICY'),
            ({'ErrCode':712008}, 'TASK_RATE_LIMIT'),
            ({'provider_error_code':500044}, 'TASK_RATE_LIMIT'),
            ({'provider_error_type':'MEDIA_TYPE_MISMATCH'}, 'TASK_INVALID_INPUT'),
            ({'provider_error_code':500069}, 'TASK_PROVIDER_UNAVAILABLE'),
            ({'Error':{'Type':'INSUFFICIENT_CREDITS'}}, 'TASK_PROVIDER_UNAVAILABLE'),
            ({'message':'无法确定是否违规','error':{'code':'INTERNAL_ERROR'}}, 'INTERNAL_ERROR'),
            ({'provider_error_code':[], 'Error':1, 'code':'500063'}, 'INTERNAL_ERROR'),
            ({'unknown':{'ErrCode':500063}, 'ErrCode':999999}, 'INTERNAL_ERROR'),
        ]
        for task, expected in cases:
            with self.subTest(expected=expected, task=task):
                self.assertEqual(video_policy.terminal_failure(task, {}, 'paiwo-v7', 'INTERNAL_ERROR'), expected)
                self.assertEqual(video_policy.terminal_failure(task, {}, 'other', 'INTERNAL_ERROR'), 'INTERNAL_ERROR')

    def test_pixverse_known_codes_are_disjoint_and_recognized(self):
        policy = video_policy
        for table, key in [(policy._PIXVERSE_CODES,'ErrCode'), (policy._PIXVERSE_TYPES,'provider_error_type')]:
            known = set()
            for expected, values in table.items():
                self.assertFalse(known.intersection(values))
                known.update(values)
                for value in values:
                    actual = policy.terminal_failure({}, {'details':{key:value}}, 'paiwo-v7', 'INTERNAL_ERROR')
                    self.assertEqual(actual, expected)


class DirectPixVerse(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}))
        self.api = adapter('pixverse-v7')
        self.state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1, _persist=False,
            resolution='480p', run_id='run', aspect_ratio='16:9', enable_audio=False,
            generation_settings=settings(), script_shots=[dict(duration_sec=3, visual_action='花瓶转动', dialogue_mode='none')])
        self.shot = self.state['video_shots'][0]
        self.plan, = build(self.state, 'pixverse-v7').plans

    def test_reference_inputs_never_silently_truncated_or_ignored(self):
        for field, count in (('ref_images', 1), ('ref_images', 35), ('ref_videos', 1),
                             ('ref_audios', 1), ('ref_audios', 7)):
            data = deepcopy(self.state)
            data['video_shots'][0][field] = [dict(asset_id=f'{i:032x}') for i in range(count)]
            before, policy = deepcopy(data), Mock()
            with self.subTest(field=field, count=count), self.assertRaises(ValueError):
                build(data, 'pixverse-v7', policy_for=policy)
            policy.assert_not_called()
            self.assertEqual(data, before)

    async def test_no_reference_uses_exact_text_generation_once_on_unknown(self):
        before = deepcopy(self.state)
        transport = fake(dict(ErrCode=500063, ErrMsg='unconfirmed'))
        result = await self.api.submit(self.plan.intent, transport)
        transport.send.assert_awaited_once()
        route, request = transport.send.await_args.args
        self.assertEqual((route, request.method, request.path), (self.plan.route, 'POST', '/video/text/generate'))
        self.assertEqual(json.loads(request.body), dict(model='v7', prompt=self.shot['prompt'], duration=3,
            quality='480p', aspect_ratio='16:9', generate_audio_switch=False))
        self.assertEqual(result.state, 'unknown')
        self.assertEqual(result.incident.failure().code, 'provider_submission_unknown')
        self.assertFalse(result.incident.private_record()['allow_resubmit'])
        self.assertEqual(self.state, before)

    async def test_unsupported_combinations_never_reach_transport(self):
        transport = fake({})
        for changes in (dict(duration_sec=2), dict(duration_sec=5), dict(duration_sec=61),
                        dict(resolution='720p'), dict(enable_audio=True), dict(aspect_ratio='9:16')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                await self.api.submit(replace(self.plan.intent, **changes), transport)
        transport.send.assert_not_called()

    def test_cancel_before_submit_prevents_authorization(self):
        batch = compile_batch([self.plan])
        execution = batch.execution(self.plan.target, approval_id='1'*32, job_id='2'*32,
                                    order_key='order', lease='3'*32)
        cur, authorize = Mock(), Mock()
        with patch.dict(os.environ, XIAOBAI_MEDIA_RECOVERY_ONLY=''), \
                patch.object(direct_execution, '_job', return_value={'cancel_requested':1}), \
                patch.object(direct_execution, '_approval'), patch.object(direct_execution, '_original', return_value=None), \
                self.assertRaises(OperationError) as caught:
            direct_execution.intent(cur, execution, authorize=authorize)
        self.assertEqual(caught.exception.failure.code, 'direct_cancelled')
        authorize.assert_not_called()
        cur.execute.assert_not_called()

    def test_conflicting_fallback_cannot_change_request_or_gain_authorization(self):
        self.assertEqual(len(compile_batch([self.plan]).quotes), 1)
        for key, value in (('sound', True), ('duration', 5)):
            data = deepcopy(self.state)
            data['video_shots'][0]['adapter_routes']['fallback_2']['params'][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, '拍摄规格不一致'):
                build(data, 'pixverse-v7')

    async def test_original_attempt_recovery_ignores_new_default(self):
        route, other = self.api.route, adapter('happywan').route
        registry = RouteRegistry(routes=(route, other), adapters=(route.adapter, other.adapter), limit=2,
            access=(RouteAccess(route=other, evidence_id='verified', verified=True, deployed=True, allowed=True),),
            reconcilers=(direct_reader(route), direct_reader(other)))
        self.assertEqual(registry.resolve(RouteChoice(role='video', selection_revision=2, default=other.ref)), other)
        first = fake(dict(ErrCode=0, Resp=dict(video_id=123)))
        submitted = await self.api.submit(self.plan.intent, first)
        first.send.assert_awaited_once()
        self.assertEqual(submitted.state, 'accepted')
        accepted = registry.recover(submitted.accepted)
        self.assertEqual(accepted, AcceptedRequest(route, self.api.scope.request, '123'))
        transport = fake(dict(ErrCode=0, Resp=dict(id=123, status=5)))
        reply = await self.api.query(accepted, transport, prompt=self.plan.intent.prompt)
        transport.send.assert_awaited_once()
        original, request = transport.send.await_args.args
        self.assertEqual((original, request.method, request.path), (route, 'GET', '/video/result/123'))
        self.assertEqual((reply.state, reply.accepted), ('pending', accepted))

    async def test_only_matching_failed_task_can_be_classified(self):
        accepted = AcceptedRequest(self.api.route, self.api.scope.request, '123')
        for tid, status, expected, issue in ((124, 7, 'pending', 'task_identity_mismatch'),
                                             (123, 4, 'pending', None),
                                             (123, 7, 'failed', 'remote_terminal'),
                                             (123, 8, 'failed', 'remote_terminal')):
            with self.subTest(tid=tid, status=status):
                transport = fake(dict(ErrCode=0, Resp=dict(id=tid, status=status)))
                result = await self.api.query(accepted, transport, prompt=self.plan.intent.prompt)
                transport.send.assert_awaited_once()
                self.assertEqual((result.state, result.issue, result.accepted), (expected, issue, accepted))
                if issue:
                    self.assertIsNotNone(result.incident)
                    self.assertEqual(result.incident.failure().side_effect_state, 'accepted')
                    self.assertFalse(result.incident.failure().retryable)
