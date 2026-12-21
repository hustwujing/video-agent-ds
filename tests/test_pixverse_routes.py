"""Compiler and actual CLI argument contracts; injected receipts, no paid calls."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core import executor, loader, orchestrator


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
        self.assertEqual(routes['primary']['updream_field_map']['ref_audios'], 'audio_urls')
        for alias in ('paiwo-v7', 'PixVerse V7', 'pixverse-v7', '拍我v7'):
            self.assertEqual(orchestrator._resolve_prefer_route(alias, routes), 'primary')

    def test_explicit_two_second_plan_is_rejected_before_authorization(self):
        state = {'blueprint_id': 'free_create', 'video_shots': [{
            'shot_id': 'short', 'shot_state': 'generate', 'duration_sec': 2,
            'duration_explicit': True, 'adapter_routes': self.routes(duration=2)}]}
        with self.assertRaisesRegex(ValueError, '支持 3～60 秒'):
            orchestrator._refresh_shot_timing(state)

    def execute(self, *, images=0, video=False, audios=0, cancelled=False, error=None, duration=5,
                mode='定妆图生视频'):
        shot = {'shot_id': 'one', 'duration_sec': duration, 'duration_explicit': True,
                'prompt': '自然光下，陶瓷花瓶轻轻旋转。', 'generation_mode': mode,
                'adapter_routes': self.routes(mode=mode, duration=duration),
                'ref_images': [{'uploaded_url': f'https://example.test/image{i}.png'} for i in range(images)],
                'ref_audios': [{'uploaded_url': f'https://example.test/audio{i}.wav'} for i in range(audios)]}
        if video:
            shot['uploaded_clip_url'] = 'https://example.test/original.mp4'
        before = copy.deepcopy(shot)
        calls = []
        def run(command):
            calls.append((command, json.loads(Path(command[command.index('--params-json') + 1]).read_text())))
            return {'ok': False, 'error': error or {'code': 'SUBMISSION_UNKNOWN', 'message': 'injected unknown'}}
        stop = threading.Event()
        if cancelled:
            stop.set()
        with tempfile.TemporaryDirectory() as directory, patch.object(executor, '_persist_active_task_locked'):
            result = executor._execute_single_video_shot('owned', Path(directory), shot, self.policy,
                'owned-project', False, run, cancel_event=stop)
        self.assertEqual(shot, before)
        return result, calls

    def test_reference_wire_limits_and_unknown_never_resubmits(self):
        result, calls = self.execute(images=35, video=True, audios=7)
        self.assertEqual(len(calls), 1)
        command, params = calls[0]
        self.assertEqual(command[command.index('--model') + 1], 'paiwo-v7')
        self.assertEqual(params['generate_type'], 'ref2v')
        self.assertEqual((len(params['ref_images']), len(params['ref_videos']), len(params['audio_urls'])), (30, 1, 5))
        self.assertEqual(result['status'], 'halted')

    def test_no_reference_uses_text_generation(self):
        _, calls = self.execute()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]['generate_type'], 't2v')
        self.assertTrue({'ref_images', 'ref_videos', 'audio_urls'}.isdisjoint(calls[0][1]))

    def test_free_create_added_references_reach_provider(self):
        for refs, field in (({'images': 1}, 'ref_images'), ({'video': True}, 'ref_videos'),
                            ({'images': 1, 'audios': 1}, 'audio_urls')):
            with self.subTest(refs=refs):
                _, calls = self.execute(mode='文生视频', **refs)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][1]['generate_type'], 'ref2v')
                self.assertEqual(len(calls[0][1][field]), 1)

    def test_accepted_pending_keeps_original_identity(self):
        result, calls = self.execute(images=1, error={'code': 'PROVIDER_PENDING', 'data': {'task_id': 'original'}})
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['task_id'], 'original')
        self.assertTrue(result['timeout_pending'])

    def test_cancel_before_submit_and_unsupported_explicit_duration(self):
        _, calls = self.execute(cancelled=True)
        self.assertEqual(calls, [])
        result, calls = self.execute(duration=61)
        self.assertEqual(calls, [])
        self.assertTrue(all(row['error']['code'] == 'UNSUPPORTED_DURATION' for row in result['attempts']))

    def test_original_attempt_recovery_does_not_resolve_new_default(self):
        shot = {'shot_id': 'one', 'adapter_routes': self.routes()}
        original = [{'task_id': 'old-happywan-task', 'state': 'accepted'}]
        with tempfile.TemporaryDirectory() as directory, patch.object(executor, '_recover_original_generation',
                return_value={'status': 'halted', 'task_id': 'old-happywan-task'}) as recovery:
            result = executor._execute_single_video_shot('owned', Path(directory), shot, self.policy,
                'owned-project', False, executor.default_updream_runner, original_attempts=original)
        self.assertEqual(result['task_id'], 'old-happywan-task')
        self.assertEqual(recovery.call_args.args[3], original)

    def test_identical_fallbacks_preserve_actual_error_and_fresh_authorization(self):
        route = self.routes()['primary']
        routes = {tier: copy.deepcopy(route) for tier in ('primary','fallback_1','fallback_2')}
        with patch.object(self, 'routes', return_value=routes):
            for _ in range(2):
                result, calls = self.execute(error={'code':'INTERNAL_ERROR'})
                self.assertEqual(len(calls), 1)
                self.assertEqual(result['error']['code'], 'INTERNAL_ERROR')
                self.assertFalse(result.get('content_policy_blocked'))
                self.assertEqual(len(result['attempts']), 1)
            routes['fallback_2']['params']['sound'] = not route['params'].get('sound',False)
            result, calls = self.execute(error={'code':'INTERNAL_ERROR'})
            self.assertEqual(len(calls), 2)
            self.assertEqual([a['route'] for a in result['attempts']], ['primary','fallback_2'])

    def test_full_wire_identity(self):
        digest = executor.video_policy.wire_digest
        fields = dict(sound=True, resolution='720p', ref_images=['a','b'], seed=1)
        key = digest('one','prompt',fields)
        self.assertEqual(key,digest('one','prompt',dict(reversed(list(fields.items())))))
        for change in [dict(sound=False),dict(resolution='1080p'),dict(ref_images=['b','a']),dict(seed=2)]:
            self.assertNotEqual(key,digest('one','prompt',{**fields,**change}))
        self.assertNotEqual(key,digest('two','prompt',fields))
        self.assertNotEqual(key,digest('one','other',fields))

    def test_pixverse_terminal_receipts(self):
        from shared.provider import failed_video_code
        from shared.errors import generation_error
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
                code = failed_video_code(task, {}, {'model':'paiwo-v7'}, 'INTERNAL_ERROR')
                self.assertEqual(code, expected)
                self.assertEqual(failed_video_code(task, {}, {'model':'other'}, 'INTERNAL_ERROR'), 'INTERNAL_ERROR')
                failure = generation_error({'code':code,'data':{'task_id':'original'}})
                self.assertEqual(failure.side_effect_state, 'accepted')
                self.assertFalse(failure.retryable)
        self.assertEqual(generation_error({'code':'INTERNAL_ERROR'}).side_effect_state,'unknown')

    def test_pixverse_known_codes_are_disjoint_and_recognized(self):
        policy = executor.video_policy
        for table, key in [(policy._PIXVERSE_CODES,'ErrCode'), (policy._PIXVERSE_TYPES,'provider_error_type')]:
            known = set()
            for expected, values in table.items():
                self.assertFalse(known.intersection(values))
                known.update(values)
                for value in values:
                    actual = policy.terminal_failure({}, {'details':{key:value}}, 'paiwo-v7', 'INTERNAL_ERROR')
                    self.assertEqual(actual, expected)

    def test_only_matching_failed_task_can_be_classified(self):
        from shared import provider
        row = {'task_id':'original','project_id':None,'state':'accepted',
               'receipt':{'video_input':{'model':'paiwo-v7'}}}
        for tid, status, expected in [('other','failed','PROVIDER_PENDING'),
                                      ('original','running','PROVIDER_PENDING'),
                                      ('original','cancelled','TASK_CANCELLED'),
                                      ('original','failed','TASK_CONTENT_POLICY')]:
            calls = []
            def upstream(cmd):
                calls.append(cmd)
                return {'ok':True,'data':{'task':{'task_id':tid,'status':status,'error':{
                    'code':'INTERNAL_ERROR','provider_error_type':'TEXT_CONTENT_REJECTED'}}}}
            with self.subTest(status=status, tid=tid), patch.object(provider, 'persist_receipt') as save, \
                    patch.object(provider.media, 'progress'), patch.object(provider.obs, 'event'):
                reply = provider._submit_or_collect({},'key','video','one',[],None,upstream,row,None,{})
                self.assertEqual(calls,[['updream','task','get','original']])
                self.assertEqual(reply['error']['code'],expected)
                if expected == 'PROVIDER_PENDING':
                    save.assert_not_called()
                else:
                    self.assertEqual(save.call_args.kwargs['error'],expected)
