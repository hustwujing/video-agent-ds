"""Exercise the actual Worker completion boundary without external effects."""
from contextlib import ExitStack, nullcontext
import importlib.util
import http.client
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from shared import sandbox_issues
from shared.errors import media_failure

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'edit-worker'))
spec = importlib.util.spec_from_file_location('failure_semantics_worker', ROOT / 'edit-worker/main.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
sys.path.insert(0, str(ROOT / 'sandbox-runtime'))
import model_transport


class SandboxFailureSemantics(unittest.TestCase):
    def test_interrupted_response_reports_only_verified_cause_and_preserves_unknown(self):
        import agent_job
        diagnostic = dict(code='model_outcome_unknown', transport_stage='response_read',
                          transport_error_type='IncompleteRead', response_bytes=4289, http_status=200)
        for cause, expected in [('model_response_timeout', '超时'), (None, '中途断开'),
                                ('private-value', '中途断开'), (OSError('private-value'), '中途断开')]:
            with patch.object(agent_job.model_requests, 'unknown_cause', side_effect=[cause]) as probe:
                issue = agent_job.terminal_issue(diagnostic, 'job', 'execution')
                probe.assert_called_once_with('job', 'execution')
            failure = media_failure(dict(ok=False, failure_reason=issue), 'agent_edit')
            self.assertIn(expected, failure.message)
            self.assertNotIn('private-value', str(failure))
            self.assertIn('重复计费', failure.guidance)
            self.assertFalse(failure.retryable)
            self.assertEqual((failure.code, failure.phase, failure.side_effect_state),
                             ('model_outcome_unknown', 'model', 'unknown'))
        with patch.object(agent_job.model_requests, 'unknown_cause') as probe:
            agent_job.terminal_issue(dict(code='model_throttled'), 'job', 'execution')
            probe.assert_not_called()
        local = sandbox_issues.public(dict(diagnostic, transport_error_type='TimeoutError'))
        self.assertIn('超时', local['message'])
        self.assertNotIn('超时', sandbox_issues.public(dict(diagnostic, transport_stage='client_write'))['message'])

    def test_worker_preserves_public_failure_at_completion(self):
        for code, effect, retryable in (
            ('model_outcome_unknown', 'unknown', False),
            ('model_request_duplicate', 'completed', False),
            ('model_preconnect_failed', 'none', True),
            ('model_capacity', 'none', True),
            ('script_syntax_error', 'none', False),
        ):
            with self.subTest(code=code), ExitStack() as stack:
                reason = sandbox_issues.public({'code': code})
                job = {'id': 'j'*32, 'conversation_id': 'c'*32, 'lease': 'l'*32,
                       'kind': 'agent_edit', 'phase': 'executing', 'draft_workspace': {},
                       'payload': {}, 'run_id': None, 'cancel_requested': None}
                store = Mock(); store.snapshot.return_value = {}
                cursor = Mock(); cursor.fetchone.return_value = {'workspace': {}}
                stack.enter_context(patch.object(worker, 'heartbeat', return_value=nullcontext(lambda: None)))
                stack.enter_context(patch('shared.library_paths.pinned_task', return_value=nullcontext()))
                stack.enter_context(patch.object(worker.db, 'tx', return_value=nullcontext(cursor)))
                stack.enter_context(patch.object(worker.media, 'owned', return_value=job))
                stack.enter_context(patch.object(worker.media, 'progress'))
                stack.enter_context(patch.object(worker, 'ObjectStore', return_value=store))
                process = stack.enter_context(patch.object(worker, 'process', return_value={
                    'ok': False, 'status': 'failed', 'failure_reason': reason}))
                finish = stack.enter_context(patch.object(worker.media, 'finish', return_value='failed'))
                worker.execute_pinned_job(job)
                process.assert_called_once(); finish.assert_called_once()
                result = finish.call_args.kwargs['result']['error']
                self.assertEqual((result['code'], result['phase'], result['side_effect_state'], result['retryable']),
                                 (code, reason['phase'], effect, retryable))
                self.assertTrue(finish.call_args.kwargs['failed'])

    def test_publication_cannot_replace_failure_or_finish_stale_revision(self):
        for mode in ('unknown', 'blocked', 'limit', 'stale', 'lost', 'malformed', 'empty', 'archive', 'retry'):
            with self.subTest(mode=mode), ExitStack() as stack:
                job = dict(id='a'*32, conversation_id='b'*32, lease='c'*32, kind='agent_edit',
                           phase='executing', draft_workspace={}, payload={}, run_id=None,
                           cancel_requested=None, collection_retries=0, sandbox_retries=0)
                store = Mock()
                store.snapshot.side_effect = ValueError('Workspace snapshot file limit exceeded')
                value = dict(ok=True, revision=3, artifacts=[])
                if mode in ('unknown','blocked','stale'):
                    reason = sandbox_issues.public({'code':'model_outcome_unknown'})
                    value.update(ok=False, failure_reason=reason, task_status='blocked', missing_inputs=['source'])
                if mode == 'lost':
                    store.snapshot.side_effect = worker.db.LeaseLost()
                if mode in ('archive','retry'):
                    store.snapshot.side_effect = worker.OperationError(worker.Failure(
                        'storage_write_failed','文件归档失败','storage_write',retryable=True))
                    if mode == 'archive':
                        job['collection_retries'] = worker.configured('MEDIA_COLLECTION_RETRIES')
                if mode in ('malformed','empty'):
                    value = None if mode == 'malformed' else {}
                    store.snapshot.side_effect = None
                    store.snapshot.return_value = {}
                cursor = Mock()
                cursor.fetchone.return_value = {'workspace':{}}
                stack.enter_context(patch.object(worker,'heartbeat',return_value=nullcontext(lambda:None)))
                stack.enter_context(patch('shared.library_paths.pinned_task',return_value=nullcontext()))
                stack.enter_context(patch.object(worker.db,'tx',return_value=nullcontext(cursor)))
                stack.enter_context(patch.object(worker.media,'owned',return_value=job))
                stack.enter_context(patch.object(worker.media,'progress'))
                stack.enter_context(patch.object(worker,'ObjectStore',return_value=store))
                process=stack.enter_context(patch.object(worker,'process',return_value=value))
                finish=stack.enter_context(patch.object(worker.media,'finish',
                    return_value='revision_pending' if mode=='stale' else 'failed'))
                pause=stack.enter_context(patch.object(worker.media,'pause'))
                worker.execute_pinned_job(job)
                process.assert_called_once()
                if mode=='retry':
                    finish.assert_not_called()
                    pause.assert_called_once()
                    self.assertTrue(pause.call_args.kwargs['collection_retry'])
                    continue
                if mode=='lost':
                    finish.assert_not_called()
                    continue
                finish.assert_called_once()
                result = finish.call_args.kwargs['result']
                if mode in ('malformed','empty'):
                    self.assertEqual(result['code'],'invalid_media_result')
                    continue
                self.assertEqual(finish.call_args.kwargs['revision'],3)
                if mode=='stale':
                    pause.assert_called_once_with(job,0)
                    continue
                pause.assert_not_called()
                if mode=='archive':
                    self.assertEqual(result['code'],'storage_write_failed')
                    self.assertFalse(result['error']['retryable'])
                    self.assertEqual(result['error']['side_effect_state'],'completed')
                elif mode=='limit':
                    self.assertEqual(result['code'],'media_snapshot_limit')
                    self.assertEqual(result['error']['side_effect_state'],'completed')
                else:
                    self.assertEqual(result['code'],'model_outcome_unknown')
                    self.assertEqual(result['error']['side_effect_state'],'unknown')
                    self.assertEqual(result['publication_error']['code'],'media_snapshot_limit')
                    self.assertEqual(result['missing_inputs'],['source'])

    def test_guidance_and_success_are_preserved(self):
        reason = {'code': 'model_outcome_unknown', 'message': '原结果待核查', 'phase': 'model',
                  'guidance': '核查原请求，不重新调用', 'side_effect_state': 'unknown', 'retryable': False}
        failure = media_failure({'ok': False, 'failure_reason': reason}, 'agent_edit')
        self.assertEqual(failure.guidance, reason['guidance'])
        self.assertIsNone(media_failure({'ok': True, 'status': 'completed'}, 'agent_edit'))

    def test_bridge_retains_first_transport_diagnostic_and_blocks_resubmit(self):
        for stage in ('response_headers', 'response_read', 'client_write'):
            with self.subTest(stage=stage):
                issues = []
                upstream = Mock(status=200, headers={'Content-Type': 'text/event-stream'})
                connection = Mock(); connection.getresponse.return_value = upstream
                if stage == 'response_headers':
                    connection.getresponse.side_effect = http.client.RemoteDisconnected('private-canary')
                elif stage == 'response_read':
                    upstream.read1.side_effect = [b': ping\n\n', http.client.IncompleteRead(b'private-canary')]
                else:
                    upstream.read1.side_effect = [b': ping\n\n', b'']
                bridge = model_transport.server('http://private-gateway', 'claude', 'scoped', issues.append)
                thread = Thread(target=bridge.serve_forever, daemon=True); thread.start()
                client = build_opener(ProxyHandler({}))
                request = Request(f'http://127.0.0.1:{bridge.server_port}/v1/messages', data=b'{}')
                try:
                    with patch.object(model_transport, 'HTTPConnection', return_value=connection):
                        # Inject a write failure only for the model response body.
                        with ExitStack() as stack:
                            if stage == 'client_write':
                                import socketserver
                                original = socketserver._SocketWriter.write
                                def write(writer, data):
                                    if data == b': ping\n\n':raise BrokenPipeError('private-canary')
                                    return original(writer, data)
                                stack.enter_context(patch.object(socketserver._SocketWriter, 'write', write))
                            try:
                                with client.open(request, timeout=3) as response:response.read(1024)
                            except HTTPError as error:
                                self.assertEqual(error.code, 400); error.close()
                        with self.assertRaises(HTTPError) as blocked:client.open(request, timeout=3)
                        self.assertEqual(blocked.exception.code, 400); blocked.exception.close()
                    self.assertEqual(connection.request.call_count, 1)
                    self.assertGreaterEqual(len(issues), 2)
                    self.assertEqual(issues[-1], issues[0])
                    evidence = sandbox_issues.diagnostic(issues[-1])
                    self.assertEqual(evidence['transport_stage'], stage)
                    self.assertTrue(evidence['request_sent'])
                    self.assertNotIn('private-canary', str(evidence))
                    if stage != 'response_headers':self.assertEqual(evidence['http_status'], 200)
                    self.assertEqual(sandbox_issues.public(evidence)['side_effect_state'], 'unknown')
                finally:
                    bridge.shutdown(); bridge.server_close(); thread.join(timeout=3)

    def test_transport_diagnostic_has_fixed_fields_and_bounds(self):
        self.assertEqual(sandbox_issues.diagnostic({'transport_stage': [], 'transport_error_type': {}}), {})
        self.assertEqual(sandbox_issues.diagnostic({'transport_stage': 'private-canary',
            'transport_error_type': 'private-canary', 'request_sent': 'yes',
            'response_bytes': 1024**3+1, 'http_status': 600, 'url': 'private-canary'}), {})


if __name__ == '__main__':
    unittest.main()
