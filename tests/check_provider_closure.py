"""Authorized unknown closure on disposable MySQL; no external submissions."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from scripts import close_unknown_provider_requests as closure
from shared import db, direct_execution, maintenance, provider
from shared.provider_capacity import blocked
from shared.settings import DATA


class ProviderClosure(unittest.TestCase):
    setUp = fixtures.ProviderDeletion.setUp
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def plan(self, jobs):
        with db.tx() as cur:
            cur.execute('SELECT * FROM provider_attempts WHERE job_id IN %s ORDER BY pk_id LIMIT 101',
                        (tuple(job['id'] for job in jobs),))
            rows = cur.fetchall()
        return {'operation_id': db.ident(), 'authorization': 'owned test approval',
                'requests': [{'pk_id': row['pk_id'], 'sha256': closure.fingerprint(row)} for row in rows]}

    def test_closure_releases_only_inflight_preserves_history_and_is_idempotent(self):
        job, key = self.fixture()
        plan = self.plan([job])
        with patch.dict(os.environ, {'XIAOBAI_PROVIDER_INFLIGHT_LIMIT': '1',
                                    'XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE': '1'}):
            with db.tx() as cur:
                self.assertEqual(blocked(cur, 'video')[0], 'inflight')
            with maintenance.offline(test_database=True):
                self.assertEqual(closure.apply(plan)['closed'], 1)
                self.assertEqual(closure.apply(plan)['already_closed'], 1)
            with db.tx() as cur:
                self.assertFalse(provider.unresolved_for_conversation(cur, job['conversation_id']))
                self.assertEqual(blocked(cur, 'video')[0], 'submission_rate')
                cur.execute('SELECT * FROM provider_attempts WHERE job_id=%s', (job['id'],))
                row = cur.fetchone()
                self.assertEqual((row['state'], row['request_key'], row['is_deleted']),
                                 ('closed_unknown', key, 0))
                audit = db.decode(row['receipt'])['administrative_closure']
                self.assertEqual(audit['original_sha256'], plan['requests'][0]['sha256'])
                self.assertEqual(audit['side_effect_state'], 'unknown')

    def test_changed_receipt_or_active_parent_refuses_entire_batch(self):
        first, _ = self.fixture()
        second, _ = self.fixture()
        plan = self.plan([first, second])
        with db.tx() as cur:
            cur.execute('UPDATE provider_attempts SET receipt=%s WHERE job_id=%s', (db.encode({'node_id': 7}), second['id']))
        with maintenance.offline(test_database=True), self.assertRaises(RuntimeError):
            closure.apply(plan)
        with db.tx() as cur:
            cur.execute('SELECT state FROM provider_attempts WHERE job_id=%s', (first['id'],))
            self.assertEqual(cur.fetchone()['state'], 'unknown')
        active, _ = self.fixture(running=True)
        with maintenance.offline(test_database=True), self.assertRaises(RuntimeError):
            closure.apply(self.plan([active]))
        with self.assertRaises(RuntimeError):
            closure.apply(self.plan([first]))
        for bad in ({**plan, 'authorization': ''}, {**plan, 'requests': plan['requests'] * 51}):
            with self.assertRaises(ValueError):
                closure.validate(bad)

    def test_late_receipt_keeps_closure_and_replay_never_calls_supplier(self):
        from shared.direct_media import Result
        from v6_provider_deletion_hooks import accepted, admit, execution, observe, retained
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            for file in fixtures.DIRECT_SCHEMA:
                for sql in (fixtures.ROOT/file).read_text().split(';'):
                    if sql.strip():
                        cur.execute(sql)
        historical, _ = self.fixture()
        e = execution()
        self.assertTrue(admit(e).fresh)
        observe(e, Result('unknown'))
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='failed',phase='done',lease=NULL WHERE id=%s",(e.job_id,))
        with maintenance.offline(test_database=True), self.assertRaisesRegex(RuntimeError,'non-direct'):
            closure.apply(self.plan([historical, {'id':e.job_id}]))
        with db.tx() as cur:
            cur.execute('SELECT state FROM provider_attempts WHERE job_id=%s',(historical['id'],))
            self.assertEqual(cur.fetchone()['state'],'unknown')
            cur.execute('UPDATE provider_attempts SET unconfirmed_until=NOW(6) WHERE job_id=%s',(e.job_id,))
            _, rows = direct_execution.expire_occupancy(cur)
            self.assertEqual([r['request_key'] for r in rows], [e.request])
            # Even an erroneously revived parent cannot authorize another POST.
            cur.execute("UPDATE media_jobs SET status='running',lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s",
                        (e.lease, e.job_id))
        with db.tx() as cur:
            prior = direct_execution.intent(cur, e, authorize=lambda *_: self.fail('No fresh submission allowed'))
            self.assertFalse(prior.fresh)
            self.assertEqual(prior.state,'expired_unknown')
            self.assertIsNone(prior.accepted)
        task = 'late-original'
        observe(e, accepted(e,task))
        for qty in (9, 9, 2):
            observe(e, accepted(e,task,state='succeeded',tokens=qty))
        observe(e, accepted(e,task))
        row = retained(e)
        self.assertEqual((row['state'],row['task_id'],row['request_key']),('expired_unknown',task,e.request))
        report = row['diagnostics']['provider_reported']['succeeded']
        self.assertEqual(report['first']['fields'],{'usage.total_tokens':9})
        self.assertEqual(report['fields'],{'usage.total_tokens':2})
        with db.tx() as cur:
            cur.execute('SELECT receipt FROM provider_attempts WHERE job_id=%s',(e.job_id,))
            receipt = db.decode(cur.fetchone()['receipt'])
            self.assertEqual(receipt['late_reconciliation']['status'],'completed')
            self.assertTrue(receipt['reconciliation']['local_occupancy_released'])
            self.assertFalse(provider.unresolved_for_conversation(cur,e.conversation_id))
            prior = direct_execution.intent(cur,e,authorize=lambda *_: self.fail('No fresh submission allowed'))
            self.assertFalse(prior.fresh)
            self.assertEqual(prior.accepted.provider_task_id,task)

    def test_snapshot_restore_preserves_original_evidence_and_access_paths(self):
        job, _ = self.fixture()
        plan = self.plan([job])
        target = 'xiaobai_claim_check_closure_restore_' + db.ident()[:10]
        with self.admin.cursor() as cur:
            cur.execute('CREATE DATABASE `' + target + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        try:
            with tempfile.TemporaryDirectory(prefix='provider-closure-', dir=DATA) as folder:
                backup = Path(folder) / 'backup'
                with maintenance.offline(test_database=True):
                    maintenance.snapshot(backup)
                    before = maintenance.data_fingerprints()
                    before.pop('database_maintenance', None)
                    closure.apply(plan)
                    with db.tx() as cur:
                        for sql, args, expected in (
                            ('SELECT * FROM provider_attempts WHERE pk_id IN %s ORDER BY pk_id LIMIT 101',
                             ((plan['requests'][0]['pk_id'],),), 'PRIMARY'),
                            ('SELECT id,status,phase,lease FROM media_jobs WHERE id IN %s LIMIT 101',
                             ((job['id'],),), 'uk_media_id'),
                        ):
                            cur.execute('EXPLAIN ' + sql, args)
                            self.assertEqual(cur.fetchone()['key'], expected)
                with patch.dict(os.environ, {'XIAOBAI_DB_NAME': target}), maintenance.offline(test_database=True):
                    maintenance.restore_into_empty(backup)
                    after = maintenance.data_fingerprints()
                    after.pop('database_maintenance', None)
                    self.assertEqual(before, after)
                    with db.tx() as cur:
                        cur.execute('SELECT * FROM provider_attempts WHERE pk_id=%s', (plan['requests'][0]['pk_id'],))
                        self.assertEqual(closure.fingerprint(cur.fetchone()), plan['requests'][0]['sha256'])
        finally:
            with self.admin.cursor() as cur:
                cur.execute('DROP DATABASE `' + target + '`')


if __name__ == '__main__':
    from background_case_capture import install
    install(ProviderClosure)
    unittest.main()
