"""Disposable MySQL and anonymous temporary review keys. No production DB, statement or provider access."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier
from time import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from check_direct_execution import DATABASE, accepted, expire, isolated_schema, prepare, setup, tx
from scripts import direct_bills as cli
from shared import credit_ledger, db, direct_bills as bills, direct_execution as host
from shared.direct_media import Result


class DirectBills(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.environ.get('XIAOBAI_DB_NAME'), DATABASE)
        self.account = 'billing.' + uuid4().hex
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.trust = self.directory / 'reviewers.json'
        self.document = self.directory / 'document'
        self.signature = self.directory / 'signature'
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.rule = dict(reviewer='reviewer', provider='test', region='east',
                         account_scope=self.account, public_key=public.hex())
        self.trust.write_text(json.dumps([self.rule]))
        self.document.write_bytes(b'synthetic-private-original')
        self.signature.touch()
        for path in self.directory.iterdir():
            path.chmod(0o600)
        self.enterContext(patch.object(cli, 'TRUST', self.trust))
        self.args = ['--account-scope', self.account]
        self.e, self.trace = self.original()
        self.data = self.manifest(self.trace)

    def original(self, *, protocol=None):
        with tx() as cur:
            e = setup(cur, account_scope=self.account)
            if protocol:
                route = replace(e.route, adapter=replace(e.route.adapter, protocol=protocol))
                e = replace(e, approved=replace(e.approved, quote=replace(e.approved.quote, route=route)))
            attempt = prepare(cur, e)
            if not protocol:
                host.observe(cur, e, Result('accepted', accepted=accepted(e, attempt)))
            return e, attempt.submission_trace

    def manifest(self, trace):
        original = self.call('--inspect', trace)['original']
        field = 'task_id' if original['task_id'] else 'submission_trace'
        statement = dict(provider='test', region='east', account_scope=self.account,
                         match=field, match_id=original[field], document_sha256=hashlib.sha256(self.document.read_bytes()).hexdigest(),
                         kind='charge', unit='CNY', amount='3.250001', evidence='line1', charge_evidence=None)
        now = int(time())
        return dict(actor='writer', reviewer='reviewer', ticket='ticket', valid_from=now-30,
                    valid_until=now+300, original=original, statement=statement)

    def call(self, *args, data=None, ok=True):
        command = self.args + list(args)
        if data is not None:
            command += ['--document', str(self.document)]
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        with redirect_stdout(io.StringIO()) as out:
            status = cli.main(command, stream=io.BytesIO(raw))
        report = json.loads(out.getvalue())
        self.assertNotIn('synthetic-private', out.getvalue())
        self.assertEqual(report['ok'], ok, report)
        self.assertEqual(status, 0 if ok else 1, report)
        return report

    def sign(self, data):
        digest = bills.digest(data)
        self.signature.write_bytes(self.key.sign(('direct-bill/v1:' + digest).encode()))
        return ['--apply', digest, '--signature', str(self.signature)]

    def post(self, data, ok=True):
        return self.call(*self.sign(data), data=data, ok=ok)

    def bill(self, **fields):
        return dict(self.data, statement=dict(self.data['statement'], **fields))

    def reverse(self, evidence, amount):
        return self.bill(kind='reverse', evidence=evidence, charge_evidence='line1', amount=amount)

    def test_pending_scope_paging_and_untrusted_data(self):
        other, trace = self.original()
        first = self.call('--pending', '--limit', '1')
        self.assertEqual(first['items'][0]['submission_trace'], self.trace)
        second = self.call('--pending', '--after', str(first['next_after']))
        self.assertEqual([r['submission_trace'] for r in second['items']], [trace])
        self.call('--pending', '--limit', '101', ok=False)
        self.call('--pending', '--after', '-1', ok=False)
        self.assertNotIn(self.e.owner_id, repr(first))
        self.assertNotIn(other.owner_id, repr(second))
        self.call(data=b'{"actor":1,"actor":2}', ok=False)
        self.call(data=b'x'*(bills.MAX_MANIFEST+1), ok=False)
        for amount in (True, 1.2, '1.0000001', '-1', '1e4', '1000000000000'):
            self.call(data=self.bill(amount=amount), ok=False)
        with patch.object(self, 'args', ['--account-scope', self.account.upper()]):
            self.assertEqual(self.call('--pending')['items'], [])
            self.call('--inspect', trace, ok=False)
        with patch.dict(os.environ, XIAOBAI_DB_NAME=''):
            self.call('--pending', ok=False)

    def test_proof_permissions_and_signatures(self):
        data = self.data
        args = self.sign(data)
        self.assertEqual(self.call(data=data)['digest'], args[1])
        self.assertFalse(self.call('--verify', data=data, ok=False)['recorded'])
        self.call(*args[:2], data=data, ok=False)
        self.call(*args, data=self.bill(amount='2'), ok=False)
        altered = self.bill(amount='2')
        forged_args = ['--apply', bills.digest(altered), '--signature', str(self.signature)]
        self.assertEqual(self.call(*forged_args, data=altered, ok=False)['error'], 'bad_signature')
        with patch.dict(os.environ, XIAOBAI_DB_NAME='other_fixture'):
            self.call(*args, data=data, ok=False)
        self.signature.write_bytes(bytes(64))
        self.call(*args, data=data, ok=False)
        self.post(dict(data, actor='reviewer'), ok=False)
        self.post(dict(data, valid_from=1, valid_until=2), ok=False)
        self.post(dict(data, valid_until=data['valid_until']+3600), ok=False)
        self.document.chmod(0o644)
        self.post(data, ok=False)
        self.document.chmod(0o600)
        self.document.write_bytes(b'unrelated')
        self.post(data, ok=False)
        self.document.write_bytes(b'synthetic-private-original')
        link = self.directory / 'link'
        link.symlink_to(self.document)
        with patch.object(self, 'document', link):
            self.post(data, ok=False)
        for entries in ([dict(self.rule, account_scope='elsewhere')], [], [self.rule, self.rule]):
            self.trust.write_text(json.dumps(entries))
            self.post(data, ok=False)
        self.trust.unlink()
        self.post(data, ok=False)
        self.assertEqual(len(self.call('--pending')['items']), 1)

    def test_identity_and_external_trace_matching(self):
        for field in self.data['original']:
            original = dict(self.data['original'], **{field:'changed'})
            self.post(dict(self.data, original=original), ok=False)
        for fields in (dict(provider='another'), dict(region='wrong'), dict(match_id='nearby'),
                       dict(kind='estimate'), dict(charge_evidence='another')):
            self.post(self.bill(**fields), ok=False)
        _, absent = self.original(protocol='ark_video')
        self.post(self.manifest(absent), ok=False)
        e, trace = self.original(protocol='happywan_video')
        data = self.manifest(trace)
        data['statement']['evidence'] = 'trace-proof'
        self.assertTrue(self.post(data)['posted'])
        with tx() as cur:
            host.observe(cur, e, Result('accepted', accepted=accepted(e, prepare(cur, e))))
        self.call('--verify', data=data)
        self.post(data, ok=False)
        self.assertEqual(len(self.call('--pending')['items']), 2)

    def test_charge_replay_conflicts_and_reversals(self):
        self.post(self.reverse('r1', '1'), ok=False)
        self.assertTrue(self.post(self.data)['posted'])
        self.assertFalse(self.post(self.data)['posted'])
        self.post(self.bill(amount='2'), ok=False)
        self.post(self.bill(unit='USD'), ok=False)
        self.post(self.bill(evidence='second'), ok=False)
        _, trace = self.original()
        self.post(self.manifest(trace), ok=False)
        first = self.reverse('r1', '1.25')
        self.post(first)
        self.post(self.reverse('r2', '2.000002'), ok=False)
        self.post(self.reverse('r2', '0'), ok=False)
        self.post(dict(first, statement=dict(first['statement'], charge_evidence='another')), ok=False)
        self.post(self.reverse('r2', '2.000001'))
        self.assertFalse(self.post(first)['posted'])
        self.assertTrue(self.call('--verify', data=self.data)['recorded'])
        cost = self.call('--inspect', self.trace)['cost']
        self.assertEqual((cost['state'], cost['revision'], cost['net']), ('reversed', 3, '0.000000'))

    def test_late_success_is_visible_without_reopening_delivery_or_debit(self):
        e = self.e
        with tx() as cur:
            remote = accepted(e, prepare(cur, e))
            expire(cur, e)
            self.assertEqual(host.settle(cur, e, evidence='expired').reason, 'expired')
            cur.execute('UPDATE provider_attempts SET unconfirmed_until=NOW(6) WHERE job_id=%s', (e.job_id,))
            self.assertIn(e.job_id, [row['job_id'] for row in host.expire_occupancy(cur)[1]])
            before = credit_ledger.history(cur, e.owner_id)
        with db.tx() as cur:
            cli._snapshot(cur)
            execute = cur.execute

            def delayed_receipt(sql, *args):
                if 'FROM provider_attempts' in sql:
                    # Commit between the binding and attempt reads on another connection.
                    with tx() as other:
                        host.observe(other, e, Result('succeeded', accepted=remote,
                                     report_source='query', reported=(('usage.total_tokens', 40594),)), result_ref='private-artifact')
                        host.observe(other, e, Result('pending', accepted=remote))
                return execute(sql, *args)

            with patch.object(cur, 'execute', side_effect=delayed_receipt) as reads:
                inspection = bills.inspect(cur, self.account, self.trace)
                self.assertEqual(reads.call_count, 3)
        self.assertEqual(inspection['execution'], dict(attempt_state='expired_unknown', late_state=None,
                                                       delivery_recorded=False))
        self.assertEqual(inspection['provider_reported'], {})
        late = self.call('--inspect', self.trace)
        snapshot = late['provider_reported']['succeeded']
        self.assertEqual(snapshot['fields'], {'usage.total_tokens':40594})
        self.assertEqual(snapshot['source'], 'query')
        self.assertGreater(snapshot['observed_at_us'], 0)
        self.assertEqual(late['original'], self.data['original'])
        self.assertEqual(late['execution'], dict(attempt_state='expired_unknown', late_state='completed',
                                                 delivery_recorded=False))
        self.assertNotIn('private-artifact', repr(late))
        self.assertEqual(late['cost']['state'], 'unknown')
        self.assertIsNone(late['cost']['net'])
        self.assertTrue(self.post(self.data)['posted'])
        charged = self.call('--inspect', self.trace)
        self.assertEqual(charged['execution'], late['execution'])
        self.assertEqual(charged['cost']['net'], '3.250001')
        with tx() as cur:
            self.assertEqual(before, credit_ledger.history(cur, e.owner_id))
            self.assertEqual(credit_ledger.balance(cur, e.owner_id)['available_units'], 50000)

    def test_provider_snapshots_never_add_or_authorize_charges(self):
        e = self.e
        self.assertEqual(self.call('--inspect', self.trace)['provider_reported'], {})
        credits = (('Resp.credits', 24),)
        with tx() as cur:
            before = credit_ledger.history(cur, e.owner_id)
            remote = accepted(e, prepare(cur, e))
            host.observe(cur, e, Result('accepted', accepted=remote, report_source='submit', reported=credits))
            for amount in (18, 24):
                host.observe(cur, e, Result('pending', accepted=remote, report_source='query',
                                            reported=(('Resp.credits', amount),)))
        first = self.call('--inspect', self.trace)['provider_reported']
        self.assertEqual(first['pending']['fields'], dict(credits))
        self.assertEqual(first['pending']['first']['fields'], {'Resp.credits':18})
        self.assertEqual(first['accepted']['source'], 'submit')
        self.assertEqual(first['pending']['source'], 'query')
        self.assertGreaterEqual(first['pending']['observed_at_us'], first['accepted']['observed_at_us'])
        with tx() as cur:
            host.observe(cur, e, Result('pending', accepted=remote, report_source='query', reported=credits))
            host.observe(cur, e, Result('pending', accepted=remote))
        with self.assertRaises(RuntimeError), tx() as cur:
            host.observe(cur, e, Result('pending', accepted=remote, report_source='query', reported=(('Resp.credits', 99),)))
            raise RuntimeError('rollback')
        with tx() as cur:
            host.observe(cur, e, Result('succeeded', accepted=remote, report_source='query', reported=credits +
                         (('usage.cost', '0.12300000001'), ('usage.currency', 'USD'), ('price', 0))))
            host.observe(cur, e, Result('pending', accepted=remote, report_source='query', reported=(('Resp.credits', 88),)))
        report = self.call('--inspect', self.trace)
        expected = report['provider_reported']
        complete = expected['succeeded']
        self.assertEqual(expected, dict(first, succeeded=complete))
        self.assertEqual(complete['source'], 'query')
        self.assertGreater(complete['observed_at_us'], first['pending']['observed_at_us'])
        self.assertEqual(complete['fields'], {
            'Resp.credits':24, 'usage.cost':'0.12300000001', 'usage.currency':'USD', 'price':0})
        self.assertEqual(report['original'], self.data['original'])
        self.assertEqual((report['cost']['state'], report['cost']['net']), ('unknown', None))
        self.assertEqual(len(self.call('--pending')['items']), 1)
        self.assertTrue(self.post(self.data)['posted'])
        checked = self.call('--inspect', self.trace)
        self.assertEqual(checked['provider_reported'], expected)
        self.assertEqual((checked['cost']['unit'], checked['cost']['net']), ('CNY', '3.250001'))
        with tx() as cur:
            self.assertEqual(before, credit_ledger.history(cur, e.owner_id))

    def test_reports_are_whitelisted_at_write_and_read(self):
        e = self.e
        with tx() as cur:
            remote = accepted(e, prepare(cur, e))
            host.observe(cur, e, Result('pending', accepted=remote, report_source='query',
                                        reported=(('usage.cost', '2.00'), ('usage.currency', 'USD'))))
            for n in (3, 4, 4):
                host.observe(cur, e, Result('pending', accepted=remote, report_source='query',
                                            reported=(('usage.cost', n),)))
        observed = self.call('--inspect', self.trace)['provider_reported']['pending']
        self.assertEqual(observed['fields'], {'usage.cost':4})
        self.assertEqual(observed['first']['fields'], {'usage.cost':'2.00', 'usage.currency':'USD'})
        self.assertNotIn('first', observed['first'])
        for fields in ((('url', 3),), (('usage.cost', True),), (('currency', 'synthetic-private'),),
                       (('cost', 'synthetic-private'),), (('cost', 1), ('cost', 2))):
            with self.assertRaises(ValueError), tx() as cur:
                host.observe(cur, e, Result('pending', accepted=remote, report_source='query', reported=fields))
        bad = dict(source='query', observed_at_us=23, fields=dict(cost='synthetic-private'))
        with tx() as cur:
            cur.execute('UPDATE direct_execution_bindings SET diagnostics=%s WHERE job_id=%s AND target=%s',
                        (db.encode(dict(provider_reported=dict(pending=bad))), e.job_id, e.target))
        self.call('--inspect', self.trace, ok=False)
        self.assertEqual(len(self.call('--pending')['items']), 1)

    def test_full_diagnostics_does_not_reject_success(self):
        e = self.e
        with tx() as cur:
            remote = accepted(e, prepare(cur, e))
            cur.execute('UPDATE direct_execution_bindings SET diagnostics=%s WHERE job_id=%s AND target=%s',
                        (db.encode(dict(existing='x' * 65465)), e.job_id, e.target))
            fact = Result('succeeded', accepted=remote, report_source='query', reported=(('price', 24),))
            stored = host.observe(cur, e, fact, result_ref='artifact')
            self.assertEqual((stored.state, stored.result_ref), ('completed', 'artifact'))
        inspection = self.call('--inspect', self.trace)
        self.assertEqual(inspection['provider_reported'], {})
        self.assertEqual(inspection['cost']['state'], 'unknown')

    def test_success_and_delivery_have_separate_evidence(self):
        e = self.e
        with tx() as cur:
            remote = accepted(e, prepare(cur, e))
            host.observe(cur, e, Result('succeeded', accepted=remote), result_ref='artifact')
        self.assertEqual(self.call('--inspect', self.trace)['execution'],
                         dict(attempt_state='completed', late_state=None, delivery_recorded=False))
        with tx() as cur:
            delivery = host.Delivery('artifact', 'd' * 64, 3)
            self.assertTrue(host.settle(cur, e, evidence='published', deliver=delivery).can_publish)
        self.assertEqual(self.call('--inspect', self.trace)['execution'],
                         dict(attempt_state='completed', late_state=None, delivery_recorded=True))
        with tx() as cur:
            cur.execute("""UPDATE provider_attempts SET receipt=JSON_SET(receipt,'$.late_reconciliation',
                           JSON_OBJECT('status','private-content')) WHERE job_id=%s""", (e.job_id,))
        rejected = self.call('--inspect', self.trace, ok=False)
        self.assertEqual(rejected['error'], 'binding_conflict')
        self.assertNotIn('private-content', repr(rejected))

    def test_late_zero_archived_and_unchanged_customer(self):
        e = self.e
        with tx() as cur:
            host.record_cost(cur, e, provider='test', account_scope=self.account, request=e.request, task_id=e.job_id,
                             evidence='estimate', kind='estimate', unit='CNY', amount='23.5')
            expire(cur, e)
            self.assertEqual(host.settle(cur, e, evidence='expiry').reason, 'expired')
            cur.execute('UPDATE direct_execution_bindings SET is_deleted=1 WHERE job_id=%s', (e.job_id,))
            cur.execute('UPDATE provider_attempts SET is_deleted=1 WHERE job_id=%s', (e.job_id,))
            before = credit_ledger.history(cur, e.owner_id)
        self.assertEqual(len(self.call('--pending')['items']), 1)
        self.post(self.bill(amount='0'))
        self.assertEqual(self.call('--pending')['items'], [])
        self.assertEqual(self.call('--inspect', self.trace)['cost']['state'], 'confirmed')
        with tx() as cur:
            self.assertEqual(before, credit_ledger.history(cur, e.owner_id))
            self.assertEqual(credit_ledger.balance(cur, e.owner_id)['available_units'], 50000)
            cur.execute('SELECT state,is_deleted FROM provider_attempts WHERE job_id=%s', (e.job_id,))
            self.assertEqual(cur.fetchone(), dict(state='accepted', is_deleted=1))

    def test_rollback_and_racing_operators(self):
        args = self.sign(self.data)
        auth = cli.approval(self.data, args[1], self.signature)
        with self.assertRaises(bills.Refused), tx() as cur:
            answers = iter([True, False])
            bills.reconcile(cur, self.data, authorize=lambda *a: next(answers))
        self.assertFalse(self.call('--verify', data=self.data, ok=False)['recorded'])
        gate = Barrier(4, timeout=3)
        def post(_):
            with tx() as cur:
                gate.wait()
                return bills.reconcile(cur, self.data, authorize=auth)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(post, range(4))), 1)
        self.assertEqual(self.call('--pending')['items'], [])
        self.assertEqual(self.call('--inspect', self.trace)['cost']['revision'], 1)

    def test_lost_commit_reply(self):
        transaction = db.tx

        @contextmanager
        def lost():
            with transaction() as cur:
                yield cur
            raise ConnectionError('synthetic-private-original')

        with patch.object(db, 'tx', lost):
            failure = self.post(self.data, ok=False)
        self.assertTrue(failure['verify_original'])
        self.assertTrue(self.call('--verify', data=self.data)['recorded'])
        self.assertFalse(self.post(self.data)['posted'])

    def test_late_task_before_apply_and_wrong_binding(self):
        e, trace = self.original(protocol='happywan_video')
        data = self.manifest(trace)
        args = self.sign(data)
        with tx() as cur:
            host.observe(cur, e, Result('accepted', accepted=accepted(e, prepare(cur, e))))
        self.call(*args, data=data, ok=False)
        with tx() as cur:
            cur.execute('UPDATE direct_execution_bindings SET remote_identity=%s WHERE job_id=%s',
                        ('a'*64, self.e.job_id))
        self.post(self.data, ok=False)
        self.assertEqual(len(self.call('--pending')['items']), 2)

    def test_bounded_read_plans(self):
        with tx() as cur:
            with patch.object(cur, 'execute', wraps=cur.execute) as calls:
                bills.inspect(cur, self.account, self.trace)
            self.assertEqual(calls.call_count, 3)
            sql, params = calls.call_args_list[0].args
            self.assertIn('JSON_STORAGE_SIZE(diagnostics)', sql)
            cur.execute('EXPLAIN ANALYZE ' + sql, params)
            plan = cur.fetchone()['EXPLAIN']
            self.assertNotIn('Table scan', plan)
            self.assertNotIn('Sort:', plan)
        args = self.sign(self.data)
        auth = cli.approval(self.data, args[1], self.signature)
        with tx() as cur:
            with patch.object(cur, 'execute', wraps=cur.execute) as writes:
                self.assertTrue(bills.reconcile(cur, self.data, authorize=auth))
            self.assertEqual(writes.call_count, 13)
            for call in writes.call_args_list[:2]:
                sql, *args = call.args
                self.assertIn('FOR UPDATE', sql)
                cur.execute('EXPLAIN ANALYZE ' + sql, *args)
                plan = cur.fetchone()['EXPLAIN']
                self.assertNotIn('Table scan', plan)
                self.assertNotIn('Sort:', plan)
        with tx() as cur:
            with patch.object(cur, 'execute', wraps=cur.execute) as calls:
                self.assertTrue(bills.reconcile(cur, self.data))
            self.assertEqual(calls.call_count, 4)
            for call in calls.call_args_list:
                sql, *args = call.args
                self.assertNotRegex(sql.upper(), r'JOIN|OFFSET|FOR SHARE|FOR UPDATE|SELECT \*')
                cur.execute('EXPLAIN ANALYZE ' + sql, *args)
                plan = cur.fetchone()['EXPLAIN']
                self.assertNotIn('Table scan', plan)
                self.assertNotIn('Sort:', plan)


if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
        with patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_DB_NAME=DATABASE,
                        XIAOBAI_DB_USER='root', XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD']):
            unittest.main()
