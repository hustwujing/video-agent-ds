"""Verify generation errors through polling, replay and public progress."""
import unittest
from unittest.mock import Mock, patch

from shared import provider, generation_progress
from shared.errors import generation_error, media_failure


class ProviderErrorContracts(unittest.TestCase):
    def test_accepted_task_is_not_a_submission_refusal(self):
        for code in sorted(provider.REJECTIONS):
            with self.subTest(code=code):
                refused = media_failure(provider.response(code), 'run_generation')
                self.assertEqual(refused.side_effect_state, 'none')
                reply = provider.response(code, 'original')
                failure = media_failure(reply, 'run_generation')
                self.assertEqual((failure.side_effect_state, failure.retryable, failure.phase),
                                 ('accepted', False, 'execution'))
                self.assertNotIn('original', failure.message)
                cur = Mock()
                cur.fetchall.return_value = [dict(media_kind='image', item_id='one', state='failed', error_code=code)]
                self.assertEqual(generation_progress.counts(cur, 'job')['image']['reasons'], [failure.message])

    def test_original_poll_and_replay(self):
        for kind in ('image', 'video', 'audio', 'music', 'text'):
            for status, code in [('cancelled', 'TASK_CANCELLED'), ('failed', 'RATE_LIMITED')]:
                with self.subTest(kind=kind, status=status), patch.object(provider, 'persist_receipt') as save:
                    row = dict(state='accepted', task_id='original', project_id=None, receipt='{}')
                    runner = Mock(return_value=dict(ok=True, data=dict(task_id='original', status=status,
                                                                      error_code='RATE_LIMITED')))
                    def poll():
                        return provider._submit_or_collect({}, 'key', kind, 'item', [], None, runner, row, None, {})
                    result = poll()
                    self.assertEqual(save.call_args.kwargs['error'], code)
                    row.update(state='failed', error_code=code)
                    self.assertEqual(poll(), result)
                    runner.assert_called_once_with(['updream', 'task', 'get', 'original'])
                    failure = media_failure(result, 'run_generation')
                    self.assertEqual((failure.side_effect_state, failure.retryable), ('accepted', False))

    def test_only_local_start_evidence_can_settle_missing_process(self):
        import sys
        from pathlib import Path
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'experiments/video-agent'), *sys.path]):
            from core import executor
        policy = {'error_handling_policy': {'switch_fallback_new_key': ['INVALID_ARGUMENT', 'RATE_LIMITED']}}
        for code in provider.REJECTIONS:
            self.assertEqual(executor._classify_error(provider.response(code, 'original')['error'], policy), 'halt')
        for reply, state in [(provider.LocalStartFailure(), 'rejected'),
                             (dict(provider.LocalStartFailure()), 'unknown'),
                             (provider.response('CLI_RECEIPT_MISSING'), 'unknown')]:
            runner = Mock(return_value=reply)
            with patch.object(provider, 'persist_receipt') as save, patch.object(provider.media, 'progress'):
                result = provider._submit_or_collect({}, 'key', 'image', 'item',
                    ['updream', 'generate', 'image', '--idempotency-key', 'placeholder', '--wait'],
                    None, runner, None, None, {})
            self.assertEqual(save.call_args.kwargs['state'], state)
            self.assertEqual(executor._classify_error(result['error'], policy), 'halt')
            runner.assert_called_once()

    def test_unrecognized_status_is_not_progress_or_completion(self):
        row = dict(task_id='original', receipt='{}', project_id=None, state='accepted')
        with patch.object(provider.media, 'progress') as progress, patch.object(provider, 'persist_receipt') as save:
            reply = dict(ok=True, data=dict(task_id='original', status='novel'))
            result = provider._submit_or_collect({}, 'key', 'image', 'item', [], None, lambda _: reply, row, None, {})
            self.assertEqual(result['error']['code'], 'PROVIDER_PENDING')
            progress.assert_called_once_with({}, 'provider_status_unavailable', item_id='item', percent=None)
            save.assert_not_called()

    def test_original_codes_stay_in_agent_receipts_and_logs_only(self):
        for raw, recorded, state in (
            ('SERVICE_UNAVAILABLE', 'TASK_SERVICE_UNAVAILABLE', 'accepted'),
            ('INTERNAL_ERROR', 'INTERNAL_ERROR', 'accepted'),
            ('UNRECOGNIZED_VENDOR_ERROR', 'UNRECOGNIZED_VENDOR_ERROR', 'unknown'),
        ):
            row = dict(state='accepted', task_id='original', receipt='{}', project_id=None)
            reply = dict(ok=True, data=dict(task_id='original', status='failed', error_code=raw,
                                            message='Private English vendor text'))
            with self.subTest(raw=raw), patch.object(provider.obs, 'event') as event, \
                    patch.object(provider, 'persist_receipt') as save:
                result = provider._submit_or_collect({}, 'key', 'image', 'item', [], None,
                                                     lambda _: reply, row, None, {})
                self.assertEqual(save.call_args.kwargs['error'], recorded)
                diagnostic = next(c.kwargs for c in event.call_args_list if c.args[0] == 'provider.wait.end')
                self.assertEqual(diagnostic['upstream_error_code'], raw)
                self.assertEqual(result['error']['code'], recorded)
                if state == 'accepted':
                    agent = generation_error(result['error'])
                    self.assertIn(raw, agent.message)
                    # Recovery copies the diagnostic into the internal attempt.
                    result['error']['message'] = agent.message
                failure = media_failure(result, 'run_generation')
                self.assertEqual((failure.retryable, failure.side_effect_state), (False, state))
                self.assertNotIn(raw, str(failure.public()))
                self.assertNotIn('Private English', str(failure.public()))
                self.assertEqual(result['error']['code'], recorded)
                cur = Mock()
                cur.fetchall.return_value = [
                    dict(media_kind='image', item_id='one', state='failed', error_code=recorded),
                ]
                reasons = generation_progress.counts(cur, 'job')['image']['reasons']
                self.assertNotIn(raw, str(reasons))
                if state == 'accepted':
                    self.assertEqual(reasons, [failure.message])
                else:
                    self.assertEqual(failure.code, 'provider_unclassified_error')

    def test_unknown_code_is_never_interpolated_from_reason_or_nested_attempt(self):
        code = 'PRIVATE_BACKEND_FAILURE'
        error = dict(code=code, message='Private English vendor text')
        for value in (
            dict(reason=code),
            dict(error=error),
            dict(design_results=[dict(status='failed', design_id='d1', error=error)]),
            dict(video_results=[dict(status='halted', shot_id='s1', attempts=[dict(error=error)])]),
        ):
            with self.subTest(value=value):
                failure = media_failure(dict(ok=False, **value), 'run_generation')
                self.assertEqual((failure.code, failure.phase, failure.retryable, failure.side_effect_state),
                                 ('provider_unclassified_error', 'provider', False, 'unknown'))
                self.assertIn('无法识别', failure.message)
                self.assertNotIn(code, str(failure.public()))
                self.assertNotIn('Private English', str(failure.public()))

    def test_download_only_publishes_verified_localized_cause(self):
        from shared.errors import artifact_download_error

        private = 'Private English vendor text https://private.invalid/file?token=secret'
        for cause, expected in (
            ('transfer_timeout', '下载超时'), ('transfer_incomplete', '文件不完整'),
            ('transfer_source_rejected', '下载请求被拒绝'), ('transfer_too_large', '超过下载大小限制'),
            (private, '文件下载或校验失败'), (dict(message=private), '文件下载或校验失败'),
        ):
            with self.subTest(cause=cause):
                internal = artifact_download_error('original', cause)
                self.assertNotIn(private, str(internal))
                if expected != '文件下载或校验失败':
                    self.assertEqual(internal['data']['cause'], cause)
                error = dict(code='DOWNLOAD_FAILED', message=private, data=dict(task_id='original', cause=cause))
                item = dict(status='download_failed', shot_id='s1', error=error, task_id='original')
                value = dict(ok=False, video_results=[dict(status='halted'), item], error=error)
                failure = media_failure(value, 'run_generation')
                self.assertEqual((failure.code, failure.phase, failure.side_effect_state, failure.retryable),
                                 ('artifact_collection_failed', 'collection', 'completed', True))
                self.assertIn(expected, failure.message)
                for marker in ('DOWNLOAD_FAILED', 'transfer_', 'original', 'Private English', 'secret'):
                    self.assertNotIn(marker, str(failure.public()))

    def test_download_without_identity_cannot_claim_completion(self):
        error = dict(code='DOWNLOAD_FAILED', data=dict(task_id='another', cause='transfer_timeout'))
        item = dict(status='download_failed', design_id='d1', task_id='original', error=error)
        failure = media_failure(dict(ok=False, design_results=[item], error=error), 'run_generation')
        self.assertEqual(failure.code, 'artifact_identity_unconfirmed')
        self.assertNotIn('下载超时', failure.message)
        missing = media_failure(dict(ok=False, error=error), 'run_generation')
        self.assertIn('下载失败', missing.message)
        for result in (failure, missing):
            self.assertEqual((result.retryable, result.side_effect_state), (False, 'unknown'))
            self.assertNotIn('DOWNLOAD_FAILED', str(result.public()))
