"""Verify generation errors through polling, replay and public progress."""
import unittest
from unittest.mock import Mock, patch

from shared import provider, generation_progress
from shared.errors import media_failure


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
