"""Original-order recovery across lost responses, worker exits and interrupted delivery."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import direct_dispatch
import direct_generation
from shared import db, direct_execution as host
from shared.direct_archive import archive_result, restore_result
from shared.direct_media import DirectMediaAdapter, Result
from shared.direct_outputs import collect_output, CollectionError
from shared.errors import OperationError
from shared.media_reconciliation import direct_reader, reconcile
from shared.media_routes import AcceptedRequest, RouteRegistry
from shared.objects import ObjectStore
from test_direct_archive import resumed, end
from test_direct_media_adapters import adapter, fake, intents, PROMPT, SCOPE
from test_direct_outputs import generated, digest, response, URL, HOSTS
from test_direct_takes import fixture, state


class OriginalRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        job, _ = fixture(state(), 'ark-video')
        job['lease'] = 'c'*32
        args = db.decode(job['payload'])
        batch = direct_dispatch._batch(job, args)
        self.job, self.args, self.batch = job, args, batch
        self.execution = direct_dispatch._execution(job, args, batch, 's')
        route = batch.route
        self.registry = RouteRegistry(routes=(route,), adapters=(route.adapter,), limit=1,
                                      reconcilers=(direct_reader(route),))
        self.accepted = AcceptedRequest(route, self.execution.request, '123')
        self.prior = host.Attempt(False, 'accepted', host._scope(self.execution, '2'*32),
                                  self.accepted, None, False, None, submission_trace=str(uuid4()))
        self.enterContext(patch.object(DirectMediaAdapter, 'submit', side_effect=AssertionError))
        self.enterContext(patch('shared.direct_media.report'))

    async def read(self, transport, prior=None, operation='query_task', deadline=None):
        return await reconcile(self.registry, self.execution, prior or self.prior,
                               operation=operation, transport=transport,
                               deadline=deadline or end(), prompt=PROMPT)

    async def query(self, transport):
        finding = await self.read(transport)
        self.assertEqual(finding.status, 'observed')
        transport.send.assert_awaited_once()
        route, request = transport.send.await_args.args
        self.assertEqual(route, self.execution.route)
        self.assertEqual((request.method, request.path, request.body),
                         ('GET', '/contents/generations/tasks/123', None))
        self.assertEqual(finding.result.accepted, self.accepted)
        return finding.result

    async def test_unknown_acceptance_never_authorizes_new_work(self):
        transport = fake({})
        unknown = replace(self.prior, state='unknown', accepted=None)
        for operation in ('lookup_submission', 'lookup_charge'):
            finding = await self.read(transport, unknown, operation)
            self.assertEqual(finding.status, 'unsupported')
            self.assertIsNone(finding.result)
        with self.assertRaises(OperationError):
            await self.read(transport, unknown)
        transport.send.assert_not_called()

    async def test_mismatched_scope_or_original_receipt_denied_before_query(self):
        transport = fake({})
        for prior in (replace(self.prior, fresh=True), replace(self.prior, submission_trace=None),
                      replace(self.prior, scope=replace(self.prior.scope, item='other')),
                      replace(self.prior, accepted=replace(self.accepted, request_id='another'))):
            with self.assertRaises(OperationError):
                await self.read(transport, prior)
        transport.send.assert_not_called()

    async def test_expired_deadline_denies_get(self):
        transport = fake({})
        with self.assertRaises(TimeoutError):
            await self.read(transport, deadline=monotonic()-1)
        transport.send.assert_not_called()

    async def test_lost_query_and_conflicting_receipt_keep_acceptance(self):
        for error in (TimeoutError(), ConnectionError()):
            transport = fake({})
            transport.send.side_effect = error
            result = await self.query(transport)
            self.assertEqual(result.state, 'pending')
            self.assertIsNone(result.artifact)
        for body in (dict(id='123', status='running'), dict(id='123', status='unknown'),
                     dict(id='999', status='succeeded', content=dict(video_url=URL))):
            result = await self.query(fake(body))
            self.assertEqual(result.state, 'pending')
            self.assertIsNone(result.artifact)

    async def test_explicit_terminal_failure_preserves_internal_cause_only(self):
        for status in ('failed', 'expired', 'cancelled'):
            body = dict(id='123', status=status, error=dict(code='PrivateCause', message=PROMPT))
            result = await self.query(fake(body))
            self.assertEqual(result.state, 'cancelled' if status == 'cancelled' else 'failed')
            self.assertEqual(result.incident.failure().side_effect_state, 'accepted')
            self.assertIn('PrivateCause', str(result.incident.private_record()))
            self.assertNotIn('PrivateCause', str(result.incident.public()))
            self.assertNotIn(PROMPT, str(result.incident.public()))

    async def test_completed_without_valid_output_preserves_scope_and_reference(self):
        result = await self.query(fake(dict(id='123', status='succeeded', duration=8,
                                            content=dict(video_url=URL))))
        self.assertEqual(result.state, 'completed')
        attempt = self.prior.scope.attempt
        diagnostics = host._diagnostics(self.execution, dict(pk_id=attempt, state='accepted'),
                                        dict(diagnostics=db.encode({}), observed_at_us=123), result)
        cur = Mock()
        cur.fetchall.return_value = [dict(target='s', attempt_id=attempt, diagnostics=diagnostics)]
        public, private = direct_dispatch._failure(cur, self.job, self.args, self.batch, ['s'], [])
        self.assertEqual(public['code'], 'artifact_collection_failed')
        self.assertEqual(public['side_effect_state'], 'completed')
        self.assertIn('已解冻', public['message'])
        self.assertEqual(public['reference'], result.incident.reference)
        self.assertEqual(private['adapter_issue'], 'video_spec_mismatch')
        self.assertEqual(private['action'], 'recover_original_result')
        self.assertFalse(private['allow_resubmit'])
        self.assertNotIn('video_spec_mismatch', str(public))
        self.assertNotIn(URL, str(private))

    async def test_failed_diagnostic_log_does_not_skip_or_repeat_original_receipt(self):
        result = await self.query(fake(dict(id='999', status='failed', error=dict(message='foreign'))))
        self.assertEqual(result.incident.adapter_issue, 'task_identity_mismatch')
        self.assertNotIn('foreign', str(result.incident.private_record()))
        cursor = object()
        with patch('shared.telemetry.event', side_effect=OSError('sink failed')) as log, \
                patch.object(host, 'observe', return_value=self.prior) as observe, \
                patch.object(direct_generation, '_progress') as progress:
            step = await direct_generation._save(lambda: nullcontext(cursor), None, None, end(),
                                                 self.execution, self.prior, result)
        self.assertIs(step.attempt, self.prior)
        observe.assert_called_once_with(cursor, self.execution, result, result_ref=None)
        progress.assert_called_once()
        self.assertEqual([call.args[0] for call in log.call_args_list],
                         ['media.provider.error', 'media.direct.diagnostic_failed', 'media.direct.observed'])
        self.assertNotIn('sink failed', str(log.call_args_list))

    async def test_original_success_binds_only_returned_artifact(self):
        result = await self.query(fake(dict(id='123', status='succeeded', content=dict(video_url=URL))))
        self.assertEqual((result.state, result.artifact), ('succeeded', URL))
        self.assertNotIn(URL, repr(result))


class RestartDuringCollection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jpeg = generated('mjpeg', '2048x2048')

    def setUp(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET=''))
        root = Path(__file__).resolve().parents[1] / '.data' / 'tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.directory = self.root / 'collect'
        self.directory.mkdir(mode=0o700)
        self.enterContext(patch('shared.storyboard_storage.obs.event'))
        self.report = self.enterContext(patch('shared.direct_outputs.report'))
        self.download = self.enterContext(patch('shared.direct_outputs.download'))
        self.enterContext(patch.object(DirectMediaAdapter, 'submit', side_effect=AssertionError))
        self.original = Result('succeeded', artifact=URL)

    def collect(self, result, **options):
        return asyncio.run(collect_output(adapter('ark-image'), next(intents('ark-image')), result,
                                         self.directory, deadline=end(), allowed_hosts=HOSTS, **options))

    def test_connection_loss_or_timeout_preserves_failure_without_url(self):
        for reason, issue in ((TimeoutError(URL), 'timeout'), (ConnectionResetError(URL), 'network')):
            response(self.download, self.jpeg, error=reason)
            with self.assertRaises(CollectionError) as error:
                self.collect(self.original)
            self.assertEqual(error.exception.issue, issue)
            self.assertEqual(error.exception.failure.side_effect_state, 'completed')
            self.assertNotIn('signature', str(error.exception.failure.public()))
            self.assertEqual(self.report.call_args.kwargs['issue'], issue)
            self.assertNotIn('signature', repr(self.report.call_args))
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_untrusted_source_never_fetched(self):
        for source in ('file:///private', 'http://output.invalid/a', 'https://other.invalid/b'):
            with self.assertRaises(CollectionError):
                self.collect(replace(self.original, artifact=source))
        self.download.assert_not_called()

    def test_truncation_oversize_or_invalid_mime_never_published(self):
        for change in ({'Content-Length':str(len(self.jpeg)+1)}, {'Content-Length':'18000001'},
                       {'Content-Type':'text/html'}):
            response(self.download, self.jpeg).update(change)
            with self.assertRaises(CollectionError):
                self.collect(self.original)
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_restart_uses_private_receipt_and_verified_file_without_resubmit(self):
        ref = archive_result(self.store, self.root, SCOPE, self.original, deadline=end())
        response(self.download, self.jpeg, error=TimeoutError(URL))
        with self.assertRaises(CollectionError):
            self.collect(self.original)
        self.directory.rmdir()
        self.directory.mkdir(mode=0o700)
        restored = restore_result(self.store, self.root, resumed(ref), deadline=end())
        response(self.download, self.jpeg)
        output = self.collect(restored)
        self.assertEqual(output.sha256, digest(self.jpeg))
        self.assertEqual([call.args[0] for call in self.download.await_args_list], [URL, URL])
        self.download.reset_mock()
        self.assertEqual(self.collect(restored, expected_sha256=output.sha256), output)
        with self.assertRaises(CollectionError):
            self.collect(restored, expected_sha256='0'*64)
        self.download.assert_not_called()
        self.assertEqual(output.path.read_bytes(), self.jpeg)
