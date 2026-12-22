"""Offline receipt doubles only. No database, provider, storage service or credentials."""
import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import direct_dispatch as dispatch
import direct_generation as worker
from shared import db, direct_execution as host, generation_public, media_errors
from shared.direct_media import Result
from shared.direct_outputs import CollectionError
from shared.errors import OperationError
from test_direct_takes import fixture, state


def batch(count):
    plan = state()
    first = plan['design_image_stage'][0]
    plan['design_image_stage'] = [dict(first, design_id=f'd{i:02}') for i in range(count)]
    job, _ = fixture(plan)
    job['lease'] = 'c' * 32
    args = db.decode(job['payload'])
    return job, args, dispatch._batch(job, args)


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.job, self.args, self.batch = batch(10)
        self.e = self.execution(0)
        self.scope = host._scope(self.e, 1)
        self.prior = host.Attempt(False, 'completed', self.scope, None, 'original', False, None)
        self.cur = Mock(rowcount=1)
        self.first = media_errors.capture(self.scope, phase='submission', outcome='unknown',
                                          http_status=None, body={}, transport_issue='timeout').private_record()
        old = dict(first=self.first, latest=self.first, provider_reported={'succeeded': {'fields': {'quantity': 1}}})
        self.link = dict(id=99, result_ref='original', diagnostics=db.encode(old), delivery_digest=None)
        self.original = (dict(pk_id=1, state='completed'), self.link)

    def execution(self, i):
        return dispatch._execution(self.job, self.args, self.batch, self.batch.targets[i])

    def write(self, incident, prior=None):
        with patch.object(host, '_job', return_value=self.job), patch.object(host, '_original', return_value=self.original), \
                patch.object(host, '_clock'):
            host.note_collection(self.cur, self.e, prior or self.prior, incident)
        self.link['diagnostics'] = self.cur.execute.call_args.args[1][0]
        return db.decode(self.link['diagnostics'])

    def publish(self, rows):
        self.cur.fetchall.return_value = rows
        return dispatch._failure(self.cur, self.job, self.args, self.batch, self.batch.targets, [])

    def expiry(self, rows, facts):
        self.cur.fetchall.side_effect = [rows, facts]
        releases = [dict(target=self.e.target, reason='expired', evidence='deadline.1')]
        return dispatch._failure(self.cur, self.job, self.args, self.batch, [self.e.target], releases)

    def fact(self, state, *, accepted=False, late_state=None):
        return dict(pk_id=1, conversation_id=self.e.conversation_id, request_key=self.e.request,
                    item_id=self.e.target, media_kind=self.batch.domain, marker='1',
                    state=state, accepted=accepted, late_state=late_state)

    def test_expiry_keeps_only_the_applicable_original_error(self):
        pending = media_errors.capture(self.scope, phase='status', outcome='pending',
                                       http_status=None, body={}, transport_issue='timeout').private_record()
        for state, accepted, incident, effect in (
                ('unknown', False, self.first, 'unknown'),
                ('accepted', True, pending, 'accepted'),
                ('expired_unknown', True, pending, 'accepted')):
            diagnostic = dict(target=self.e.target, attempt_id=1, diagnostics=db.encode(dict(latest=incident)))
            public, private = self.expiry([diagnostic], [self.fact(state, accepted=accepted)])
            self.assertEqual((public['phase'], public['side_effect_state']), (incident['phase'], effect))
            self.assertEqual(private['reference'], incident['reference'])
            self.assertEqual(public['reference'], incident['reference'])
            self.assertIn('到期', public['message'])
            self.assertIn('解冻', public['message'])
            self.assertFalse(public['retryable'])
            self.assertNotIn('等待', public['guidance'])
        late = self.fact('expired_unknown', accepted=True, late_state='completed')
        public, _ = self.expiry([diagnostic], [late])
        self.assertNotEqual(public['reference'], pending['reference'])
        self.assertEqual(public['side_effect_state'], 'completed')
        self.assertIn('已完成', public['message'])

    def test_expiry_without_diagnostic_uses_durable_attempt_and_never_claims_a_retry(self):
        for state, effect in ((None, 'none'), ('submitting', 'unknown'), ('unknown', 'unknown'),
                              ('accepted', 'accepted'), ('completed', 'completed'), ('rejected', 'none'),
                              ('cancelled', 'accepted'), ('failed', 'accepted')):
            facts = [self.fact(state, accepted=effect == 'accepted')] if state else []
            public, private = self.expiry([], facts)
            self.assertEqual(public['side_effect_state'], effect)
            self.assertEqual(public['code'], 'direct_delivery_unavailable')
            self.assertFalse(public['retryable'])
            self.assertIsNone(private)
        foreign = dict(self.fact('accepted', accepted=True), conversation_id='x' * 32)
        with self.assertRaises(dispatch.credit_ledger.LedgerError):
            self.expiry([], [foreign])

    def mixed(self, rows, facts, *, input_error=False):
        targets = self.batch.targets[:3]
        releases = [dict(target=t, reason='expired', evidence='deadline.1') for t in targets]
        releases[0].update(reason='provider_failed', evidence='failed.1')
        if input_error:
            releases[0].update(reason='undeliverable', evidence='direct_input_parent.' + self.e.request)
        self.cur.fetchall.side_effect = [rows, facts]
        self.cur.execute.reset_mock()
        public, private = dispatch._failure(self.cur, self.job, self.args, self.batch, targets, releases)
        self.assertEqual(self.cur.execute.call_count, 2)
        query, params = self.cur.execute.call_args.args
        self.assertIn('uk_provider_request', query)
        self.assertEqual(params[-1], len(targets) + 1)
        result = generation_public.result('run_generation', dict(error=public, provider_diagnostic=private))
        self.assertEqual(result['error'], public)
        self.assertNotIn('UnknownCause', str(result))
        self.assertNotIn('untrusted_diagnostic', str(result))
        self.assertNotIn('additional', str(result))
        return public, private

    def sibling(self, index, state, **kwargs):
        e = self.execution(index)
        return dict(self.fact(state, **kwargs), item_id=e.target, request_key=e.request, pk_id=index + 1)

    def diagnostic(self, index, outcome, phase):
        scope = host._scope(self.execution(index), index + 1)
        incident = media_errors.capture(scope, phase=phase, outcome=outcome, http_status=None,
                                        body={'code': 'UnknownCause', 'message': 'private'},
                                        transport_issue='timeout' if outcome != 'failed' else None)
        row = dict(target=scope.item, attempt_id=index+1, diagnostics=db.encode(dict(latest=incident.private_record())))
        return row, incident.reference

    def test_mixed_expiry_prioritizes_original_and_keeps_terminal_cause_private(self):
        failed, first = self.diagnostic(0, 'failed', 'execution')
        for state, outcome, phase, action in (
                ('accepted', 'pending', 'status', 'query_original'),
                ('unknown', 'unknown', 'submission', 'reconcile_original')):
            other, ref = self.diagnostic(1, outcome, phase)
            facts = [self.fact('failed'), self.sibling(1, state, accepted=state == 'accepted')]
            public, private = self.mixed([failed, other], facts)
            self.assertEqual((public['reference'], public['side_effect_state'], public['phase']), (ref, state, phase))
            self.assertFalse(public['retryable'])
            self.assertIn('已解冻', public['message'])
            self.assertIn('请勿重复提交本批任务', public['message'])
            self.assertIn('核对原任务', public['guidance'])
            self.assertEqual((private['action'], private['reference']), (action, ref))
            self.assertFalse(private['allow_resubmit'])
            self.assertEqual(private['additional'][0]['reference'], first)
            self.assertEqual(private['additional'][0]['causes'][0]['code'], 'UnknownCause')

    def test_mixed_expiry_no_matching_diagnostic_still_blocks_resubmission(self):
        pending, ref = self.diagnostic(1, 'pending', 'status')
        facts = [self.sibling(1, 'expired_unknown', accepted=True)]
        for state, expected in (('submitting', 'unknown'), ('expired_unknown', 'unknown')):
            public, private = self.mixed([pending], [*facts, self.sibling(2, state)], input_error=True)
            self.assertEqual((public['code'], public['side_effect_state']), ('direct_delivery_unavailable', expected))
            self.assertIn('请勿重复提交本批任务', public['message'])
            self.assertEqual((private['target'], private['action']), (self.batch.targets[2], 'reconcile_original'))
            self.assertFalse(private['allow_resubmit'])
            self.assertEqual(private['additional'][0]['code'], 'direct_input_parent')
            self.assertEqual(private['additional'][1]['reference'], ref)
        public, private = self.mixed([], facts, input_error=True)
        self.assertEqual(public['side_effect_state'], 'accepted')
        self.assertEqual(private['action'], 'query_original')
        self.assertFalse(private['allow_resubmit'])

    def test_mixed_expiry_late_receipt_supersedes_stale_timeout(self):
        failed, original = self.diagnostic(0, 'failed', 'execution')
        pending, ref = self.diagnostic(1, 'pending', 'status')
        facts = [self.fact('failed'), self.sibling(1, 'expired_unknown', accepted=True, late_state='completed')]
        public, private = self.mixed([failed, pending], facts)
        self.assertEqual(public['reference'], original)
        self.assertEqual(private['reference'], original)
        self.assertEqual(private['additional'][0]['reference'], ref)

    def test_collection_keeps_previous_receipt_and_replay_is_idempotent(self):
        old = db.decode(self.link['diagnostics'])
        first = media_errors.collection(self.scope, 'download', 'source', 403)
        self.write(first)
        self.write(first)
        self.cur.execute.assert_called_once()
        for issue in ('format', 'spec'):
            last = media_errors.collection(self.scope, 'verify', issue, None)
            updated = self.write(last)
        self.assertEqual({key: updated[key] for key in old}, old)
        self.assertEqual(updated['collection']['count'], 3)
        self.assertEqual(updated['collection']['first']['reference'], first.reference)
        self.assertEqual(updated['collection']['latest']['reference'], last.reference)
        public, private = self.publish([dict(target=self.e.target, attempt_id=1, diagnostics=self.link['diagnostics'])])
        self.assertEqual(public['reference'], first.reference)
        self.assertEqual(public['side_effect_state'], 'completed')
        self.assertNotIn('403', public['message'])
        self.assertEqual(private['collection_operation'], 'download')
        self.assertEqual(private['http_status'], 403)
        self.assertEqual(private['collection_count'], 3)
        self.assertTrue(private['incomplete'])
        self.assertEqual({r['reference'] for r in private['additional']}, {self.first['reference'], last.reference})

    def test_replaced_delivered_foreign_or_oversize_does_not_modify_receipt(self):
        issue = media_errors.collection(self.scope, 'verify', 'format', None)
        for prior in (replace(self.prior, result_ref='other'), replace(self.prior, fresh=True),
                      replace(self.prior, scope=replace(self.scope, item='other'))):
            with self.assertRaises(OperationError):
                self.write(issue, prior)
        self.link['delivery_digest'] = 'a' * 64
        with self.assertRaises(OperationError):
            self.write(issue)
        self.link.update(delivery_digest=None, diagnostics=db.encode(dict(old='x' * 65500)))
        with self.assertRaises(ValueError):
            self.write(issue)
        self.cur.execute.assert_not_called()
        for op, reason, status in (('read', 'spec', 503), ('download', 'other', 401), ('download', 'source', True)):
            with self.assertRaises(ValueError):
                media_errors.collection(self.scope, op, reason, status)

    def test_multiple_targets_truncate_by_count_and_utf8_bytes_with_first_cause(self):
        for large in (False, True):
            rows = []
            for i, target in enumerate(self.batch.targets[:9 if not large else 7]):
                scope = host._scope(self.execution(i), i + 1)
                detail = dict(code='UnknownCause', message='字' * 470 if large else 'private')
                body = dict(output=detail, error=detail, **detail) if large else detail
                incident = media_errors.capture(scope, phase='execution', outcome='failed', http_status=200, body=body)
                rows.append(dict(target=target, attempt_id=i + 1, diagnostics=db.encode(dict(latest=incident.private_record()))))
            public, private = self.publish(rows)
            self.assertEqual(private['scope']['item'], rows[0]['target'])
            self.assertEqual(private['reference'], public['reference'])
            self.assertEqual(private['causes'][0]['code'], 'UnknownCause')
            self.assertNotIn('UnknownCause', str(public))
            self.assertTrue(private['incomplete'])
            self.assertGreater(len(private['additional']), 0)
            self.assertLess(len(private['additional']), len(rows) - 1)
            self.assertLessEqual(len(db.encode(private).encode()), 16384)
            self.assertEqual(self.cur.execute.call_args.args[1][-1], 9)
        self.assertEqual(self.cur.execute.call_count, 2)

    def test_bad_scope_omits_only_foreign_item(self):
        bad = media_errors.collection(replace(self.scope, owner='foreign'), 'verify', 'format', None)
        good = media_errors.collection(host._scope(self.execution(1), 2), 'verify', 'spec', None)
        rows = [dict(target=self.batch.targets[i], attempt_id=i+1,
                     diagnostics=db.encode(dict(collection=dict(first=item.private_record(), count=1))))
                for i, item in enumerate((bad, good))]
        with patch.object(dispatch, 'report') as reported:
            public, private = self.publish(rows)
        reported.assert_called_once()
        self.assertEqual(public['reference'], good.reference)
        self.assertNotIn('foreign', str(private))
        self.assertTrue(private['incomplete'])

    def test_unreadable_auxiliary_cause_does_not_displace_a_verified_primary(self):
        current = media_errors.capture(self.scope, phase='execution', outcome='failed', http_status=200,
                                       body={'code': 'Failure', 'message': 'sample'}).private_record()
        current['causes'][0]['reason'] = 'retained https://private.invalid/asset?secret=sample'
        diagnostics = dict(latest=current, first={'version': 999})
        with patch.object(dispatch, 'report') as reported:
            public, private = self.publish([dict(target=self.e.target, attempt_id=1, diagnostics=db.encode(diagnostics))])
        reported.assert_called_once()
        self.assertEqual(public['reference'], current['reference'])
        self.assertTrue(private['incomplete'])
        self.assertEqual(private['causes'][0]['reason_status'], 'filtered')
        self.assertNotIn('private.invalid', str(private))
        self.assertNotIn('secret=sample', str(private))

    def resume_completed(self, *, deadline=201_000_000):
        item = dict(id=7, state='frozen', deadline_us=deadline)
        self.original[0].update(task_id=None)
        self.link.update(credit_item_id=7, submission_trace='sample')
        with patch.object(host, '_job', return_value=dict(cancel_requested=None)), patch.object(host, '_approval'), \
                patch.object(host, '_hold', return_value=item), patch.object(host, '_original', return_value=self.original), \
                patch.object(host, '_clock', return_value=1_000_000):
            return host.intent(self.cur, self.e, authorize=None, recovery_only=True)

    def failure(self, operation, issue, *, commit=True):
        @contextmanager
        def tx():
            yield self.cur
            if not commit:
                raise OSError('commit failed')
            self.link['diagnostics'] = self.cur.execute.call_args.args[1][0]

        prior = self.resume_completed()
        error = CollectionError(issue)
        with patch.object(host, '_job', return_value=self.job), patch.object(host, '_original', return_value=self.original), \
                patch.object(host, '_clock', return_value=2_000_000), patch.object(host, 'monotonic_ns', return_value=7), \
                patch.object(worker, '_log'), patch.object(worker, 'report') as report:
            asyncio.run(worker._collection_failure(tx, self.e, prior, operation, error))
        self.assertEqual(report.call_count, int(not commit))
        self.assertNotIn('validation_retry', str(error.failure.public()))
        return error

    def test_repeated_verify_uses_only_committed_original_count_and_frozen_deadline(self):
        prior = self.resume_completed()
        self.assertIsNone(prior.hold_until_ns)
        self.assertIsNone(prior.lease_until_ns)
        self.assertIsNone(self.resume_completed(deadline=1_000_000).collection_deadline_us)
        self.assertIsNone(self.failure('verify', 'spec').validation_retry)
        self.assertIsNone(self.failure('verify', 'spec', commit=False).validation_retry)
        second = self.failure('verify', 'spec')
        self.assertEqual(second.validation_retry, host.CollectionRetry(self.e.target, 2, 199_000_000_007))
        meta = db.decode(self.link['diagnostics'])
        self.assertEqual(meta['collection']['count'], 2)
        self.assertEqual(meta['first']['reference'], self.first['reference'])
        self.assertEqual(meta['provider_reported']['succeeded']['fields'], {'quantity': 1})
        for op, issue in (('verify', 'format'), ('verify', 'timeout'), ('verify', 'storage'), ('download', 'network'),
                          ('download', 'format'), ('download', 'format'), ('verify', 'format')):
            self.assertIsNone(self.failure(op, issue).validation_retry)
        error = self.failure('verify', 'format')
        self.assertEqual(error.validation_retry.count, 10)
        self.assertEqual(error.issue, 'format')

    def test_last_item_rechecks_pending_and_charges_elapsed_time_without_plan_retry(self):
        target, sibling = self.batch.targets[:2]
        self.failure('verify', 'spec')
        error = self.failure('verify', 'spec')
        route = self.e.route
        runtime = SimpleNamespace(routes={route.ref:route}, resources=lambda *a, **k:{})
        base = dispatch.value('MEDIA_RETRY_SECONDS')
        cap = (dispatch.value('PRIORITY_ACTIVE_CACHE_SECONDS') - 1) // 2
        cases = (([target], 7, min(2 * base, cap)), ([target, sibling], 7, base), ([sibling], 7, base),
                 ([target], 198_900_000_007, 1), ([target], 199_000_000_007, 0))
        for pending, now, expected in cases:
            items = [dict(target=t, state='frozen' if t in pending else 'settled') for t in self.batch.targets]
            with patch.object(dispatch, '_start', return_value=(self.args, self.batch, target)), \
                    patch.object(dispatch, 'advance_original', side_effect=error) as advance, \
                    patch.object(dispatch.db, 'tx', return_value=nullcontext(self.cur)), \
                    patch.object(dispatch.media, 'owned', return_value=self.job), \
                    patch.object(dispatch, '_rows', return_value=items), patch.object(dispatch, 'report'), \
                    patch.object(dispatch.time, 'monotonic_ns', return_value=now), \
                    patch.object(dispatch.media, 'pause_owned') as pause:
                asyncio.run(dispatch._step(self.job, runtime))
            advance.assert_awaited_once()
            pause.assert_called_once_with(self.cur, self.job, expected, 'await_provider')

    def test_validation_backoff_is_bounded_and_parallel_turns_keep_earliest_wakeup(self):
        target, sibling = self.batch.targets[:2]
        retry = host.CollectionRetry(target, 10**6, 199_000_000_007)
        config = dict(MEDIA_RETRY_SECONDS=6, PRIORITY_ACTIVE_CACHE_SECONDS=120)
        with patch.object(dispatch, 'value', side_effect=config.__getitem__), \
                patch.object(dispatch.time, 'monotonic_ns', return_value=7):
            counts = (2, 3, 4, 5, 34, 10**6)
            delays = [dispatch._retry_seconds(replace(retry, count=n), target, [target]) for n in counts]
            self.assertEqual(delays, [12, 24, 48, 59, 59, 59])
            config.update(MEDIA_RETRY_SECONDS=3, PRIORITY_ACTIVE_CACHE_SECONDS=45)
            self.assertEqual(dispatch._retry_seconds(retry, target, [target]), 22)
            self.assertEqual(dispatch._retry_seconds(replace(retry, until_ns=8_999_999_999), target, [target]), 8)
        for peer, delay in ((0, 0), (replace(retry, target=sibling), dispatch.value('MEDIA_RETRY_SECONDS'))):
            with patch.object(dispatch, '_start', return_value=(self.args, self.batch, (target, sibling))), \
                    patch.object(dispatch, '_one', side_effect=[retry, peer]), patch.object(dispatch, '_select') as select:
                asyncio.run(dispatch._step(self.job, None))
            select.assert_called_once_with(self.job, self.args, self.batch, after=target, delay=delay)

    def test_original_output_collection_error_survives_diagnostic_write_failure(self):
        error = CollectionError('format')
        async def fail(*args, before_verify, **kwargs):
            before_verify()
            raise error

        compiled = SimpleNamespace(intent=None)
        plan = SimpleNamespace(compile=lambda: compiled)
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(worker, '_prepare', return_value=(compiled, worker.Step(self.prior, None))), \
                patch.object(worker.direct_archive, 'async_restore_result', return_value=Result('succeeded', artifact=b'x')), \
                patch.object(worker, 'collect_output', side_effect=fail), patch.object(worker, '_progress'), \
                patch.object(worker, '_log'), patch.object(worker, 'report') as report, \
                patch.object(host, 'note_collection', side_effect=db.LeaseLost) as note, \
                self.assertRaises(CollectionError) as raised:
            asyncio.run(worker.advance(self.e, plan, authority=None, registry=None, transport=None, store=None,
                                       root=Path(folder), deadline=monotonic()+15, allowed_hosts=None,
                                       finalize=None, transaction=nullcontext))
        self.assertIs(raised.exception, error)
        note.assert_called_once()
        self.assertEqual(note.call_args.args[-1].collection_operation, 'verify')
        report.assert_called_once()

    def test_archive_failure_retains_completed_evidence_usage_and_first_cause(self):
        result = Result('succeeded', artifact='https://private.invalid/?signature=opaque', usage=(('token', 4),))
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, '_observe') as observe, \
                patch.object(worker, '_log'), patch.object(worker.direct_archive, 'async_archive_result',
                side_effect=TimeoutError('private message')), self.assertRaises(TimeoutError):
            asyncio.run(worker._save(nullcontext, None, Path(folder), monotonic()+10, self.e, self.prior, result))
        observe.assert_called_once()
        saved, ref = observe.call_args.args[-2:]
        self.assertEqual((saved.state, saved.artifact, saved.usage, ref), ('completed', None, result.usage, None))
        self.assertEqual(saved.incident.collection_operation, 'receipt_archive')
        self.assertEqual(saved.incident.collection_issue, 'timeout')
        self.assertIn('超时', saved.incident.public()['message'])
        row = dict(pk_id=1, state='submitting')
        self.link['diagnostics'] = host._diagnostics(self.e, row, self.link, saved)
        meta = db.decode(host._diagnostics(self.e, row, self.link, saved))
        self.assertEqual(meta['collection']['count'], 1)
        self.assertEqual(meta['latest'], db.decode(db.encode(self.first)))
        self.assertNotIn('private', str(meta))
        self.assertEqual(meta['collection']['first'], db.decode(db.encode(saved.incident.private_record())))

    def test_missing_sync_original_requires_fenced_recheck(self):
        finalize = Mock()
        row = dict(pk_id=1, state='completed', task_id=None)
        prior = replace(self.prior, result_ref=None)
        with patch.object(host, '_job') as own, patch.object(host, '_original', return_value=(row, self.link)), \
                patch.object(host, 'settle') as settle:
            with self.assertRaises(OperationError):
                worker._missing_original(nullcontext, self.e, prior, finalize)
            settle.assert_not_called()
            self.link['result_ref'] = None
            own.side_effect = db.LeaseLost
            with self.assertRaises(db.LeaseLost):
                worker._missing_original(nullcontext, self.e, prior, finalize)
            settle.assert_not_called()
            own.side_effect = None
            done = worker._missing_original(nullcontext, self.e, prior, finalize)
            self.assertIs(done.receipt, settle.return_value)
            self.assertEqual(settle.call_args.kwargs, dict(evidence='missing.' + self.e.request, undeliverable=True))
            finalize.assert_called_once_with(None, self.e, done.receipt, None)

    def test_invalid_latest_cannot_hide_completed_original(self):
        row = dict(pk_id=1, state='completed', task_id=None)
        link = dict(self.link, diagnostics=db.encode(dict(latest={'version':99})), submission_trace='opaque')
        with patch('shared.error_diagnostics.report') as log:
            prior = host._resume(self.e, {'cancel_requested':None}, (row, link))
        log.assert_called_once()
        self.assertEqual((prior.state, prior.result_ref, prior.incident), ('completed', 'original', None))
        self.assertFalse(prior.fresh)

    def test_failure_rotates_item_under_original_lease_only(self):
        route = self.e.route
        runtime = SimpleNamespace(routes={route.ref:route}, resources=lambda *a, **k:{})
        selected = self.args, self.batch, self.e.target
        for error in (CollectionError('timeout'), ConnectionResetError(), db.LeaseLost()):
            with patch.object(dispatch, '_start', return_value=selected), patch.object(dispatch, '_select') as select, \
                    patch.object(dispatch, 'report') as report, patch.object(dispatch, 'advance_original', side_effect=error):
                if isinstance(error, db.LeaseLost):
                    with self.assertRaises(db.LeaseLost):
                        asyncio.run(dispatch._step(self.job, runtime))
                    select.assert_not_called()
                    report.assert_not_called()
                else:
                    asyncio.run(dispatch._step(self.job, runtime))
                    report.assert_called_once()
                    select.assert_called_once_with(self.job, self.args, self.batch, after=self.e.target,
                                                   delay=dispatch.value('MEDIA_RETRY_SECONDS'))

    def test_uncertain_receipt_write_preserves_original_observation_without_claiming_commit(self):
        with patch.object(host, 'observe', side_effect=OSError('secret')), patch.object(worker, 'report') as report, \
                patch.object(worker, '_progress') as progress, self.assertRaises(OSError):
            worker._observe(nullcontext, self.e, self.prior, Result('succeeded', artifact='private-url'), 'original')
        report.assert_called_once()
        self.assertEqual(report.call_args.args, ('media.direct.receipt_unconfirmed',))
        self.assertEqual(report.call_args.kwargs['state'], 'succeeded')
        self.assertNotIn('secret', str(report.call_args))
        self.assertNotIn('private-url', str(report.call_args))
        progress.assert_not_called()
