"""Verify direct generation errors through polling, replay and public progress."""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from shared import direct_execution, generation_progress, generation_public
from shared.direct_batch import compile_batch
from shared.errors import media_failure
from shared.media_routes import AcceptedRequest
from test_direct_media_adapters import PROMPT, URL, adapter, fake, intents
from test_direct_story import build, state


class DirectProviderErrors(unittest.IsolatedAsyncioTestCase):
    async def test_accepted_task_is_not_a_submission_refusal(self):
        for name, status, raw in (('ark-video', 400, 'InvalidParameter'), ('ark-image', 400, 'InvalidParameter'),
                                  ('openai-image', 400, 'invalid_value'), ('openai-image', 429, 'RateLimitReached')):
            with self.subTest(name=name, raw=raw):
                api = adapter(name)
                transport = fake(dict(error=dict(code=raw)), status)
                refused = await api.submit(next(intents(name)), transport)
                transport.send.assert_awaited_once()
                self.assertEqual(refused.state, 'rejected')
                self.assertEqual(refused.incident.failure().side_effect_state, 'none')
                self.assertFalse(refused.incident.private_record()['allow_resubmit'])
                reader = adapter('ark-video')
                accepted = AcceptedRequest(reader.route, reader.scope.request, 'original')
                failed = await reader.query(accepted, fake(dict(id='original', status='failed',
                                                                error=dict(code=raw))), prompt=PROMPT)
                failure = failed.incident.failure()
                self.assertEqual((failed.state, failure.side_effect_state, failure.retryable, failure.phase),
                                 ('failed', 'accepted', False, 'execution'))
                self.assertNotIn('original', failure.message)

    async def test_only_matching_original_terminal_status_survives_replay(self):
        batch = compile_batch(build(state(), 'ark-video').plans)
        execution = batch.execution('s', approval_id='1'*32, job_id='2'*32, order_key='order', lease='3'*32)
        api = replace(adapter('ark-video'), scope=direct_execution._scope(execution, 7))
        original = AcceptedRequest(api.route, execution.request, 'original')
        for status in ('failed', 'cancelled'):
            with self.subTest(status=status):
                transport = fake(dict(id='original', status=status, error=dict(code='RateLimitReached')))
                result = await api.query(original, transport, prompt=PROMPT)
                row = dict(pk_id=7, task_id='original', state='accepted')
                link = dict(diagnostics=None, result_ref=None, submission_trace=str(uuid4()))
                link['diagnostics'] = direct_execution._diagnostics(execution, row, link, result)
                row['state'], row['task_id'] = direct_execution._merge(row, execution, result)
                replay = direct_execution._resume(execution, dict(cancel_requested=None), (row, link))
                self.assertEqual((replay.state, replay.accepted, replay.fresh), (status, original, False))
                self.assertEqual(replay.incident, result.incident)
                self.assertEqual(replay.incident.failure().side_effect_state, 'accepted')
                self.assertFalse(replay.incident.failure().retryable)
                transport.send.assert_awaited_once()
                request = transport.send.await_args.args[1]
                self.assertEqual((request.method, request.path), ('GET', '/contents/generations/tasks/original'))

    async def test_missing_receipts_and_conflicting_refusals_never_authorize_resubmit(self):
        api = adapter('ark-video')
        intent = next(intents('ark-video'))
        for failure in (TimeoutError(), ConnectionResetError(), None, dict(id='possible', error=dict(code='InvalidParameter'))):
            transport = fake(failure if isinstance(failure, dict) else {}, 400)
            with self.subTest(failure=type(failure)), patch('shared.direct_media.report') as diagnostic:
                if isinstance(failure, OSError):
                    transport.send.side_effect = failure
                result = await api.submit(intent, transport)
                transport.send.assert_awaited_once()
                self.assertEqual(result.state, 'unknown')
                self.assertFalse(result.incident.private_record()['allow_resubmit'])
                self.assertEqual(result.incident.failure().side_effect_state, 'unknown')
                if isinstance(failure, OSError):
                    diagnostic.assert_called_once()
                    self.assertEqual(result.incident.transport_issue,
                                     'timeout' if isinstance(failure, TimeoutError) else 'transport_failed')

    async def test_unrecognized_status_is_not_progress_or_completion(self):
        api = adapter('ark-video')
        original = AcceptedRequest(api.route, api.scope.request, 'original')
        transport = fake(dict(id='original', status='novel', content=dict(video_url=URL)))
        result = await api.query(original, transport, prompt=PROMPT)
        transport.send.assert_awaited_once()
        self.assertEqual((result.state, result.issue, result.artifact), ('pending', 'unknown_status', None))
        self.assertEqual(result.accepted, original)
        self.assertEqual(result.incident.private_record()['action'], 'query_original')
        self.assertEqual(result.incident.failure().code, 'provider_task_pending')

    async def test_original_codes_stay_in_agent_receipts_and_logs_only(self):
        api = adapter('happywan')
        original = AcceptedRequest(api.route, api.scope.request, 'original')
        for raw, code in (('RateLimitReached', 'provider_rate_limited'),
                          ('InvalidParameter', 'provider_task_input_invalid'),
                          ('UNRECOGNIZED_VENDOR_ERROR', 'provider_unclassified_error')):
            body = dict(output=dict(task_id='original', task_status='FAILED', code=raw,
                                    message=f'Private English vendor text {PROMPT} {URL}'))
            with self.subTest(raw=raw), patch('shared.telemetry.event') as event:
                result = await api.query(original, fake(body), prompt=PROMPT)
                incident = result.incident
                incident.log()
                agent = incident.for_agent(api.scope)
                private = agent['untrusted_diagnostic']
                self.assertEqual(event.call_args.kwargs['diagnostic'], private)
                self.assertEqual(private['causes'][0]['code'], raw)
                self.assertIn('Private English', private['causes'][0]['reason'])
                self.assertNotIn(PROMPT, str(private))
                self.assertNotIn('output.invalid', str(private))
                with self.assertRaises(PermissionError):
                    incident.for_agent(replace(api.scope, owner='other'))
                public = generation_public.result('run_generation', agent)
                self.assertEqual(public['error'], incident.public())
                failure = public['error']
                self.assertEqual((failure['code'], failure['side_effect_state'], failure['retryable']),
                                 (code, 'accepted', False))
                self.assertTrue(failure['guidance'])
                cur = Mock()
                cur.fetchall.return_value = [dict(media_kind='video', item_id='one', state='failed', error_code=code)]
                counts = generation_progress.counts(cur, 'job')['video']
                self.assertEqual(counts['failed'], 1)
                self.assertEqual(counts['reasons'],[failure['message']])
                for marker in (raw, 'Private English', 'original', 'untrusted_diagnostic'):
                    self.assertNotIn(marker, str((public, counts)))


class ProviderErrorContracts(unittest.TestCase):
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
