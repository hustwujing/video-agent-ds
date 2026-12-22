"""Real HTTPS loss and SIGKILL against loopback only, with disposable MySQL.

One case stops at the first HTTP write after TLS negotiation. In the others
the relay gets a complete request. Only the observer knows which bytes arrived.
"""
import asyncio
from contextlib import contextmanager, closing
from dataclasses import replace
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import multiprocessing
import os
from pathlib import Path
import re
import signal
import ssl
import subprocess
import tempfile
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts.real_machine_hooks import DirectToolEvidence
import check_direct_generation as fixture
import check_credit_ledger
from check_direct_execution import tx, isolated_schema, expire
from direct_generation import advance
from shared import telemetry, db, direct_execution as host, direct_order, media
from shared.direct_media import Result
from shared.direct_media_http import HTTPS
from shared.media_reconciliation import CANDIDATE_POLICIES, direct_reader
from shared.media_routes import AcceptedRequest, RouteChoice, RouteRegistry, RouteAccess
from shared.objects import ObjectStore
from test_direct_media_adapters import adapter, intents


class _Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def body(self):
        size = int(self.headers['Content-Length'])
        if not 0 < size < 16384:
            raise ValueError('bad fixture request')
        self.connection.settimeout(3)
        body = self.rfile.read(size)
        if len(body) != size or json.loads(body)['duration'] != 4:
            raise ValueError('incomplete fixture request')
        return body

    def reply(self, data):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Provider(_Endpoint):
    def do_POST(self):
        self.server.posts.append(self.body())
        self.reply(json.dumps({'id': self.server.identity}).encode())


class _Relay(_Endpoint):
    def handle(self):
        if not self.server.before_write:
            return super().handle()
        # Observe the TLS application stream independently of HTTP parsing.
        self.connection.settimeout(10)
        self.server.connected.set()
        try:
            first = self.rfile.read(1)
        except (ConnectionResetError, ssl.SSLEOFError):
            first = b''
        self.server.first_bytes.append(first)
        self.server.closed.set()

    def do_POST(self):
        relay = self.server
        data = self.body()
        relay.posts.append(data)
        if relay.forward:
            with closing(HTTPConnection(*relay.origin, timeout=3)) as upstream:
                upstream.request('POST', self.path, body=data)
                with upstream.getresponse() as response:
                    relay.receipt = json.loads(response.read(512))
        relay.delivered.value = len(relay.posts)
        relay.ready.set()
        if relay.stall:
            # Hold the acknowledgement until the client deadline or SIGKILL.
            relay.release.wait(timeout=12)
        self.close_connection = True


@contextmanager
def endpoint(handler, context=None):
    with HTTPServer(('127.0.0.1', 0), handler) as server:
        server.posts = []
        server.release = Event()
        server.ready = Event()
        if context:
            server.socket.settimeout(3)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join(timeout=3)


@contextmanager
def queue_tx():
    with tx() as cur:
        cur.changed_conversations = set()
        yield cur


def claim():
    with patch.object(db, 'tx', queue_tx):
        return media.claim('generation', admission=False)


@contextmanager
def first_write_gate(port, recovering, gate):
    """Child only. Never delegate the intercepted write, even on harness timeout."""
    if gate is None:
        yield
        return
    ready, entered = gate
    send = HTTPS.send
    attempts = 0

    async def once(client, route, request):
        nonlocal attempts
        attempts += 1
        if recovering or attempts != 1 or request.method != 'POST':
            raise AssertionError('unexpected transport call')
        return await send(client, route, request)

    def stop(writer, data):
        entered.value += 1
        if (recovering or entered.value != 1 or writer.get_extra_info('peername') != ('127.0.0.1', port)
                or not writer.get_extra_info('ssl_object')
                or not data.startswith(b'POST /contents/generations/tasks HTTP/1.1\r\n')):
            raise AssertionError('unexpected HTTP write')
        telemetry.event('direct.before_first_http_byte', operation='direct.submit', request_sent=0)
        ready.set()
        # The parent verifies committed state on an independent SQL connection,
        # then terminates this disposable worker. No wait in production code.
        Event().wait(timeout=15)
        raise AssertionError('missing SIGKILL before HTTP write')

    with patch.object(HTTPS, 'send', once), patch.object(asyncio.StreamWriter, 'write', stop):
        yield
    if recovering and attempts:
        raise AssertionError('recovery attempted a transport call')


def worker(database, e, plan, directory, port, recovering, seconds, scope, delivered, log_path, gate):
    # Keep the original structured events and add the controlled relay boundary
    # at the time of failure. The runner independently collects stderr.
    def correlate(record):
        data = json.loads(record.getMessage())
        if data['event'] in ('media.transport_failed', 'media.provider.error'):
            if data['event'] == 'media.transport_failed':
                data.setdefault('error_code', data['error_type'])
            data.update(injection_point=scope['case'], submit_count=delivered.value)
            data.setdefault('error_phase', 'submission')
            data.setdefault('reason', data['error_code'])
        record.msg = telemetry.packed({**scope, **data})
        return True

    telemetry.configure()
    telemetry.log.addFilter(correlate)
    telemetry.log.addHandler(logging.FileHandler(log_path, mode='x'))
    with first_write_gate(port, recovering, gate):
        run_worker(database, e, plan, directory, port, recovering, seconds)


def run_worker(database, e, plan, directory, port, recovering, seconds):
    if not re.fullmatch('xiaobai_claim_check_credits_[a-f0-9]{16}', database):
        raise RuntimeError('isolated MySQL required')
    check_credit_ledger.DATABASE = database
    if recovering:
        job = claim()
        if not job or job['id'] != e.job_id or not job['recovering'] or job['lease'] == e.lease:
            raise RuntimeError('expected a new continuation lease')
        e = replace(e, lease=job['lease'])
    store = ObjectStore()
    store.local = directory / 'objects'
    route = e.route
    registry = RouteRegistry(adapters=(route.adapter,), routes=(route,), limit=1,
                             reconcilers=(direct_reader(route),), access=(RouteAccess(route, 'probe', True, True, True),))
    choice = RouteChoice(role='video', selection_revision=3, explicit=route.ref)
    deadline = monotonic() + seconds
    transport = HTTPS(route, 'https://probe.invalid', 'fixture', deadline)
    with patch('shared.direct_media_http._address', return_value='127.0.0.1'), \
            patch('shared.direct_media_http._HTTPS_PORT', port):
        result = asyncio.run(advance(
            e, plan, authority=lambda cur, original: (choice, e.approved.quote),
            registry=registry, transport=transport, store=store, root=directory,
            deadline=deadline, allowed_hosts=frozenset(), finalize=fixture.finalize, transaction=tx,
        ))
    if recovering and result.reconciliation != 'unsupported':
        raise RuntimeError('no verified submission lookup for this route')
    if not result.attempt or result.attempt.fresh:
        raise RuntimeError('missing durable observation')


class Loss(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = fixture.ROOT / '.data'
        root.mkdir(exist_ok=True)
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=root))).resolve()
        cert, key = cls.root / 'cert.pem', cls.root / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=probe.invalid', '-addext', 'subjectAltName=DNS:probe.invalid',
                        '-keyout', str(key), '-out', str(cert)], timeout=10, check=True, stderr=subprocess.PIPE)
        cls.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.tls.load_cert_chain(cert, key)
        cls.enterClassContext(patch.dict(os.environ, SSL_CERT_FILE=str(cert), XIAOBAI_BOS_BUCKET=''))

    def start(self, e, plan, relay, *, recovering=False, seconds=6):
        child = multiprocessing.get_context('spawn').Process(
            target=worker, args=(check_credit_ledger.DATABASE, e, plan, self.root, relay.server_port,
                                 recovering, seconds, relay.scope, relay.delivered,
                                 self.root / (e.job_id + str(recovering)), relay.before_write))
        child.start()

        def cleanup():
            if child.is_alive():
                child.kill()
            child.join(timeout=4)
            child.close()

        self.addCleanup(cleanup)
        return child

    def exercise(self, *, forward, kill, before_write=False):
        plan = fixture.Plan(owner_id=uuid4().hex, conversation_id=uuid4().hex, run_id='run1', target='one',
                            revision=1, route=replace(adapter('ark-video').route,
                                                      reconciliation=CANDIDATE_POLICIES['ark-video']),
                            selection_revision=3,
                            intent=next(intents('ark-video')), ttl_seconds=120,
                            policy=fixture.CreditPolicy(unit_weight=75, reference_weight=0, minimum=0))
        with tx() as cur:
            e = fixture.bind(cur, plan)
            cur.execute('UPDATE media_jobs SET root_turn_id=turn_id,root_queued_at=1 WHERE id=%s', (e.job_id,))
            cur.execute("INSERT INTO media_owner_usage(owner_id,running_count) VALUES(%s,1)", (e.owner_id,))
            cur.execute("""INSERT INTO media_owner_queue(category,owner_id,running_count)
                           VALUES('generation',%s,1)""", (e.owner_id,))
            cur.execute("""INSERT INTO media_job_queue(job_id,category,owner_id,state,next_at,lease_token,lease_until)
                           VALUES(%s,'generation',%s,'leased',NOW(6),%s,NOW(6)+INTERVAL 1 MINUTE)""",
                        (e.job_id, e.owner_id, e.lease))

        trace = self.enterContext(DirectToolEvidence(
            self._testMethodName, dict(execution_id=uuid4().hex, job_id=e.job_id)))

        def launch(recovering):
            return trace.call('direct.recover' if recovering else 'direct.submit',
                lambda: self.start(e, plan, relay, recovering=recovering,
                                   seconds=6 if recovering else (10 if kill else 1.5)),
                lambda child: dict(result_category='spawned', resource_count=int(child.pid is not None)))

        def audit():
            with tx() as cur:
                return direct_order.audit_item(cur, e.owner_id, e.order_key, e.target)

        def reservation(cur):
            cur.execute('SELECT pk_id,request_key,task_id,unconfirmed_until FROM provider_attempts '
                        'WHERE job_id=%s LIMIT 2', (e.job_id,))
            row, = cur.fetchall()
            self.assertEqual(row['request_key'], e.request)
            self.assertIsNone(row['task_id'])
            self.assertIsNotNone(row['unconfirmed_until'])
            return row

        with endpoint(_Provider) as vendor, endpoint(_Relay, self.tls) as relay:
            relay.scope = dict(case=self._testMethodName, **trace.identities)
            ctx = multiprocessing.get_context('spawn')
            relay.delivered = ctx.Value('i', 0)
            relay.before_write = (ctx.Event(), ctx.RawValue('i', 0)) if before_write else None
            relay.first_bytes, relay.connected, relay.closed = [], Event(), Event()
            vendor.identity = uuid4().hex
            relay.origin = vendor.server_address
            relay.forward = forward
            relay.stall = kill or forward
            first = launch(False)
            checkpoint = relay.before_write[0] if before_write else relay.ready
            self.assertTrue(checkpoint.wait(timeout=6))
            before = audit()
            self.assertEqual(before['credits']['frozen_units'], 3_000_000)
            if before_write:
                self.assertTrue(relay.connected.wait(timeout=3))
                self.assertEqual((before['provider'], before['attempt_state']), ('submitting', 'submitting'))
                self.assertEqual(before['credits']['stage'], 'provider_submitting')
                self.assertEqual(before['cost']['state'], 'unknown')
                with tx() as cur:
                    pending = host.pending_costs(cur, e.route.account_scope)
                    slot = reservation(cur)
                    original, = [r for r in pending if r['job_id'] == e.job_id]
                self.assertEqual(original['target'], e.target)
                self.assertTrue(original['submission_trace'])
            if kill:
                self.assertEqual(before['provider'], 'submitting')
                self.assertTrue(first.is_alive())
                first.kill()
            first.join(timeout=6)
            self.assertEqual(first.exitcode, -signal.SIGKILL if kill else 0)
            if before_write:
                self.assertTrue(relay.closed.wait(timeout=4))
                self.assertEqual(relay.first_bytes, [b''])
                telemetry.event('direct.child_exit', operation='direct.submit', injection_point=self._testMethodName,
                                error_code='prewrite_worker_killed', error_phase='execution',
                                reason='prewrite_worker_killed', exit_code=first.exitcode,
                                submit_count=len(relay.posts), actual_bytes=len(relay.first_bytes[0]))
            relay.release.set()
            state = 'submitting' if kill else 'unknown'
            stopped = audit()
            self.assertEqual((stopped['provider'], stopped['attempt_state']), (state, state))
            self.assertIsNone(claim())  # Old lease still valid.
            with tx() as cur:
                cur.execute('UPDATE media_jobs SET lease_until=NOW(6) WHERE id=%s', (e.job_id,))
                cur.execute('UPDATE media_job_queue SET lease_until=NOW(6) WHERE job_id=%s', (e.job_id,))
            second = launch(True)
            second.join(timeout=8)
            self.assertEqual(second.exitcode, 0)
            for recovering in (False, True):
                path = self.root / (e.job_id + str(recovering))
                self.assertLess(path.stat().st_size, 256 * 1024)
                for line in path.read_bytes().splitlines(keepends=True):
                    trace.collector.feed('process_output', line)
            self.assertIsNone(claim())

            def submissions():
                if before_write:
                    # One intercepted write across both workers, no second TLS request.
                    self.assertEqual(relay.before_write[1].value, 1)
                    self.assertEqual(relay.first_bytes, [b''])
                self.assertEqual(len(relay.posts), 0 if before_write else 1)
                self.assertEqual(vendor.posts, relay.posts if forward else [])
                return dict(submit_count=len(relay.posts), matched_count=len(vendor.posts))

            trace.assertion('no_duplicate_side_effects', submissions)
            state = 'unknown'
            expected = dict(before['credits'], stage='provider_unconfirmed',
                            stage_message='生成结果尚未确认，请勿重复提交')
            self.assertEqual(audit(), {**before, 'provider': state, 'attempt_state': state, 'credits': expected})
            with tx() as cur:
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' "
                            "AND ref_id=%s AND kind='job.progress' AND is_deleted=0 ORDER BY seq LIMIT 3",
                            (e.conversation_id, e.job_id))
                stages = [db.decode(event['payload'])['stage'] for event in cur.fetchall()]

            def transitions():
                self.assertEqual(stages, ['provider_submitting', 'provider_unconfirmed'])
                return dict(matched_count=len(stages))

            trace.assertion('dedicated_tools_first', transitions)
            with self.assertRaises(db.LeaseLost), tx() as cur:
                host.settle(cur, e, evidence='stale')
            with tx() as cur:
                cur.execute('SELECT lease FROM media_jobs WHERE id=%s', (e.job_id,))
                next_e = replace(e, lease=cur.fetchone()['lease'])
                current = host.intent(cur, next_e, authorize=None, recovery_only=True)
                self.assertFalse(current.fresh)
                self.assertIsNone(current.accepted)
                if before_write:
                    self.assertEqual(reservation(cur), slot)
                    self.assertEqual(current.submission_trace, original['submission_trace'])
                    self.assertEqual(current.state, 'unknown')
                    self.assertFalse(current.settlement_due)
                if not kill:
                    diagnostic = current.incident.for_agent(current.scope)
                    self.assertEqual(diagnostic['untrusted_diagnostic']['transport_issue'],
                                     'timeout' if forward else 'transport_failed')
                    self.assertNotIn('transport_issue', diagnostic['error'])
                expire(cur, e)
                release = host.settle(cur, next_e, evidence='expired')
                self.assertEqual(release.reason, 'expired')
                fixture.finalize(cur, next_e, release, None)
            if forward:
                # Simulated later proof from the original provider. The worker
                # cannot infer this identity from a transport failure.
                accepted = AcceptedRequest(e.route, e.request, relay.receipt['id'])
                with tx() as cur:
                    host.observe(cur, e, Result('accepted', accepted=accepted))
                    host.observe(cur, e, Result('completed', accepted=accepted))
                    host.record_cost(cur, e, provider=e.route.provider, account_scope=e.route.account_scope,
                                     request=e.request, task_id=vendor.identity, evidence=uuid4().hex,
                                     kind='charge', amount='2', unit='CNY')
            after = audit()
            with tx() as cur:
                pending = host.pending_costs(cur, e.route.account_scope)
                self.assertEqual(e.job_id in {row['job_id'] for row in pending}, not forward)
                if before_write:
                    self.assertEqual(reservation(cur), slot)
                    self.assertEqual([r for r in pending if r['job_id'] == e.job_id], [original])
                    self.assertEqual((after['cost']['state'], after['cost']['net']), ('unknown', None))
            self.assertEqual(after['delivery'], 'not_delivered')
            # Only the credit hold expired. The original provider slot did not.
            final = 'completed' if forward else state
            self.assertEqual((after['provider'], after['attempt_state']), (final, final))
            self.assertEqual(after['platform_cost'], 2 if forward else None)
            self.assertEqual(after['credits']['net_units'], 0)
            self.assertEqual(after['credits']['released_units'], 3_000_000)
            self.assertEqual(after['credits']['bearer'], 'platform')

            def identity():
                self.assertEqual(next_e.job_id, e.job_id)
                self.assertNotEqual(next_e.lease, e.lease)
                with tx() as cur:
                    self.assertEqual(fixture.ledger.balance(cur, e.owner_id)['available_units'], 4_000_000)
                    self.assertFalse(host.settle(cur, next_e, evidence='expired').posted)
                    if before_write:
                        rows = fixture.ledger.history(cur, e.owner_id, limit=4)['items']
                        self.assertEqual([(r['kind'], r['units']) for r in rows],
                                         [('release', 3_000_000), ('freeze', 3_000_000), ('grant', 4_000_000)])
                return dict(result_count=after['credits']['released_units'])

            trace.assertion('original_identity_preserved', identity)
            print(f'PASS kill={kill} gateway={len(relay.posts)} provider={len(vendor.posts)} '
                  f'recovered={state} user=0 released=300 cost={after["platform_cost"]}', flush=True)

    def test_worker_killed_before_first_http_byte(self):
        self.exercise(forward=False, kill=True, before_write=True)

    def test_connection_lost_before_receipt(self):
        self.exercise(forward=False, kill=False)

    def test_timeout_after_receipt(self):
        self.exercise(forward=True, kill=False)

    def test_killed_before_receipt(self):
        self.exercise(forward=False, kill=True)

    def test_killed_after_receipt(self):
        self.exercise(forward=True, kill=True)


if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            schema = (fixture.ROOT / 'shared/schema.sql').read_text()
            for table in ['media_job_queue', 'media_owner_usage', 'media_owner_queue']:
                cur.execute(next(s for s in schema.split(';') if f'CREATE TABLE IF NOT EXISTS {table} (' in s))
            cur.execute((fixture.ROOT / 'shared/provider_cost_schema.sql').read_text())
        unittest.main()
