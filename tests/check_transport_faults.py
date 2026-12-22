"""One controlled fault per isolated SQL order. No real supplier or BOSS credentials."""
import asyncio
from contextlib import contextmanager
import json
import multiprocessing
import os
import re
import signal
import ssl
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from time import monotonic
import unittest
from unittest.mock import patch

from provider_outcome_evidence import DirectOutcomes, ROOT, provider_evidence, tx
import check_credit_ledger
from check_direct_execution import expire, takeover
from check_direct_generation import finalize
import check_direct_network as network
import check_generation_input_history as inputs
import direct_dispatch
from direct_generation import advance_original
from shared import db, direct_archive, direct_inputs, direct_media_http as http, telemetry
from shared.direct_outputs import CollectionError
from shared.errors import OperationError
from shared.objects import ObjectStore
from test_direct_outputs import generated, digest, response


_ORIGIN = 'https://probe.invalid'
_PATH = '/owned?ticket=synthetic'
_URL = _ORIGIN + _PATH
_TASK = 'owned-task'
_READY = dict(id=_TASK, status='succeeded', content=dict(video_url=_URL))
_ACTION = 'direct_generation.advance_original'


def observed(calls, *, polls=0, submits=1):
    return provider_evidence(calls=calls, submits=submits, polls=polls, operations=[_ACTION] * calls)


class _Wire(network._Endpoint):
    """One response. Record lengths and header presence, never the raw authorization."""
    def do_POST(self):
        self.serve()

    def do_GET(self):
        self.serve()

    def serve(self):
        self.connection.settimeout(3)
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 <= length <= 2_000_000:
            return
        fixture = self.server
        data = self.rfile.read(min(length, 16) if fixture.mode == 'upload' else length)
        fixture.posts.append((self.command, self.path, len(data), length, 'Authorization' in self.headers))
        if fixture.mode == 'upload':
            self.close_connection = True
            return
        if fixture.mode == 'timeout':
            fixture.release.wait(5)
            return
        self.send_response(fixture.status)
        self.send_header('Content-Type', fixture.mime)
        if fixture.status == 307:
            self.send_header('Location', _ORIGIN + '/unexpected')
        self.send_header('Content-Length', str(fixture.declared))
        if fixture.mode == 'conflict':
            self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
        if fixture.content:
            self.wfile.write(fixture.content)


def classify(error):
    if isinstance(error, OperationError):
        failure = error.failure
        code, phase, effect = failure.code, failure.phase, failure.side_effect_state
    elif isinstance(error, db.LeaseLost):
        code, phase, effect = 'lease_lost', 'ownership', 'completed'
    elif isinstance(error, InterruptedError):
        code, phase, effect = 'publication_interrupted', 'publication', 'completed'
    else:
        raise error
    return dict(error_code=code, error_phase=phase, side_effect_state=effect,
                reason='controlled_transport_fault', data=dict(result_count=0))


def identify_error(record):
    """Give native transport events a bounded code derived from the observed signal."""
    row = json.loads(record.getMessage())
    if row.get('event') == 'media.transport_failed' and row.get('error_type'):
        row.setdefault('error_code', 'transport_timeout' if row['error_type'] == 'TimeoutError' else 'transport_failed')
    elif (row.get('event') == 'media.collection_failed' and row.get('issue') == 'source'
          and type(row.get('http_status')) is int and row['http_status'] >= 400):
        row.setdefault('error_code', 'artifact_source_http')
    else:
        return True
    record.msg = telemetry.packed(row)
    return True


def publish_worker(database, e, root, snapshot, raw, channel, scope):
    """Child cannot submit. Signal the parent inside the uncommitted transaction."""
    if (multiprocessing.parent_process() is None or root.parent.parent != ROOT / '.data'
            or not re.fullmatch(r'xiaobai_claim_check_credits_[a-f0-9]{16}', database)
            or os.getenv('XIAOBAI_BOS_BUCKET')):
        raise RuntimeError('expected disposable database and files')
    check_credit_ledger.DATABASE = database
    store = ObjectStore()
    store.local = root.parent / 'objects'

    def barrier(cur, execution, receipt, ref, content_type):
        finalize(cur, execution, receipt, ref)
        cur.execute("SELECT state FROM credit_order_items WHERE owner_id=%s AND order_key=%s AND target=%s",
                    (e.owner_id, e.order_key, e.target))
        channel.send((execution.request, ref['sha256'], cur.fetchone()['state'], receipt.can_publish))
        # Deliberately die inside this process's transaction. No lock-holding wait.
        os.kill(os.getpid(), signal.SIGKILL)

    with telemetry.bind(**scope), patch.object(db, 'tx', tx), patch('shared.direct_outputs.download') as download:
        response(download, raw)
        asyncio.run(advance_original(e, snapshot, authority=None, registry=None, transport=None,
                                     store=store, root=root, deadline=monotonic()+20, transaction=tx,
                                     allowed_hosts=frozenset({'probe.invalid'}), finalize=barrier))
    raise AssertionError('unexpected return from publication')


class TransportFaults(DirectOutcomes):
    setUpClass = classmethod(network.Loss.setUpClass.__func__)
    edit = inputs.GenerationInputHistory.edit

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(db, 'tx', tx))
        self.enterContext(patch.object(direct_inputs, 'DATA', self.root))
        self.download = self.enterContext(patch('shared.direct_outputs.download', side_effect=AssertionError))
        self.enterContext(patch.object(http, '_TLS', ssl.create_default_context(cafile=str(type(self).root / 'cert.pem'))))
        self.enterContext(patch.object(http, '_address', return_value='127.0.0.1'))
        self.enterContext(patch.object(http, '_HTTPS_PORT', 0))
        telemetry.log.addFilter(identify_error)
        self.addCleanup(telemetry.log.removeFilter, identify_error)
        schema = (ROOT / 'shared/schema.sql').read_text()
        with tx() as cur:
            cur.execute(next(s for s in schema.split(';') if 'CREATE TABLE IF NOT EXISTS assets (' in s))

    @contextmanager
    def wire(self, content=b'', *, mode='', status=200, declared=None, mime='application/json'):
        with network.endpoint(_Wire, self.tls) as server, patch.object(http, '_HTTPS_PORT', server.server_port):
            server.mode, server.content, server.mime, server.status = mode, content, mime, status
            server.declared = len(content) if declared is None else declared
            yield server

    def advance(self, e, body=None, *, phase='submission', wire=None, publish=finalize):
        snapshot = self.snapshot(e)
        guard = self.transport(e, {} if wire else body, 200)
        if wire:
            # Existing guard independently reads the committed SQL identity, verifies the
            # exact outbound request and counts submissions. Only TLS supplies the reply.
            class Checked:
                async def send(self, route, request):
                    await guard.send(route, request)
                    seconds = 1.5 if wire.mode == 'timeout' else 6
                    return await http.HTTPS(route, _ORIGIN, 'fixture', monotonic()+seconds).send(route, request)
            transport = Checked()
        else:
            transport = guard
        return self.call(_ACTION, e, lambda: asyncio.run(advance_original(
            e, snapshot, authority=lambda cur, original: (self.choice, e.approved.quote),
            registry=self.registry, transport=transport, store=self.store, root=self.root,
            deadline=monotonic()+20, allowed_hosts=frozenset({'probe.invalid'}), transaction=tx,
            finalize=publish)), phase=phase, failure=classify)

    def original_credit(self, e, state):
        with tx() as cur:
            cur.execute('SELECT state FROM credit_order_items WHERE owner_id=%s AND order_key=%s AND target=%s',
                        (e.owner_id, e.order_key, e.target))
            self.assertEqual(cur.fetchone()['state'], state)
            cur.execute("SELECT kind FROM credit_transactions WHERE owner_id=%s AND kind IN ('settle','release') LIMIT 2",
                        (e.owner_id,))
            self.assertEqual([row['kind'] for row in cur.fetchall()],
                             {'settled':['settle'], 'released':['release'], 'frozen':[]}[state])

    def replace_worker(self, e):
        with tx() as cur:
            new = takeover(cur, e)
        self.assertNotEqual(e.lease, new.lease)
        return new

    def expire(self, e):
        with tx() as cur:
            expire(cur, e)
        self.assertEqual(self.advance(e).receipt.reason, 'expired')
        self.original_credit(e, 'released')

    def check_input(self, code, fault, *, permanent=False):
        e = self.edit()
        with fault:
            if permanent:
                self.assertEqual(self.advance(e, phase='input_validation').receipt.reason, 'undeliverable')
            else:
                with self.assertRaises(OperationError) as raised:
                    self.advance(e, phase='input_validation')
                self.assertEqual(raised.exception.failure.code, code)
        self.assertFalse(list(self.root.glob('direct-input-*')))
        self.original_credit(e, 'released' if permanent else 'frozen')
        with tx() as cur:
            cur.execute("SELECT 1 FROM provider_attempts WHERE job_id=%s LIMIT 1", (e.job_id,))
            self.assertIsNone(cur.fetchone())
            if permanent:
                cur.execute("SELECT evidence FROM credit_transactions WHERE owner_id=%s AND order_key=%s "
                            "AND target=%s AND kind='release' LIMIT 1", (e.owner_id, e.order_key, e.target))
                self.assertEqual(cur.fetchone()['evidence'], code + '.' + e.request)

    @observed(1, submits=0)
    def test_input_fetch_timeout_no_intent(self):
        self.check_input('direct_input_timeout', patch.object(direct_inputs, '_fetch_input', side_effect=TimeoutError))

    @observed(1, submits=0)
    def test_input_disconnect_no_intent(self):
        async def disconnect(store, ref, path, end):
            path.write_bytes(b'partial')
            raise ConnectionResetError()
        self.check_input('direct_input_read', patch.object(direct_inputs, '_fetch_input', disconnect))

    @observed(1, submits=0)
    def test_input_pool_exhausted_no_intent(self):
        self.check_input('direct_input_busy', patch.object(direct_inputs, '_SLOTS', BoundedSemaphore(0)))

    @observed(1, submits=0)
    def test_input_digest_changed_release(self):
        async def corrupt(store, ref, path, end):
            path.write_bytes(b'x' * ref['size'])
        self.check_input('direct_input_changed', patch.object(direct_inputs, '_fetch_input', corrupt), permanent=True)

    @observed(1, submits=0)
    def test_input_short_read_release(self):
        async def truncate(store, ref, path, end):
            path.write_bytes(b'x')
        self.check_input('direct_input_size', patch.object(direct_inputs, '_fetch_input', truncate), permanent=True)

    def unconfirmed(self, issue, content=b'', **fault):
        e = self.edit() if fault.get('mode') == 'upload' else self.fixture()
        with self.wire(content, **fault) as server:
            self.assertEqual(self.advance(e, wire=server).attempt.state, 'unknown')
        self.assertEqual(len(server.posts), 1)
        method, path, seen, declared, credential = server.posts[0]
        self.assertEqual((method, credential), ('POST', True))
        self.assertGreater(seen, 0)
        if server.mode == 'upload':
            self.assertLess(seen, declared)
            self.assertIn('image', self.sent[e.job_id,e.request][1])
        else:
            self.assertEqual(seen, declared)
        original = self.read(e)
        diagnosis = original['diagnostics']['first']
        self.assertEqual(diagnosis['adapter_issue'] or diagnosis['transport_issue'], issue)
        self.assertIsNone(original['task_id'])
        self.original_credit(e, 'frozen')
        new = self.replace_worker(e)
        self.assertEqual(self.advance(new).reconciliation, 'unsupported')
        self.expire(new)

    @observed(3)
    def test_image_reference_upload_interrupted(self):
        self.unconfirmed('transport_failed', mode='upload')

    @observed(3)
    def test_submit_truncated_body(self):
        self.unconfirmed('transport_failed', b'{"id":', declared=90)

    @observed(3)
    def test_submit_conflicting_framing(self):
        self.unconfirmed('transport_failed', mode='conflict')

    @observed(3)
    def test_submit_body_above_limit(self):
        self.unconfirmed('transport_failed', declared=1_000_001)

    @observed(3)
    def test_submit_duplicate_json_identity(self):
        self.unconfirmed('invalid_response_body', b'{"id":"one","id":"two"}')

    @observed(3)
    def test_submit_invalid_utf8(self):
        self.unconfirmed('invalid_response_body', b'{"id":"\xff"}')

    @observed(3)
    def test_submit_empty_response(self):
        self.unconfirmed('invalid_response_body')

    @observed(3)
    def test_submit_no_task_identity(self):
        self.unconfirmed('missing_task_identity', b'{"status":"running"}')

    def status(self, issue, content=b'', **fault):
        e = self.fixture()
        self.assertEqual(self.advance(e, dict(id=_TASK)).attempt.state, 'accepted')
        with self.wire(content, **fault) as server:
            self.assertEqual(self.advance(e, phase='status', wire=server).attempt.state, 'accepted')
        self.assertEqual(server.posts, [('GET', '/contents/generations/tasks/' + _TASK, 0, 0, True)])
        row = self.read(e)
        self.assertEqual((row['task_id'], row['credit']), (_TASK, 'frozen'))
        detail = row['diagnostics']['latest']
        self.assertEqual(detail['adapter_issue'] or detail['transport_issue'], issue)
        self.assertNotIn('foreign sample', str(detail))
        if issue == 'conflicting_identity':
            self.assertEqual(detail['causes'], [])
            self.assertNotIn('other-task', str(detail))
        new = self.replace_worker(e)
        self.assertEqual(self.advance(new, _READY, phase='status').attempt.state, 'completed')
        self.assertEqual(self.read(new)['task_id'], _TASK)
        self.original_credit(new, 'frozen')

    @observed(3, polls=2)
    def test_task_query_timeout(self):
        self.status('timeout', mode='timeout')

    @observed(3, polls=2)
    def test_task_query_truncated(self):
        self.status('transport_failed', b'{"id":', declared=50)

    @observed(3, polls=2)
    def test_task_query_invalid_json(self):
        self.status('invalid_response_body', b'{"id":')

    @observed(3, polls=2)
    def test_task_query_foreign_identity(self):
        self.status('task_identity_mismatch', b'{"id":"foreign","status":"failed","error":{"message":"foreign sample"}}')

    @observed(3, polls=2)
    def test_task_query_nested_foreign_identity(self):
        self.status('conflicting_identity', json.dumps(dict(id=_TASK, status='failed', error=dict(
            code='ForeignTask', message='foreign sample', data=dict(task_id='other-task')))).encode())

    @observed(3, polls=2)
    def test_task_query_unrecognized_state(self):
        self.status('unknown_status', b'{"id":"owned-task","status":"unexpected"}')

    @observed(3, polls=2)
    def test_task_query_conflicting_terminal(self):
        self.status('conflicting_terminal', json.dumps(dict(_READY, status='failed')).encode())

    def image_body(self, e):
        return dict(data=[dict(url=_URL, size=self.original(e).intent.resolution, output_format='jpeg')])

    def ready(self, video=False):
        e = self.fixture('ark-video' if video else 'ark-image')
        if video:
            self.advance(e, dict(id=_TASK))
            attempt = self.advance(e, _READY, phase='status').attempt
        else:
            attempt = self.advance(e, self.image_body(e)).attempt
        self.assertEqual(attempt.state, 'completed')
        self.assertTrue(attempt.result_ref)
        self.original_credit(e, 'frozen')
        self.output = generated('mp4', '864x496', frames=96) if video else generated('mjpeg', '2048x2048')
        self.mime = 'video/mp4' if video else 'image/jpeg'
        return e

    def recover(self, e):
        response(self.download, self.output, self.mime)
        new = self.replace_worker(e)
        self.assertTrue(self.advance(new).receipt.can_publish)
        self.assertEqual(self.download.await_args.args[0], _URL)
        self.original_credit(new, 'settled')
        with tx() as cur:
            cur.execute("SELECT result FROM media_jobs WHERE id=%s", (e.job_id,))
            ref = db.decode(cur.fetchone()['result'])['ref']
            self.assertEqual(ref, dict(sha256=digest(self.output), size=len(self.output)))
            cur.execute("SELECT delivery_digest FROM direct_execution_bindings WHERE job_id=%s AND target=%s",
                        (e.job_id, e.target))
            self.assertEqual(cur.fetchone()['delivery_digest'], ref['sha256'])
        self.assertEqual((self.store.local/self.store.key(ref)).read_bytes(), self.output)
        self.assertFalse(list(self.root.glob('direct-collect-*')))

    def rejected_download(self, issue, content=b'', *, operation='download', video=False, repeat=False, **fault):
        e = self.ready(video)
        if callable(content):
            content = content()
        fault.setdefault('mime', self.mime)
        with self.wire(content, **fault) as server:
            async def download(url, deadline, **options):
                if server.mode == 'timeout':
                    deadline = min(deadline, monotonic()+1.5)
                return await http.download(url, deadline, **options)

            self.download.side_effect = download
            with self.assertRaises(CollectionError) as error:
                self.advance(e, phase='collection')
            self.assertEqual(error.exception.issue, issue)
            self.assertIsNone(error.exception.validation_retry)
            if repeat:
                self.original_credit(e, 'frozen')
                initial = self.read(e)
                self.assertEqual(initial['state'], 'completed')
                self.assertEqual(initial['diagnostics']['collection']['count'], 1)
                e = self.replace_worker(e)
                with self.assertRaises(CollectionError) as again:
                    self.advance(e, phase='collection')
                self.assertEqual(again.exception.issue, issue)
                retry = again.exception.validation_retry
                self.assertEqual((retry.target, retry.count), (e.target, 2))
                with tx() as cur:
                    args = dict(_direct_order=e.order_key, shot_ids=[e.target])
                    items = direct_dispatch._rows(cur, dict(owner_id=e.owner_id), args)
                pending = [i['target'] for i in items if i['state'] == 'frozen']
                self.assertEqual(pending, [e.target])
                self.assertEqual(direct_dispatch._retry_seconds(retry, e.target, pending), 12)
        self.assertEqual(server.posts, [('GET', _PATH, 0, 0, False)] * (2 if repeat else 1))
        self.original_credit(e, 'frozen')
        row = self.read(e)
        first = row['diagnostics']['collection']['first']
        self.assertEqual((first['collection_issue'], first['collection_operation']), (issue, operation))
        self.assertEqual(first['http_status'], server.status if server.status != 200 else None)
        self.assertEqual(row['state'], 'completed')
        if repeat:
            self.assertTrue(initial['result_ref'])
            self.assertEqual(row['result_ref'], initial['result_ref'])
            self.assertEqual(first, initial['diagnostics']['collection']['first'])
            self.assertEqual(row['diagnostics']['collection']['count'], 2)
            latest = row['diagnostics']['collection']['latest']
            self.assertEqual((latest['collection_issue'], latest['collection_operation']), (issue, operation))
            self.assertNotEqual(first['reference'], latest['reference'])
        self.assertNotIn(_PATH, str(row['diagnostics']))
        self.assertFalse(list(self.root.glob('direct-collect-*')))
        self.recover(e)
        self.assertEqual(self.read(e)['diagnostics']['collection']['first'], first)
        self.assertEqual(self.download.await_count, 3 if repeat else 2)

    @observed(3)
    def test_download_untrusted_redirect(self):
        self.rejected_download('source', status=307)

    @observed(3)
    def test_download_expired_ticket(self):
        self.rejected_download('source', status=403)

    @observed(3)
    def test_download_socket_timeout(self):
        self.rejected_download('timeout', mode='timeout')

    @observed(3)
    def test_download_premature_eof(self):
        self.rejected_download('network', b'partial', declared=123)

    @observed(3)
    def test_download_declared_oversize(self):
        self.rejected_download('too_large', declared=18_000_001)

    @observed(3)
    def test_download_wrong_mime(self):
        self.rejected_download('format', mime='text/html')

    @observed(3)
    def test_verify_bad_image_container(self):
        self.rejected_download('format', b'not an image', operation='verify')

    @observed(3)
    def test_verify_wrong_image_dimensions(self):
        self.rejected_download('spec', lambda: generated('mjpeg', '960x960'), operation='verify')

    @observed(5, polls=1)
    def test_verify_short_video(self):
        with patch.dict(os.environ, XIAOBAI_MEDIA_RETRY_SECONDS='6', XIAOBAI_PRIORITY_ACTIVE_CACHE_SECONDS='120'):
            self.rejected_download('spec', lambda: generated('mp4','864x496',frames=48),
                                   operation='verify', video=True, repeat=True)

    @observed(4, polls=1)
    def test_verify_unexpected_audio_track(self):
        self.rejected_download('spec', lambda: generated('mp4','864x496',frames=96,audio=True),
                               operation='verify', video=True)

    @contextmanager
    def archive_fault(self, target, fail, *, original=None):
        """Inject at the BOSS call site, without an object endpoint or any credentials."""
        operations = []
        async def transfer(store, method, ref, path, deadline):
            self.assertIs(store, self.store)
            self.assertGreater(deadline, monotonic())
            operations.append(method)
            if len(operations) < target:
                if method == 'GET':
                    self.assertEqual(digest(original), ref['sha256'])
                    path.write_bytes(original)
                else:
                    self.assertEqual(digest(path.read_bytes()), ref['sha256'])
                return
            self.assertEqual(len(operations), target)
            if fail == 'corrupt':
                self.assertEqual(method, 'GET')
                path.write_bytes(b'x' * ref['size'])
            elif fail == 'timeout':
                raise TimeoutError()
            else:
                raise ConnectionResetError()

        with patch.object(self.store, 'bucket', 'isolated'), patch.dict(os.environ, XIAOBAI_BOS_BUCKET='isolated'), \
                patch.object(direct_archive, 'transfer', transfer):
            yield operations

    def assert_archive_cause(self, e, operation, fail):
        row = self.read(e)
        self.assertEqual(row['state'], 'completed')
        failure = row['diagnostics']['collection']
        self.assertEqual(failure['count'], 1)
        self.assertEqual(failure['first']['collection_operation'], operation)
        self.assertEqual(failure['first']['collection_issue'],
                         {'timeout':'timeout','disconnect':'network','corrupt':'digest'}[fail])

    def receipt_fault(self, target, fail):
        e = self.fixture('ark-image')
        with self.archive_fault(target, fail) as operations:
            with self.assertRaises(OperationError) as failed:
                self.advance(e, self.image_body(e), phase='collection')
        self.assertEqual(failed.exception.failure.code, 'artifact_collection_failed')
        self.assertEqual(operations, ['PUT', 'GET'][:target])
        self.assert_archive_cause(e, 'receipt_archive', fail)
        self.original_credit(e, 'frozen')
        new = self.replace_worker(e)
        done = self.advance(new)
        self.assertIsNone(done.attempt.result_ref)
        self.assertEqual(done.receipt.reason, 'undeliverable')
        self.assertFalse(self.advance(new).receipt.posted)
        self.download.assert_not_awaited()
        self.original_credit(new, 'released')
        self.assertFalse(list(self.root.glob('direct-receipt-*')))

    @observed(3)
    def test_boss_receipt_put_interrupted(self):
        self.receipt_fault(1, 'disconnect')

    @observed(3)
    def test_boss_receipt_readback_timeout(self):
        self.receipt_fault(2, 'timeout')

    @observed(3)
    def test_boss_receipt_readback_hash_mismatch(self):
        self.receipt_fault(2, 'corrupt')

    @observed(4, polls=2)
    def test_boss_async_receipt_recovered_by_original_query(self):
        e = self.fixture('ark-video')
        self.assertEqual(self.advance(e, dict(id=_TASK)).attempt.state, 'accepted')
        with self.archive_fault(1, 'disconnect') as operations:
            with self.assertRaises(OperationError) as failed:
                self.advance(e, _READY, phase='collection')
        self.assertEqual(failed.exception.failure.code, 'artifact_collection_failed')
        self.assertEqual(operations, ['PUT'])
        self.assert_archive_cause(e, 'receipt_archive', 'disconnect')
        self.original_credit(e, 'frozen')
        new = self.replace_worker(e)
        original = self.advance(new, _READY, phase='status').attempt
        self.assertTrue(original.result_ref)
        self.assertEqual(original.accepted.provider_task_id, _TASK)
        self.output = generated('mp4', '864x496', frames=96)
        self.mime = 'video/mp4'
        self.recover(new)
        self.assert_archive_cause(new, 'receipt_archive', 'disconnect')
        self.assertEqual(self.download.await_count, 1)

    def output_fault(self, target, fail):
        e = self.ready()
        response(self.download, self.output, self.mime)
        with tx() as cur:
            cur.execute('SELECT result_ref FROM direct_execution_bindings WHERE job_id=%s AND target=%s',
                        (e.job_id, e.target))
            version, sha, size = cur.fetchone()['result_ref'].split('.')
            self.assertEqual(version,'v1')
        original = (self.store.local/self.store.key(dict(sha256=sha, size=int(size)))).read_bytes()
        with self.archive_fault(target, fail, original=original) as operations:
            with self.assertRaises(OperationError) as failed:
                self.advance(e, phase='collection')
        self.assertEqual(failed.exception.failure.code, 'artifact_collection_failed')
        self.assertEqual(operations, ['GET', 'PUT', 'GET'][:target])
        self.assertEqual(self.download.await_count, int(target > 1))
        self.assert_archive_cause(e, 'receipt_restore' if target == 1 else 'output_archive', fail)
        self.original_credit(e, 'frozen')
        self.recover(e)

    @observed(3)
    def test_boss_restore_interrupted(self):
        self.output_fault(1, 'disconnect')

    @observed(3)
    def test_boss_restore_corrupt(self):
        self.output_fault(1, 'corrupt')

    @observed(3)
    def test_boss_output_put_interrupted(self):
        self.output_fault(2, 'disconnect')

    @observed(3)
    def test_boss_output_readback_timeout(self):
        self.output_fault(3, 'timeout')

    @observed(3)
    def test_boss_output_readback_mismatch(self):
        self.output_fault(3, 'corrupt')

    @observed(3)
    def test_publication_rollback_after_asset_write(self):
        e = self.ready()
        response(self.download, self.output)
        def interrupt(cur, execution, receipt, ref, content_type):
            self.assertTrue(receipt.can_publish)
            finalize(cur, execution, receipt, ref)
            cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)',
                        (db.ident(),e.conversation_id,'owned.jpg',content_type,db.encode(ref)))
            raise InterruptedError()

        with self.assertRaises(InterruptedError):
            self.advance(e, phase='publication', publish=interrupt)
        with tx() as cur:
            cur.execute('SELECT 1 FROM assets WHERE conversation_id=%s LIMIT 1', (e.conversation_id,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT result FROM media_jobs WHERE id=%s', (e.job_id,))
            self.assertIsNone(cur.fetchone()['result'])
        self.original_credit(e, 'frozen')
        self.recover(e)

    @observed(3)
    def test_publication_lease_lost_after_verified_upload(self):
        e = self.ready()
        response(self.download, self.output)
        original = direct_archive.async_archive_output
        async def transfer(*args, **kwargs):
            ref = await original(*args, **kwargs)
            self.assertEqual(ref['sha256'], digest(self.output))
            await asyncio.to_thread(self.replace_worker, e)
            return ref
        with patch.object(direct_archive, 'async_archive_output', transfer), self.assertRaises(db.LeaseLost):
            self.advance(e, phase='ownership')
        self.original_credit(e, 'frozen')
        self.recover(e)

    @observed(2)
    def test_cancellation_after_download_preserves_delivery(self):
        e = self.ready()
        response(self.download, self.output)
        download = self.download.side_effect
        def cancel():
            with tx() as cur:
                cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (e.job_id,))
                self.assertEqual(cur.rowcount, 1)
        async def transfer(*args, **kwargs):
            await download(*args, **kwargs)
            await asyncio.to_thread(cancel)
        self.download.side_effect = transfer
        self.assertTrue(self.advance(e).receipt.can_publish)
        self.download.assert_awaited_once()
        self.original_credit(e, 'settled')

    @provider_evidence(calls=3, submits=1, operations=[_ACTION, 'direct.kill_publishing_worker', _ACTION])
    def test_publication_sigkill_before_commit(self):
        e = self.ready()

        def crash():
            ctx = multiprocessing.get_context('spawn')
            reader, writer = ctx.Pipe(duplex=False)
            with reader, writer, TemporaryDirectory(dir=self.root, prefix='owned-worker-') as scratch:
                child = ctx.Process(target=publish_worker, args=(
                    check_credit_ledger.DATABASE, e, Path(scratch), self.snapshot(e), self.output,
                    writer, telemetry.context.get()))
                child.start()
                try:
                    writer.close()
                    self.assertTrue(reader.poll(22))
                    self.assertEqual(reader.recv(), (e.request, digest(self.output), 'settled', True))
                    child.join(5)
                    self.assertEqual(child.exitcode, -signal.SIGKILL)
                    return child.exitcode
                finally:
                    if child.is_alive():
                        child.kill()
                        child.join(5)
                    child.close()

        with telemetry.bind(job_id=e.job_id, request_key=e.request):
            self.trace.call('direct.kill_publishing_worker', crash, lambda code: dict(
                result_category='uncommitted_worker_terminated', matched_count=int(code == -signal.SIGKILL)),
                injection_point=self._testMethodName)
        with tx() as cur:
            cur.execute("SELECT result FROM media_jobs WHERE id=%s FOR UPDATE", (e.job_id,))
            self.assertIsNone(cur.fetchone()['result'])
            cur.execute("SELECT delivery_digest FROM direct_execution_bindings WHERE job_id=%s AND target=%s",
                        (e.job_id, e.target))
            self.assertIsNone(cur.fetchone()['delivery_digest'])
        self.original_credit(e, 'frozen')
        self.recover(e)


if __name__ == '__main__':
    unittest.main()
