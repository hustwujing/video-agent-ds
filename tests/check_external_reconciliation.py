"""Disposable MySQL, actual direct reconciliation readers and controlled HTTP.

Historical selector names remain stable. The service no longer uses a CLI,
operator profiles, guessed task IDs or a separate remote polling lease.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import subprocess
import sys
from threading import Barrier
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

import check_provider_deletion as fixtures
import check_direct_generation as fixture
from check_direct_execution import ROOT, expire, host, isolated_schema, prepare, takeover, tx
from check_direct_occupancy import attempt, due
from check_media_reconciliation import register
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, direct_order, maintenance, external_reconciliation as recovery
from shared.direct_media import Result
from shared.errors import OperationError
from shared.media_reconciliation import Submission, direct_reader, reconcile
from shared.media_routes import AcceptedRequest, Reconciler
from test_direct_media_adapters import PROMPT, adapter, fake, intents


class ExternalReconciliation(unittest.TestCase):
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def setUp(self):
        if 'offline_migration' in self._testMethodName:
            fixtures.ProviderDeletion.setUp(self)
            return
        self.enterContext(isolated_schema())
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
        self.route = replace(adapter('ark-video').route, account_scope=uuid4().hex)
        if 'lost_submission_receipt' in self._testMethodName:
            policy = replace(self.route.reconciliation, supports_submission_lookup=True, evidence_id='synthetic')
            self.route = replace(self.route, reconciliation=policy)
        plan = fixture.Plan(owner_id=uuid4().hex, conversation_id=uuid4().hex, run_id='run1', target='one',
                            revision=1, route=self.route, selection_revision=3, intent=next(intents('ark-video')),
                            ttl_seconds=120, policy=fixture.CreditPolicy(unit_weight=75, reference_weight=0, minimum=0))
        with tx() as cur:
            self.e = fixture.bind(cur, plan)
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, dict(job_id=self.e.job_id)))
        self.gets = []
        self.first = self.trace.call('direct.intent', self.reserve,
                                     lambda r: dict(result_category=r.state, result_count=int(r.fresh)))
        self.assertTrue(self.first.fresh)
        self.task = AcceptedRequest(self.route, self.e.request, self.e.job_id)
        self.addCleanup(self.review)

    def reserve(self):
        with tx() as cur:
            return prepare(cur, self.e)

    def review(self):
        def routing():
            self.assertEqual(self.trace.calls[0]['name'], 'direct.intent')
            for request in self.gets:
                self.assertEqual((request.method, request.body), ('GET', None))
                self.assertEqual(request.path, '/contents/generations/tasks/' + self.task.provider_task_id)
            return dict(matched_count=len(self.gets))

        def identity():
            with tx() as cur:
                row = attempt(cur, self.e)
                self.assertEqual(row['request_key'], self.first.scope.request)
                self.assertIn(row['task_id'], (None, '', self.task.provider_task_id))
                self.assertIsNotNone(row['unconfirmed_until'])
            return dict(result_count=int(bool(row['task_id'])))

        def unique():
            with tx() as cur:
                cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 2', (self.e.job_id,))
                rows = cur.fetchall()
                self.assertEqual(list(rows), [dict(request_key=self.e.request)])
            return dict(submit_count=len(rows))

        self.trace.assertion('dedicated_tools_first', routing)
        self.trace.assertion('original_identity_preserved', identity)
        self.trace.assertion('no_duplicate_side_effects', unique)

    def observe(self, result):
        with tx() as cur:
            return host.observe(cur, self.e, result)

    def accept(self):
        return self.observe(Result('accepted', accepted=self.task))

    def query(self, body, status=200):
        prior = self.accept()
        transport = fake(body, status)
        original = register(self.route, direct_reader(self.route))
        found = self.trace.call('direct.query', lambda: asyncio.run(reconcile(
            original, self.e, prior, operation='query_task',prompt=PROMPT, transport=transport, deadline=monotonic()+3)),
            lambda item: dict(result_category=item.result.state, result_count=transport.send.await_count))
        transport.send.assert_awaited_once()
        self.gets.append(transport.send.await_args.args[1])
        self.assertEqual(found.result.accepted, self.task)
        self.observe(found.result)
        return found.result

    def row(self):
        with tx() as cur:
            return attempt(cur, self.e)

    def release(self):
        with tx() as cur:
            due(cur, self.e)
            self.assertEqual([r['job_id'] for r in host.expire_occupancy(cur)[1]], [self.e.job_id])
            self.assertFalse(host.expire_occupancy(cur)[1])
        self.assertEqual(self.row()['state'], 'expired_unknown')

    def test_foreign_cancel_cannot_override_unknown_deadline(self):
        self.assertEqual(self.query(dict(id='foreign', status='cancelled')).state, 'pending')
        self.release()
        self.assertNotEqual(self.row()['error_code'], 'TASK_CANCELLED')

    def test_lookup_distinguishes_missing_status_and_identity_from_conflict(self):
        issues = set()
        for data in (dict(status='failed'), dict(id='foreign', status='failed'),
                     dict(id=self.e.job_id), dict(id=self.e.job_id, status='novel')):
            result = self.query(data)
            self.assertEqual(result.state, 'pending')
            issues.add(result.issue)
        self.assertGreaterEqual(len(issues), 2)
        self.assertEqual(self.row()['state'], 'accepted')

    def test_reconciliation_preserves_terminal_code_for_every_resource(self):
        for name in ('ark-video','happywan'):
            client = adapter(name)
            accepted = AcceptedRequest(client.route, client.scope.request, '123')
            cause = dict(code='InvalidParameter', message='invalid parameter')
            body = dict(id='123',status='failed',error=cause) if name == 'ark-video' else dict(
                output=dict(task_id='123',task_status='FAILED',**cause))
            result = asyncio.run(client.query(accepted, fake(body), prompt=PROMPT))
            self.assertEqual(result.state, 'failed')
            self.assertEqual(result.incident.causes[0].code, cause['code'])
        self.assertEqual(self.query(dict(id=self.e.job_id, status='failed', error=cause)).state, 'failed')
        self.assertEqual(self.row()['state'], 'failed')

    def test_installed_cli_systemd_environment_without_home_reconciles_original_task(self):
        with patch.dict(os.environ):
            os.environ.pop('HOME', None)
            self.assertEqual(self.query(dict(id=self.e.job_id, status='running')).state, 'pending')
        self.assertEqual(self.row()['task_id'], self.e.job_id)

    def test_installed_cli_terminal_string_error_is_logged_without_changing_outcome(self):
        result = self.query(dict(id=self.e.job_id, status='failed', error='video failed'))
        self.assertEqual(self.row()['state'], result.state)
        self.assertEqual(result.state, 'failed')
        self.assertTrue(result.incident.reference)

    def test_installed_cli_worker_poll_preserves_bounded_string_error_diagnostics(self):
        result = self.query(dict(id=self.e.job_id,status='failed',error=dict(code='InvalidParameter',message='x'*50000)))
        self.assertLess(len(json.dumps(result.incident.private_record())), 32768)
        self.assertEqual(self.row()['state'], 'failed')

    def test_query_error_string_cannot_prove_original_terminal_or_rejection(self):
        result = self.query(dict(error='not accepted'), 503)
        self.assertIsNotNone(result.incident)
        self.assertEqual(self.row()['state'], 'accepted')

    def test_wrong_nested_terminal_cannot_close_original(self):
        result = self.query(dict(id='other',status='failed',error=dict(code='InvalidParameter')))
        self.assertEqual(result.state, 'pending')
        self.assertNotIn('InvalidParameter', str(result.incident.private_record()))
        self.assertEqual(self.row()['state'], 'accepted')

    def test_query_ignores_inherited_operator_cli_configuration(self):
        with patch.dict(os.environ, HOME='/nonexistent', HTTP_PROXY='http://127.0.0.1:1'):
            self.assertEqual(self.query(dict(id=self.e.job_id,status='running')).issue, None)
        self.assertEqual(self.gets[0].method, 'GET')

    def test_query_refusal_is_diagnostic_not_original_submission_rejection(self):
        result = self.query(dict(error=dict(code='InvalidParameter')),400)
        self.assertEqual(result.state, 'pending')
        self.assertIsNotNone(result.incident)
        self.assertEqual(self.row()['state'], 'accepted')

    def test_concurrent_query_process_homes_are_private_and_removed(self):
        prior = self.accept()
        registry = register(self.route, direct_reader(self.route))
        transports = [fake(dict(id=self.e.job_id,status='running')) for _ in range(4)]

        async def run():
            return await asyncio.gather(*(reconcile(registry,self.e,prior,operation='query_task',prompt=PROMPT,
                transport=t,deadline=monotonic()+3) for t in transports))

        with patch.object(subprocess, 'Popen', side_effect=AssertionError):
            results = asyncio.run(run())
        self.assertEqual([r.result.accepted for r in results], [self.task]*4)
        for t in transports:
            t.send.assert_awaited_once()
            self.gets.append(t.send.await_args.args[1])

    def test_lost_submission_receipt_queries_original_identity_and_releases_terminal(self):
        prior = self.observe(Result('unknown'))

        async def lookup(original, **kwargs):
            self.assertEqual(original.submission_trace, self.first.submission_trace)
            return Submission(original, self.e.job_id)

        reader = Reconciler(route=self.route, lookup_submission=lookup, query_task=direct_reader(
            adapter('ark-video').route).query_task)
        result = asyncio.run(reconcile(register(self.route,reader),self.e,prior,
            operation='lookup_submission', transport=None, deadline=monotonic()+3))
        self.assertEqual(self.observe(result.result).accepted, self.task)
        self.observe(Result('completed', accepted=self.task))
        self.assertEqual(self.row()['state'], 'completed')

    def test_unqueryable_request_expires_and_late_receipts_never_reopen_or_resubmit(self):
        prior = self.observe(Result('unknown'))
        finding = asyncio.run(reconcile(register(self.route,direct_reader(self.route)),self.e,prior,
            operation='lookup_submission',transport=None,deadline=monotonic()+2))
        self.assertEqual(finding.status, 'unsupported')
        self.release()
        self.accept()
        self.assertFalse(self.reserve().fresh)
        self.assertEqual(self.row()['state'], 'expired_unknown')

    def test_404_or_wrong_identity_does_not_prove_rejection_before_deadline(self):
        for status in (404,200):
            self.assertEqual(self.query(dict(id='other',status='failed'),status).state, 'pending')
            self.assertEqual(self.row()['state'], 'accepted')
            with tx() as cur:
                self.assertFalse(host.expire_occupancy(cur)[1])

    def test_confirmed_running_retains_capacity_and_refreshes_unconfirmed_deadline(self):
        self.accept()
        with tx() as cur:
            due(cur, self.e)
        before = self.row()['unconfirmed_until']
        self.query(dict(id=self.e.job_id,status='running'))
        self.assertGreater(self.row()['unconfirmed_until'], before)

    def test_two_workers_claim_once_and_expired_claim_cannot_overwrite_new_receipt(self):
        barrier = Barrier(2, timeout=5)
        with tx() as cur:
            due(cur,self.e)

        def claim(_):
            barrier.wait()
            with tx() as cur:
                return host.expire_occupancy(cur)[1]

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(map(len,pool.map(claim,range(2)))), 1)
        self.accept()
        self.observe(Result('completed', accepted=self.task))
        with self.assertRaises(OperationError):
            self.observe(Result('failed', accepted=self.task))
        self.assertEqual(db.decode(self.row()['receipt'])['late_reconciliation']['status'], 'completed')

    def test_resource_policies_and_scope_identity_are_independent(self):
        with patch.dict(os.environ, XIAOBAI_PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS='61',
                        XIAOBAI_PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS='99'):
            self.assertEqual((recovery.release_seconds('image'),recovery.release_seconds('video')),(61,99))
        self.assertNotEqual(host.request_key(self.e.job_id,'other'), self.e.request)
        with self.assertRaises(OperationError):
            self.observe(Result('accepted',accepted=replace(self.task,route=replace(self.route,account_scope='other'))))

    def test_video_default_one_hour_is_persisted_and_expiry_never_releases_early(self):
        self.assertEqual(recovery.release_seconds('video'), 3600)
        with tx() as cur:
            cur.execute('SELECT TIMESTAMPDIFF(SECOND,created_at,unconfirmed_until) AS ttl FROM provider_attempts WHERE job_id=%s',
                        (self.e.job_id,))
            self.assertIn(cur.fetchone()['ttl'], (3599,3600))
            self.assertFalse(host.expire_occupancy(cur)[1])
        self.release()

    def test_process_exit_recovers_original_claim_without_submission(self):
        with tx() as cur:
            recovered = takeover(cur, self.e)
        with tx() as cur:
            replay = prepare(cur,recovered)
            self.assertFalse(replay.fresh)
            self.assertEqual(replay.submission_trace,self.first.submission_trace)
        with self.assertRaises(db.LeaseLost):
            self.reserve()

    def test_late_lookup_after_release_adds_evidence_without_reoccupying(self):
        self.accept()
        self.release()
        self.observe(Result('completed', accepted=self.task))
        row = self.row()
        self.assertEqual(row['state'],'expired_unknown')
        self.assertEqual(db.decode(row['receipt'])['late_reconciliation']['status'],'completed')
        with tx() as cur:
            expire(cur,self.e)
            self.assertTrue(host.settle(cur,self.e,evidence='expired').posted)
            self.assertEqual(direct_order.audit_item(cur,self.e.owner_id,'order','one')['credits']['net_units'],0)

    def test_lookup_process_heartbeat_and_output_are_bounded(self):
        prior = self.accept()
        started = monotonic()
        transport = fake({})
        with self.assertRaises(TimeoutError):
            asyncio.run(reconcile(register(self.route,direct_reader(self.route)),self.e,prior,
                operation='query_task',prompt=PROMPT,transport=transport,deadline=started-1))
        transport.send.assert_not_awaited()
        self.assertEqual(self.query(dict(id=self.e.job_id,status='running',large='x'*1000001)).state,'pending')
        self.assertIsNotNone(self.reserve().incident)

    def test_review_queue_is_bounded_and_preserves_archived_original_identities(self):
        self.release()
        with tx() as cur:
            cur.execute('UPDATE provider_attempts SET is_deleted=1 WHERE job_id=%s',(self.e.job_id,))
            rows = host.pending_costs(cur,self.route.account_scope,limit=1)
            self.assertEqual([row['submission_trace'] for row in rows],[self.first.submission_trace])
            self.assertFalse(host.pending_costs(cur,self.route.account_scope,after=rows[0]['id']))
            with self.assertRaises(ValueError):
                host.pending_costs(cur,self.route.account_scope,limit=101)

    def test_original_identity_and_expiry_are_committed_before_remote_side_effect(self):
        row = self.row()
        self.assertEqual(row['state'], 'submitting')
        self.assertIsNotNone(row['unconfirmed_until'])
        with tx() as cur:
            pending = host.pending_costs(cur,self.route.account_scope)
            self.assertEqual(pending[0]['submission_trace'], self.first.submission_trace)
        self.assertFalse(self.reserve().fresh)

    def test_offline_migration_is_repeatable_preserves_original_columns_and_rejects_drift(self):
        from scripts import migrate_external_reconciliation as migration
        job, key = self.fixture()
        with DirectToolEvidence(self._testMethodName, dict(job_id=job['id'])) as trace, \
                maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                for table in migration.COLUMNS:
                    clauses=['DROP KEY '+name for name in migration.INDEXES[table]]
                    clauses+=['DROP COLUMN '+name for name in migration.COLUMNS[table]]
                    cur.execute('ALTER TABLE '+table+' '+','.join(clauses))
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            for _ in range(2):
                trace.call('migration.apply', migration.apply, lambda _: dict(
                    result_category='schema_checked', resource_count=len(migration.COLUMNS)))
            after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},order_by={name:row['order'] for name,row in before.items()})
            def unchanged():
                self.assertEqual(before, after)
                self.assertTrue(before)
                return dict(matched_count=len(before))

            def identity():
                with db.tx() as cur:
                    cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 2', (job['id'],))
                    self.assertEqual(list(cur.fetchall()), [dict(request_key=key)])
                    return dict(result_count=cur.rowcount)

            def routing():
                self.assertEqual([c['name'] for c in trace.calls], ['migration.apply'] * 2)
                return dict(matched_count=len(trace.calls))

            trace.assertion('dedicated_tools_first', routing)
            trace.assertion('no_duplicate_side_effects', unchanged)
            trace.assertion('original_identity_preserved', identity)
            with db.tx() as cur:
                cur.execute("EXPLAIN SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_reconcile) WHERE state IN ('submitting','accepted','unknown') AND reconcile_at<=NOW(6) ORDER BY reconcile_at,pk_id LIMIT 1")
                self.assertEqual(cur.fetchone()['key'],'ix_provider_reconcile')
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE provider_attempts MODIFY COLUMN reconcile_token VARCHAR(64)')
            with self.assertRaisesRegex(RuntimeError,'column drift'):migration.apply()


if __name__ == '__main__':
    # The real-machine manifest runs the nested direct-tool probe in its own
    # process. A bare manual invocation still exercises every method.
    if sys.argv[1:] == ['--ledger-only']:
        methods = unittest.defaultTestLoader.getTestCaseNames(ExternalReconciliation)
        methods.remove('test_wrong_nested_terminal_cannot_close_original')
        if not methods:
            raise RuntimeError('No reconciliation ledger cases')
        sys.argv[1:] = ['ExternalReconciliation.' + method for method in methods]
    unittest.main(verbosity=2)
