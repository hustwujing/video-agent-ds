"""Isolated MySQL fault windows. No live providers or production storage."""
from dataclasses import replace
import hashlib
import json
import logging
import multiprocessing
from pathlib import Path
import re
import signal
import sys
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check_direct_network as net
import check_direct_generation as generation
import check_credit_ledger as mysql
from check_direct_execution import expire, isolated_schema, takeover, tx
from scripts.real_machine_hooks import DirectToolEvidence
from shared import credit_ledger as ledger, db, direct_execution as host, direct_order, telemetry
from shared.direct_media_http import HTTPS
from shared.errors import OperationError


def attempts(cur, e):
    cur.execute("""SELECT pk_id,request_key,task_id,state,unconfirmed_until FROM provider_attempts
                   WHERE job_id=%s ORDER BY request_key LIMIT 2""", (e.job_id,))
    return list(cur.fetchall())


def links(cur, e):
    cur.execute("""SELECT attempt_id,submission_trace,cost_pending,delivery_digest FROM direct_execution_bindings
                   WHERE job_id=%s AND target=%s""", (e.job_id, e.target))
    return list(cur.fetchall())


def events(cur, e):
    cur.execute("""SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job'
                   AND ref_id=%s AND kind='job.progress' AND is_deleted=0 ORDER BY seq LIMIT 12""",
                (e.conversation_id, e.job_id))
    return [db.decode(row['payload']) for row in cur.fetchall()]


def transactions(cur, e):
    page = ledger.history(cur, e.owner_id, limit=4)
    if page['has_more']:
        raise AssertionError('unexpected extra postings')
    return [(row['kind'], row['units']) for row in reversed(page['items'])]


FROZEN = [('grant', 4_000_000), ('freeze', 3_000_000)]


class _Service(net._Endpoint):
    def do_POST(self):
        self.server.posts.append(self.body())
        if self.server.accept:
            self.reply(json.dumps({'id': self.server.identity}).encode())
            return
        body = b'{"error":{"code":"ServiceUnavailable","message":"Temporary upstream outage"}}'
        self.send_response(503)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _child(database, e, plan, root, port, scope, log_path, checkpoint, sends, after_kill, recovering):
    """In-process instrumentation for the leased worker, never the SQL observer."""
    if not re.fullmatch('xiaobai_claim_check_credits_[a-f0-9]{16}', database):
        raise ValueError('owned database required')
    mysql.DATABASE = database
    original_event, original_send = db.event, HTTPS.send

    def correlate(record):
        item = json.loads(record.getMessage())
        if item['event'] == 'media.provider.error':
            item.update(injection_point=scope['case'], submit_count=sends.value,
                        http_status=item['diagnostic']['http_status'], reason=item['error_code'])
        record.msg = telemetry.packed({**scope, **item})
        return True

    def boundary(cur, cid, kind, payload, *args, **kwargs):
        seq = original_event(cur, cid, kind, payload, *args, **kwargs)
        if checkpoint and kind == 'job.progress' and payload.get('stage') == 'provider_submitting':
            row, = attempts(cur, e)
            link, = links(cur, e)
            progress, = events(cur, e)
            if (row['state'] != 'submitting' or row['request_key'] != e.request or row['task_id']
                    or row['pk_id'] != link['attempt_id'] or not link['cost_pending']
                    or not link['submission_trace'] or progress['job_id'] != e.job_id or sends.value):
                raise AssertionError('missing uncommitted original intent')
            telemetry.event('direct.before_intent_commit', operation='direct.submit',
                            request_sent=sends.value, revision=seq)
            checkpoint.send((row['pk_id'], link['submission_trace']))
            Event().wait(timeout=12)
            raise AssertionError('uncommitted worker was not killed')
        return seq

    async def guarded(client, route, request):
        sends.value += 1
        if checkpoint or (recovering and not after_kill) or sends.value != 1 or request.method != 'POST':
            raise AssertionError('unauthorized or duplicate send')
        return await original_send(client, route, request)

    telemetry.configure()
    telemetry.log.addFilter(correlate)
    telemetry.log.addHandler(logging.FileHandler(log_path, mode='x'))
    with patch.object(db, 'event', boundary), patch.object(HTTPS, 'send', guarded):
        if recovering and after_kill:
            # No committed intent survived. The new owner must authorize a
            # fresh intent on the SAME paid job, not force lookup-only mode.
            job = net.claim()
            if not job or job['id'] != e.job_id or not job['recovering'] or job['lease'] == e.lease:
                raise AssertionError('missing replacement lease')
            e = replace(e, lease=job['lease'])
        net.run_worker(database, e, plan, root, port, recovering and not after_kill, 10)


class Submission(unittest.TestCase):
    setUpClass = classmethod(net.Loss.setUpClass.__func__)

    def test_kill_uncommitted_intent(self):
        self.exercise(kill=True)

    def test_https_unavailable_without_task(self):
        self.exercise(kill=False)

    def exercise(self, *, kill):
        plan = generation.Plan(owner_id=uuid4().hex, conversation_id=uuid4().hex,
            run_id='run1', target='one', revision=1, selection_revision=3,
            route=replace(net.adapter('ark-video').route, reconciliation=net.CANDIDATE_POLICIES['ark-video']),
            intent=next(net.intents('ark-video')), ttl_seconds=120,
            policy=generation.CreditPolicy(unit_weight=75, reference_weight=0, minimum=0))
        with tx() as cur:
            e = generation.bind(cur, plan)
            cur.execute('UPDATE media_jobs SET root_turn_id=turn_id,root_queued_at=1 WHERE id=%s', (e.job_id,))
            cur.execute("INSERT INTO media_owner_usage(owner_id,running_count) VALUES(%s,1)", (e.owner_id,))
            cur.execute("INSERT INTO media_owner_queue(category,owner_id,running_count) VALUES('generation',%s,1)",
                        (e.owner_id,))
            cur.execute("""INSERT INTO media_job_queue(job_id,category,owner_id,state,next_at,lease_token,lease_until)
                           VALUES(%s,'generation',%s,'leased',NOW(6),%s,NOW(6)+INTERVAL 1 MINUTE)""",
                        (e.job_id, e.owner_id, e.lease))

        trace = self.enterContext(DirectToolEvidence(
            self._testMethodName, dict(execution_id=uuid4().hex, job_id=e.job_id)))
        ctx = multiprocessing.get_context('spawn')
        sends = ctx.RawValue('i', 0)
        reader, writer = ctx.Pipe(duplex=False)
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        service = self.enterContext(net.endpoint(_Service, self.tls))
        service.identity, service.accept = uuid4().hex, kill

        def run(recovering):
            path = self.root / (e.job_id + str(recovering))
            process = ctx.Process(target=_child, args=(
                mysql.DATABASE, e, plan, self.root, service.server_port, dict(case=self._testMethodName, **trace.identities),
                path, writer if kill and not recovering else None, sends, kill, recovering))
            process.start()
            try:
                if kill and not recovering:
                    self.assertTrue(reader.poll(8))
                    uncommitted = reader.recv()
                    with tx() as cur:
                        # Ordinary READ COMMITTED, never wait on the writer's locks.
                        self.assertEqual((attempts(cur, e), links(cur, e), events(cur, e)), ([], [], []))
                    self.assertTrue(process.is_alive())
                    process.kill()
                    process.join(timeout=5)
                    self.assertEqual(process.exitcode, -signal.SIGKILL)
                    self.assertEqual((sends.value, service.posts), (0, []))
                    telemetry.event('direct.child_exit', operation='direct.submit', injection_point=self._testMethodName,
                                    error_code='intent_worker_killed', error_phase='execution',
                                    reason='intent_worker_killed', exit_code=process.exitcode,
                                    submit_count=sends.value, matched_count=len(service.posts))
                    return uncommitted
                process.join(timeout=15)
                self.assertEqual(process.exitcode, 0)
            finally:
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
                process.close()
                self.assertLess(path.stat().st_size, 256 * 1024)
                for line in path.read_bytes().splitlines(keepends=True):
                    trace.collector.feed('process_output', line)

        def audit(cur):
            return direct_order.audit_item(cur, e.owner_id, e.order_key, e.target)

        old = trace.call('direct.submit', lambda: run(False),
                         lambda outcome: dict(result_category='killed' if outcome else 'unknown', submit_count=sends.value))
        with tx() as cur:
            before = audit(cur)
            self.assertEqual(transactions(cur, e), FROZEN)
            self.assertEqual(before['credits']['frozen_units'], 3_000_000)
            self.assertEqual(before['provider'], 'not_sent' if kill else 'unknown')
            self.assertEqual(before['credits']['stage'], 'preparing' if kill else 'provider_unconfirmed')
            saved = (attempts(cur, e), links(cur, e))
            if kill:
                self.assertEqual(saved, ([], []))
                self.assertFalse(events(cur, e))
            else:
                self.assertEqual((sends.value, len(service.posts)), (1, 1))
                self.assertIn('请勿重复提交', before['credits']['stage_message'])
        self.assertIsNone(net.claim())
        with tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6) WHERE id=%s', (e.job_id,))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6) WHERE job_id=%s', (e.job_id,))
        trace.call('direct.recover', lambda: run(True),
                   lambda _: dict(result_category='recovered', submit_count=sends.value))
        self.assertIsNone(net.claim())
        with self.assertRaises(db.LeaseLost), tx() as cur:
            host.settle(cur, e, evidence='stale')
        with tx() as cur:
            cur.execute('SELECT lease FROM media_jobs WHERE id=%s', (e.job_id,))
            current = replace(e, lease=cur.fetchone()['lease'])
            original = host.intent(cur, current, authorize=None, recovery_only=True)
            self.assertFalse(original.fresh)
            row, = attempts(cur, e)
            link, = links(cur, e)
            self.assertEqual(row['request_key'], e.request)
            self.assertEqual(row['pk_id'], link['attempt_id'])
            self.assertEqual(link['submission_trace'], original.submission_trace)
            self.assertEqual(row['state'], 'accepted' if kill else 'unknown')
            if kill:
                self.assertNotEqual(row['pk_id'], old[0])
                self.assertNotEqual(link['submission_trace'], old[1])
                self.assertEqual(row['task_id'], service.identity)
                self.assertEqual(original.accepted.provider_task_id, service.identity)
            else:
                self.assertIsNone(row['task_id'])
                self.assertIsNone(original.accepted)
                self.assertEqual(([row], [link]), saved)
                incident = original.incident.for_agent(original.scope)
                self.assertEqual(incident['untrusted_diagnostic']['http_status'], 503)
                self.assertFalse(incident['untrusted_diagnostic']['allow_resubmit'])
                self.assertEqual(incident['error']['code'], 'provider_submission_unknown')
                self.assertNotIn('http_status', incident['error'])
            stages = [p['stage'] for p in events(cur, e)]
            self.assertEqual(audit(cur)['credits']['deadline_us'], before['credits']['deadline_us'])
            expire(cur, e)
            release = host.settle(cur, current, evidence='expired')
            self.assertTrue(release.posted)
            self.assertEqual(release.reason, 'expired')
            generation.finalize(cur, current, release, None)

        def transitions():
            self.assertEqual(stages, ['provider_submitting', 'provider_accepted' if kill else 'provider_unconfirmed'])
            return dict(matched_count=len(stages))

        def identity():
            self.assertNotEqual(current.lease, e.lease)
            with tx() as cur:
                self.assertEqual((attempts(cur, e), links(cur, e)), ([row], [link]))
                pending, = [r for r in host.pending_costs(cur, e.route.account_scope) if r['job_id'] == e.job_id]
                self.assertEqual(pending['submission_trace'], original.submission_trace)
                final = audit(cur)
                self.assertEqual((final['delivery'], final['cost']['state']), ('not_delivered', 'unknown'))
                self.assertIsNone(final['platform_cost'])
                self.assertEqual((final['credits']['bearer'], final['credits']['net_units']), ('platform', 0))
            return dict(result_count=final['credits']['released_units'])

        def once():
            with tx() as cur:
                self.assertFalse(host.settle(cur, current, evidence='expired').posted)
                self.assertEqual(transactions(cur, e), FROZEN + [('release', 3_000_000)])
                balance = ledger.balance(cur, e.owner_id)
                self.assertEqual((balance['available_units'], balance['frozen_units']), (4_000_000, 0))
            self.assertEqual((sends.value, len(service.posts)), (1, 1))
            return dict(submit_count=sends.value, matched_count=len(service.posts))

        trace.assertion('dedicated_tools_first', transitions)
        trace.assertion('original_identity_preserved', identity)
        trace.assertion('no_duplicate_side_effects', once)


class InterruptedPublication(RuntimeError):
    """Injected only after the private cursor proves the complete financial write set."""


class Publication(unittest.TestCase):
    def setUp(self):
        from direct_dispatch import _finalize
        self.finalize = _finalize
        (ROOT / '.data').mkdir(exist_ok=True)
        fixture = self.fixture = generation.Generation()
        self.addCleanup(fixture.doCleanups)
        fixture.png = generation.generated('png')
        fixture.setUp()
        fixture.start()
        self.e = fixture.e
        self.digest = hashlib.sha256(fixture.png).hexdigest()
        self.trace = self.enterContext(DirectToolEvidence(
            self._testMethodName, dict(execution_id=uuid4().hex, job_id=self.e.job_id)))
        original = self.advance('direct.submit')
        self.assertEqual(original.attempt.state, 'completed')
        self.assertTrue(original.attempt.result_ref)
        self.original = original.attempt

    def advance(self, name, **options):
        def summary(step):
            return dict(result_category=step.attempt.state, submit_count=self.fixture.post.send.await_count,
                        result_count=int(bool(step.receipt and step.receipt.can_publish)))

        return self.trace.call(name, lambda: self.fixture.step(finalize=self.finalize,
                               recovery_only=name != 'direct.submit'), summary, **options)

    def snapshot(self, cur, *, delivered, event):
        from shared.direct_takes import asset_id
        e = self.e
        aid = asset_id(e.job_id, e.target)
        cur.execute('SELECT id,object_ref FROM assets WHERE conversation_id=%s AND id=%s AND is_deleted=0',
                    (e.conversation_id, aid))
        asset = cur.fetchone()
        self.assertEqual(bool(asset), delivered)
        if delivered:
            ref = db.decode(asset['object_ref'])
            self.assertEqual((asset['id'], ref['sha256'], ref['size']), (aid, self.digest, len(self.fixture.png)))
        row, = attempts(cur, e)
        link, = links(cur, e)
        self.assertEqual((row['state'], row['request_key'], row['pk_id']), ('completed', e.request, link['attempt_id']))
        self.assertEqual(self.original.submission_trace, link['submission_trace'])
        self.assertEqual(link['delivery_digest'], self.digest if delivered else None)
        history = transactions(cur, e)
        self.assertEqual(history, FROZEN + ([('settle', 3_000_000)] if delivered else []))
        balance = ledger.balance(cur, e.owner_id)
        self.assertEqual((balance['available_units'], balance['frozen_units']),
                         (1_000_000, 0 if delivered else 3_000_000))
        progress = [p for p in events(cur, e) if p.get('message') == '已交付并完成结算']
        self.assertEqual([(p['job_id'], p['item_id'], p['stage']) for p in progress],
                         [(e.job_id, e.target, 'publishing')] if event else [])
        return len(progress)

    def committed(self):
        with tx() as cur:
            self.snapshot(cur, delivered=True, event=True)
        facts = self.fixture.audit()
        self.assertEqual((facts['provider'], facts['delivery'], facts['cost']['state']),
                         ('completed', 'delivered', 'unknown'))
        self.assertEqual((facts['credits']['bearer'], facts['credits']['net_units']), ('user', 3_000_000))
        return facts

    def once(self):
        self.fixture.post.send.assert_awaited_once()
        self.assertEqual(self.fixture.post.send.await_args.args[1].method, 'POST')
        with tx() as cur:
            history = transactions(cur, self.e)
            self.assertEqual(history, FROZEN + [('settle', 3_000_000)])
        return dict(submit_count=self.fixture.post.send.await_count, result_count=len(history))

    def test_before_delivery_event(self):
        self.interrupt(after=False)

    def test_after_delivery_event(self):
        self.interrupt(after=True)

    def interrupt(self, *, after):
        original_event = db.event
        observed = []

        def boundary(cur, cid, kind, payload, *args, **kwargs):
            if kind != 'job.progress' or payload.get('message') != '已交付并完成结算':
                return original_event(cur, cid, kind, payload, *args, **kwargs)
            self.assertEqual((cid, payload['job_id'], payload['item_id']),
                             (self.e.conversation_id, self.e.job_id, self.e.target))
            self.assertFalse(observed)
            if after:
                original_event(cur, cid, kind, payload, *args, **kwargs)
            observed.append(self.snapshot(cur, delivered=True, event=after))
            raise InterruptedPublication('interrupted after event' if after else 'interrupted before event')

        def failure(error):
            if type(error) is not InterruptedPublication or observed != [int(after)]:
                return {}
            code = 'after_delivery_event' if after else 'before_delivery_event'
            return dict(error_code=code, error_phase='delivery', reason=code, side_effect_state='completed',
                        data=dict(matched_count=observed[0], submit_count=self.fixture.post.send.await_count))

        with self.assertRaises(InterruptedPublication), patch.object(db, 'event', boundary):
            self.advance('direct.publish', failure=failure, injection_point=self._testMethodName)
        self.assertEqual(observed, [int(after)])
        self.assertEqual(self.fixture.audit()['credits']['stage'], 'artifact_pending')
        original_lease = self.e.lease
        with tx() as cur:
            self.snapshot(cur, delivered=False, event=False)
            self.fixture.e = self.e = takeover(cur, self.e)
        result = self.advance('direct.recover')
        self.assertTrue(result.receipt.can_publish)
        facts = self.committed()
        self.assertFalse(self.advance('direct.replay').receipt.posted)
        self.assertEqual(self.committed(), facts)

        def identity():
            self.assertNotEqual(original_lease, self.e.lease)
            self.assertEqual(result.attempt.result_ref, self.original.result_ref)
            self.assertEqual(result.attempt.scope, self.original.scope)
            return dict(result_count=facts['credits']['settled_units'])

        def transitions():
            self.assertEqual([call['outcome'] for call in self.trace.calls],
                             ['completed', 'failed', 'completed', 'completed'])
            with tx() as cur:
                count = self.snapshot(cur, delivered=True, event=True)
            return dict(matched_count=count)

        self.trace.assertion('original_identity_preserved', identity)
        self.trace.assertion('dedicated_tools_first', transitions)
        self.trace.assertion('no_duplicate_side_effects', self.once)

    def test_deleted_conversation_replay(self):
        from api.credits import read_order
        from api.studio import delete_conversation
        from fastapi import HTTPException, Request
        from shared import conversation_deletion

        self.enterContext(patch.object(db, 'tx', tx))
        self.enterContext(patch.object(db, 'connect', side_effect=AssertionError('non-fixture SQL')))
        e = self.e

        def order():
            request = Request({'type': 'http', 'query_string': b''})
            return read_order(e.order_key, request, uid=e.owner_id)

        def reject(operation, invoke, kind, code):
            def failure(error):
                if isinstance(error, HTTPException):
                    self.assertEqual(409, error.status_code)
                    self.assertIn('请等当前任务结束', error.detail)
                    return dict(error_code=code, error_phase='deletion', reason=code,
                                data=dict(http_status=error.status_code))
                self.assertEqual(error.failure.code, code)
                return dict(error_code=error.failure.code, error_phase=error.failure.phase,
                            reason=error.failure.code, data=dict(submit_count=self.fixture.post.send.await_count))
            with self.assertRaises(kind):
                self.trace.call(operation, invoke, lambda _: dict(result_category='unexpected', result_count=1),
                                failure=failure, injection_point=self._testMethodName)

        def delete():
            return delete_conversation(e.conversation_id, e.owner_id)

        reject('conversation.delete_active', delete, HTTPException, 'active_delete_blocked')
        self.assertEqual(order()['frozen'], '300.0000')
        self.assertTrue(self.advance('direct.publish').receipt.can_publish)
        facts = self.committed()
        statement = order()
        self.assertEqual((statement['net'], statement['items'][0]['stage']), ('300.0000', 'completed'))
        with tx() as cur:
            # End the controlled fixture job. This test runs item publication
            # and the deletion worker, not the batch completion orchestrator.
            cur.execute("""UPDATE media_jobs SET status='completed',phase='done',lease=NULL,lease_until=NULL
                           WHERE id=%s AND lease=%s AND status='running'""", (e.job_id, e.lease))
            self.assertEqual(cur.rowcount, 1)
            history = ledger.history(cur, e.owner_id, limit=4)
            pending = host.pending_costs(cur, e.route.account_scope)
        receipt = self.trace.call('conversation.delete', delete,
                                  lambda row: dict(result_category=row['status'], result_count=int(row['id'] == e.conversation_id)))
        self.assertEqual(receipt, dict(id=e.conversation_id, status='deleting'))

        def drain():
            for count in range(80):
                if not conversation_deletion.process_one():
                    return count
            self.fail('soft delete did not converge')

        batches = self.trace.call('conversation.cleanup', drain,
                                  lambda count: dict(result_category='drained', result_count=count))
        self.assertGreater(batches, 0)
        with tx() as cur:
            cur.execute('SELECT is_deleted,deletion_state FROM conversations WHERE id=%s', (e.conversation_id,))
            self.assertEqual(cur.fetchone(), dict(is_deleted=1, deletion_state='deleted'))
            cur.execute('SELECT is_deleted FROM media_jobs WHERE id=%s', (e.job_id,))
            self.assertEqual(cur.fetchone()['is_deleted'], 1)
            cur.execute('SELECT is_deleted FROM provider_attempts WHERE job_id=%s AND request_key=%s',
                        (e.job_id, e.request))
            self.assertEqual(cur.fetchone()['is_deleted'], 1)
        compiled = self.fixture.plan.compile()

        def replay(job):
            with tx() as cur:
                return ledger.freeze(cur, e.owner_id, e.order_key, approval_id=e.approved.approval_id,
                                     job_id=job, quote_digest=compiled.quote.quote_digest, items=[compiled.item])

        def stale():
            with tx() as cur:
                return host.intent(cur, e, authorize=lambda cursor, original: original.route)

        freeze = self.trace.call('ledger.freeze_replay', lambda: replay(e.job_id),
                                 lambda row: dict(result_category=row.reason, result_count=len(row.entries)))
        self.assertTrue(freeze.replayed)
        self.assertFalse(freeze.posted)
        self.assertEqual(freeze.entries, (history['items'][1],))
        reject('ledger.freeze_conflict', lambda: replay(uuid4().hex), ledger.LedgerError, 'credit_key_conflict')
        reject('direct.stale_intent', stale, OperationError, 'direct_identity_conflict')
        retained = self.trace.call('credit.read_order', order,
                                   lambda row: dict(result_category='retained', result_count=len(row['items'])))

        def identity():
            self.assertEqual(retained, statement)
            self.assertEqual(self.fixture.audit(), facts)
            with tx() as cur:
                self.assertEqual(ledger.history(cur, e.owner_id, limit=4), history)
                self.assertEqual(host.pending_costs(cur, e.route.account_scope), pending)
            original, = [row for row in pending if row['job_id'] == e.job_id]
            self.assertEqual(original['submission_trace'], self.original.submission_trace)
            return dict(matched_count=len(retained['items']))

        def transitions():
            self.assertEqual([call['name'] for call in self.trace.calls if call['outcome'] == 'failed'],
                             ['conversation.delete_active', 'ledger.freeze_conflict', 'direct.stale_intent'])
            self.assertFalse(conversation_deletion.process_one())
            return dict(result_count=batches)

        self.trace.assertion('original_identity_preserved', identity)
        self.trace.assertion('dedicated_tools_first', transitions)
        self.trace.assertion('no_duplicate_side_effects', self.once)


if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            for name in ('schema.sql', 'material_schema.sql', 'provider_cost_schema.sql'):
                for statement in (ROOT / 'shared' / name).read_text().split(';'):
                    if statement.strip():
                        cur.execute(statement)
        unittest.main()
