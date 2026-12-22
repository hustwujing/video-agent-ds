"""Initial POST deadlines with isolated MySQL and a TLS loopback receiver only."""
import asyncio
from dataclasses import replace
from pathlib import Path
import ssl
import sys
from threading import Event
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check_direct_generation as generation
import check_direct_network as net
from check_direct_execution import expire, isolated_schema, tx
from direct_generation import SendFenced
from scripts.real_machine_hooks import DirectToolEvidence
from shared import credit_expiry, credit_ledger as ledger, db, direct_execution as host, direct_media_http as http, lease


class SendFence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        net.Loss.setUpClass.__func__(cls)
        cls.client = ssl.create_default_context(cafile=str(cls.root / 'cert.pem'))

    def test_hold_released_after_tls_before_first_byte(self):
        self.exercise('hold_limit')

    def test_lease_taken_after_tls_before_first_byte(self):
        self.exercise('lease_limit')

    def test_renewal_stopped_after_tls_before_first_byte(self):
        self.exercise('renewal_lost')

    def exercise(self, reason):
        fixture = generation.Generation()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.start('ark-video')
        e = fixture.e
        renewal = lease.Renewal('media_jobs', e.job_id, e.lease)
        trace = self.enterContext(DirectToolEvidence(
            self._testMethodName, dict(execution_id=uuid4().hex, job_id=e.job_id, request_key=e.request)))
        relay = self.enterContext(net.endpoint(net._Relay, self.tls))
        relay.before_write = True
        relay.first_bytes, relay.connected, relay.closed = [], Event(), Event()
        with tx() as cur:
            seconds = 2 if reason == 'lease_limit' else 60
            cur.execute('UPDATE media_jobs SET root_turn_id=turn_id,root_queued_at=1,'
                        'lease_until=NOW(6)+INTERVAL %s SECOND WHERE id=%s', (seconds, e.job_id))
            cur.execute("INSERT INTO media_owner_usage(owner_id,running_count) VALUES(%s,1)", (e.owner_id,))
            cur.execute("INSERT INTO media_owner_queue(category,owner_id,running_count) VALUES('generation',%s,1)",
                        (e.owner_id,))
            cur.execute("""INSERT INTO media_job_queue(job_id,category,owner_id,state,next_at,lease_token,lease_until)
                           SELECT id,'generation',owner_id,'leased',NOW(6),lease,lease_until FROM media_jobs
                           WHERE id=%s""", (e.job_id,))
            if reason == 'hold_limit':
                cur.execute("""UPDATE credit_order_items SET deadline_us=%s WHERE owner_id=%s
                               AND order_key=%s AND target=%s AND state='frozen'""",
                            (ledger._clock(cur) + 2_000_000, e.owner_id, e.order_key, e.target))
                self.assertEqual(cur.rowcount, 1)

        def reserved():
            with tx() as cur:
                cur.execute("""SELECT pk_id,request_key,task_id,unconfirmed_until FROM provider_attempts
                               WHERE job_id=%s LIMIT 2""", (e.job_id,))
                row, = cur.fetchall()
                self.assertEqual((row['request_key'], row['task_id']), (e.request, None))
                self.assertIsNotNone(row['unconfirmed_until'])
                original, = [r for r in host.pending_costs(cur, e.route.account_scope) if r['job_id'] == e.job_id]
                self.assertTrue(original['submission_trace'])
                self.assertEqual(original['target'], e.target)
                return row, original

        def sweep():
            with patch.object(db, 'tx', tx):
                page = credit_expiry.run_once()
            self.assertEqual(page['failures'], [])
            return page['released']

        def claim():
            job = net.claim()
            self.assertTrue(job and job['recovering'])
            self.assertEqual(job['id'], e.job_id)
            self.assertNotEqual(job['lease'], e.lease)
            return replace(e, lease=job['lease'])

        def inject():
            if reason == 'lease_limit':
                return claim()
            self.assertIsNone(net.claim())
            if reason == 'hold_limit':
                self.assertEqual(sweep(), 1)
                self.assertEqual(fixture.audit()['credits']['released_units'], 3_000_000)
                return
            # The authoritative lease is still alive. A mismatched queue
            # projection prevents heartbeat renewal and rolls back its UPDATE.
            with tx() as cur:
                cur.execute('UPDATE media_job_queue SET lease_token=%s WHERE job_id=%s', (uuid4().hex, e.job_id))
            with patch.object(lease, 'tx', tx):
                self.assertFalse(renewal.tick())
            self.assertTrue(renewal.lost.is_set())
            with tx() as cur:
                cur.execute('UPDATE media_job_queue SET lease_token=%s WHERE job_id=%s', (e.lease, e.job_id))
                self.assertEqual(host._job(cur, e)['lease'], e.lease)  # Also checks the live DB deadline.
            self.assertEqual(fixture.audit()['credits']['frozen_units'], 3_000_000)

        opened = asyncio.open_connection
        peers = []
        original = successor = None

        async def delayed(*args, **kwargs):
            nonlocal original, successor
            self.assertFalse(peers, 'original recovery attempted another connection')
            reader, writer = await opened(*args, **kwargs)
            try:
                peers.append(writer.get_extra_info('peername'))
                self.assertEqual(peers, [relay.server_address])
                self.assertIsNotNone(writer.get_extra_info('ssl_object'))
                self.assertTrue(await asyncio.to_thread(relay.connected.wait, 2))
                # The observer can see the committed intent before HTTP starts.
                original = await asyncio.to_thread(reserved)
                before = await asyncio.to_thread(fixture.audit)
                self.assertEqual((before['provider'], before['delivery'], before['credits']['stage']),
                                 ('submitting', 'pending', 'provider_submitting'))
                self.assertEqual(before['credits']['frozen_units'], 3_000_000)
                if reason != 'renewal_lost':
                    await asyncio.sleep(2.1)
                successor = await asyncio.to_thread(inject)
                return reader, writer
            except BaseException:
                writer.transport.abort()
                raise

        self.enterContext(patch.object(http, '_address', return_value='127.0.0.1'))
        self.enterContext(patch.object(http, '_HTTPS_PORT', relay.server_port))
        self.enterContext(patch.object(http, '_TLS', self.client))
        self.enterContext(patch.object(asyncio, 'open_connection', delayed))

        def step(**options):
            client = http.HTTPS(e.route, 'https://probe.invalid', 'fixture', monotonic()+15)
            return fixture.step(transport=client, **options)

        def blocked():
            with self.assertRaises(SendFenced):
                step(check_lease=renewal.check)
            self.assertTrue(relay.closed.wait(3))
            self.assertEqual(relay.first_bytes, [b''])
            return len(relay.first_bytes[0])

        trace.call('direct.submit', blocked, lambda size: dict(result_category='fenced', actual_bytes=size),
                   injection_point=self._testMethodName)
        observation, = [r for r in trace.collector.observations if r['event'] == 'media.direct.submit_fenced']
        self.assertEqual((observation['reason'], observation['data']['actual_bytes']), (reason, 0))
        if successor is None:
            with tx() as cur:
                cur.execute('UPDATE media_jobs SET lease_until=NOW(6) WHERE id=%s', (e.job_id,))
                cur.execute('UPDATE media_job_queue SET lease_until=NOW(6) WHERE job_id=%s', (e.job_id,))
            successor = claim()
        with self.assertRaises(db.LeaseLost), tx() as cur:
            host.settle(cur, e, evidence='stale')
        fixture.e = successor
        recovered = trace.call('direct.recover', step, lambda result: dict(
            result_category=result.attempt.state, resource_count=len(peers)))
        self.assertFalse(recovered.attempt.fresh)
        self.assertIsNone(recovered.attempt.accepted)
        self.assertEqual(recovered.attempt.state, 'unknown')
        self.assertEqual(recovered.attempt.submission_trace, original[1]['submission_trace'])
        self.assertIsNone(recovered.attempt.lease_until_ns)
        self.assertIsNone(recovered.attempt.hold_until_ns)
        if reason == 'hold_limit':
            self.assertFalse(recovered.receipt.posted)
        else:
            self.assertEqual(recovered.reconciliation, 'unsupported')
            self.assertIn('请勿重复提交', fixture.audit()['credits']['stage_message'])
            with tx() as cur:
                expire(cur, successor)
            released = trace.call('credit.expire', sweep, lambda count: dict(result_category='released', result_count=count))
            self.assertEqual(released, 1)

        def transitions():
            stages = fixture.stages()
            self.assertEqual(stages, ['provider_submitting'] + ([] if reason == 'hold_limit' else ['provider_unconfirmed']))
            return dict(matched_count=len(stages))

        def identity():
            self.assertEqual(reserved(), original)
            facts = fixture.audit()
            credit = facts['credits']
            self.assertEqual((facts['delivery'], facts['provider'], facts['cost']['state'], facts['platform_cost']),
                             ('not_delivered', 'unknown', 'unknown', None))
            self.assertEqual((credit['stage'], credit['bearer'], credit['net_units']), ('expired', 'platform', 0))
            self.assertIn('积分已解冻', credit['stage_message'])
            self.assertEqual(credit['released_units'], 3_000_000)
            return dict(result_count=credit['released_units'])

        def once():
            self.assertEqual(sweep(), 0)
            with tx() as cur:
                self.assertFalse(host.settle(cur, successor, evidence='replay').posted)
                page = ledger.history(cur, e.owner_id, limit=4)
                self.assertFalse(page['has_more'])
                self.assertEqual([(r['kind'], r['units']) for r in page['items']],
                                 [('release', 3_000_000), ('freeze', 3_000_000), ('grant', 4_000_000)])
                balance = ledger.balance(cur, e.owner_id)
                self.assertEqual((balance['available_units'], balance['frozen_units']), (4_000_000, 0))
            self.assertEqual(peers, [relay.server_address])
            self.assertEqual((relay.first_bytes, relay.posts), ([b''], []))
            return dict(actual_bytes=len(relay.first_bytes[0]), submit_count=len(relay.posts))

        trace.assertion('dedicated_tools_first', transitions)
        trace.assertion('original_identity_preserved', identity)
        trace.assertion('no_duplicate_side_effects', once)


if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            schema = (ROOT / 'shared/schema.sql').read_text()
            for table in ['media_job_queue', 'media_owner_usage', 'media_owner_queue']:
                cur.execute(next(s for s in schema.split(';') if f'CREATE TABLE IF NOT EXISTS {table} (' in s))
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
        unittest.main()
