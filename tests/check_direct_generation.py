"""Run an isolated host step with real SQL, immutable storage and decoded media."""
import asyncio
from base64 import b64encode
from dataclasses import replace
from decimal import Decimal
from itertools import islice
from urllib.parse import urlsplit
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'edit-worker')]

from check_direct_execution import isolated_schema, tx, expire, takeover
from direct_generation import advance
from shared import credit_ledger as ledger, db, direct_execution as host, direct_order
from shared.credit_pricing import CreditPolicy
from shared.direct_inputs import InputScope
from shared.direct_plan import Plan
from shared.errors import OperationError
from shared.media_reconciliation import CANDIDATE_POLICIES, direct_reader
from shared.media_routes import ApprovedQuote, RouteChoice, RouteRegistry, RouteAccess
from shared.objects import ObjectStore
from test_direct_media_adapters import adapter, intents, fake, URL, Response
from test_direct_outputs import generated, digest, HOSTS, response


def finalize(cur, e, receipt, ref, content_type=None):
    cur.execute("""UPDATE media_jobs SET result=%s WHERE id=%s AND lease=%s
                   AND lease_until>NOW(6) AND result IS NULL""",
                (db.encode(dict(reason=receipt.reason, ref=ref)), e.job_id, e.lease))
    if cur.rowcount != 1:
        raise db.LeaseLost()


def bind(cur, plan):
    compiled = plan.compile()
    owner, cid = plan.owner_id, plan.conversation_id
    job, lease, approval = (uuid4().hex for _ in range(3))
    role = plan.route.adapter.role
    cur.execute("INSERT INTO accounts (id,username,password_hash) VALUES (%s,%s,'unused')", (owner, owner))
    cur.execute("INSERT INTO conversations (id,owner_id,title,session_id) VALUES (%s,%s,'test',%s)",
                (cid, owner, cid))
    scope = dict(domain=role, shot_ids=[plan.target], quote_digest=compiled.quote.quote_digest)
    cur.execute("""INSERT INTO approvals
                   (id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,status,summary,scope)
                   VALUES (%s,%s,%s,'design',%s,%s,'consumed','test',%s)""",
                (approval, cid, plan.run_id, job, approval, db.encode(scope)))
    cur.execute("""INSERT INTO media_jobs (id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,
                   generation_domain,payload,status,lease,lease_until) VALUES
                   (%s,%s,%s,%s,%s,'run_generation',%s,%s,%s,'running',%s,NOW(6)+INTERVAL 1 MINUTE)""",
                (job, cid, owner, owner, plan.run_id, job, role, db.encode(dict(approval_id=approval)), lease))
    ledger.grant(cur, owner, 'grant', units=4_000_000, actor='test', evidence='fixture')
    ledger.freeze(cur, owner, 'order', approval_id=approval, job_id=job,
                  quote_digest=compiled.quote.quote_digest, items=[compiled.item])
    return host.Execution(owner_id=owner, conversation_id=cid, job_id=job, lease=lease,
                          order_key='order', target=plan.target, approved=ApprovedQuote(compiled.quote, approval),
                          input_digest=compiled.quote.scope_digest)


class Generation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.png = generated('png')
        cls.video = generated('mp4', '864x496', frames=96)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=ROOT / '.data'))).resolve()
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET=''))
        self.enterContext(patch('shared.direct_inputs.DATA', self.root))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.owner, self.cid = uuid4().hex, uuid4().hex
        self.api_id = uuid4().hex

    def reference(self):
        rel = 'runs/run1/generated/d1_v1.png'
        path = self.root / rel
        path.parent.mkdir(parents=True)
        path.write_bytes(self.png)
        state = dict(run_id='run1', design_image_stage=[dict(design_id='d1', takes=[
            dict(take_id='d1_v1', version=1, local_path=str(path))])])
        parent = dict(id=self.cid, owner_id=self.owner, workspace={rel: dict(sha256=digest(self.png), size=len(self.png))})
        scope = InputScope.from_parent(parent, owner_id=self.owner, conversation_id=self.cid)
        bound = scope.take(state, run_id='run1', kind='image', item_id='d1',
                           take_id='d1_v1', version=1, root=self.root)
        return asyncio.run(scope.async_load(bound, max_bytes=1_316_572, deadline=monotonic()+10, root=self.root))

    def start(self, name='openai-image', *, edit=False, index=None):
        route = replace(adapter(name).route, reconciliation=CANDIDATE_POLICIES[name])
        sample = (next(i for i in intents(name) if bool(i.reference_png) == edit)
                  if index is None else tuple(intents(name))[index])
        edit = bool(sample.reference_png)
        role = route.adapter.role
        policy = CreditPolicy(unit_weight=75 if role == 'video' else 300, reference_weight=10 if edit else 0, minimum=0)
        self.plan = Plan(owner_id=self.owner, conversation_id=self.cid, run_id='run1', target='one', revision=1,
                         route=route, selection_revision=3, intent=replace(sample, reference_png=None),
                         policy=policy, ttl_seconds=120, reference=self.reference() if edit else None)
        with tx() as cur:
            self.e = bind(cur, self.plan)
        self.choice = RouteChoice(role=role, selection_revision=3, explicit=route.ref)
        self.registry = RouteRegistry(adapters=(route.adapter,), routes=(route,), limit=1,
                                      reconcilers=(direct_reader(route),), access=(RouteAccess(route, 'probe', True, True, True),))
        self.post = fake(dict(id=self.api_id) if role == 'video' else dict(
            data=[dict(b64_json=b64encode(self.png).decode())], output_format='png', size='1024x1024',
            quality='low', usage=dict(input_tokens=1043, output_tokens=196, input_tokens_details=dict(
                image_tokens=1024, text_tokens=19, cached_tokens=True, arbitrary=4))))

    def step(self, transport=None, **kwargs):
        return asyncio.run(self.advance(transport, **kwargs))

    async def advance(self, transport=None, **kwargs):
        loop_thread = get_ident()

        def worker_tx():
            self.assertNotEqual(get_ident(), loop_thread)
            return tx()

        options = dict(authority=lambda cur, e: (self.choice, self.e.approved.quote), registry=self.registry,
                       transport=transport or self.post, store=self.store, root=self.root, deadline=monotonic()+20,
                       allowed_hosts=HOSTS, finalize=finalize, transaction=worker_tx)
        return await advance(self.e, self.plan, **{**options, **kwargs})

    def audit(self):
        with tx() as cur:
            return direct_order.audit_item(cur, self.owner, 'order', 'one')

    def stages(self):
        with tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' "
                        "AND ref_id=%s AND is_deleted=0 AND kind='job.progress' ORDER BY seq LIMIT 20",
                        (self.cid, self.e.job_id))
            return [db.decode(row['payload'])['stage'] for row in cur.fetchall()]

    def test_honest_sync_stages_and_delivery(self):
        self.start()
        self.step()
        self.assertEqual(self.stages(), ['provider_waiting_response', 'artifact_pending'])
        self.assertTrue(self.step().receipt.can_publish)
        self.assertEqual(self.stages(), ['provider_waiting_response', 'artifact_pending',
                                         'artifact_verifying', 'publishing'])
        self.assertEqual(self.post.send.call_count, 1)

    def test_honest_video_stages(self):
        self.start('ark-video')
        self.step()
        self.assertEqual(self.stages(), ['provider_submitting', 'provider_accepted'])
        self.step(fake(dict(id=self.api_id, status='running')))
        self.assertEqual(self.stages()[-1], 'provider_waiting')
        self.assertEqual(self.post.send.call_count, 1)

    def test_recover_publication_and_input(self):
        self.start(edit=True)
        self.assertEqual(self.step().attempt.state, 'completed')
        with tx() as cur:
            self.e = takeover(cur, self.e)
            cur.execute('SELECT diagnostics FROM direct_execution_bindings WHERE job_id=%s AND target=%s',
                        (self.e.job_id, self.e.target))
            metadata = db.decode(cur.fetchone()['diagnostics'])
            self.assertNotIn('usage_succeeded', metadata)
            self.assertEqual(metadata['provider_reported']['succeeded']['fields'], {
                'usage.input_tokens':1043, 'usage.output_tokens':196,
                'usage.input_tokens_details.image_tokens':1024, 'usage.input_tokens_details.text_tokens':19})

        def crash(*args):
            finalize(*args)
            raise RuntimeError('publication interrupted')

        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            self.step(finalize=crash)
        self.assertEqual(self.audit()['credits']['frozen_units'], 3_100_000)
        self.assertTrue(self.step(recovery_only=True).receipt.can_publish)
        self.assertFalse(self.step().receipt.can_publish)
        self.assertEqual(self.post.send.call_count, 1)
        self.assertEqual(self.audit()['credits']['bearer'], 'user')
        with tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s', (self.e.job_id,))
            ref = db.decode(cur.fetchone()['result'])['ref']
        self.assertEqual(ref['sha256'], digest(self.png))
        self.assertEqual((self.store.local / self.store.key(ref)).read_bytes(), self.png)

    def test_timeout_late_cost_and_reversal(self):
        self.start()
        self.post.send.side_effect = TimeoutError()
        with patch('shared.direct_media.report'):
            self.assertEqual(self.step().attempt.state, 'unknown')
        self.assertEqual(self.step().attempt.state, 'unknown')
        self.assertEqual(self.post.send.call_count, 1)
        with tx() as cur:
            expire(cur, self.e)
        self.assertEqual(self.step().receipt.reason, 'expired')
        self.assertIsNone(self.audit()['platform_cost'])
        with tx() as cur:
            host.observe(cur, self.e, host.Result('completed'))
        with self.assertRaises(OperationError), tx() as cur:
            host.record_cost(cur, self.e, provider='provider', account_scope='another.account',
                             request=self.e.request, task_id=None, evidence='bad', kind='charge',
                             amount='1', unit='CNY')
        for kind, value, net in [('estimate', '1', None), ('charge', '2', 2),
                                 ('reverse', '0.5', Decimal('1.5')), ('reverse', '1.5', 0)]:
            with tx() as cur:
                host.record_cost(cur, self.e, provider='provider', account_scope='account',
                                 request=self.e.request, task_id=None,
                                 evidence='bill.' + kind + value, kind=kind, amount=value, unit='CNY')
            facts = self.audit()
            self.assertEqual((facts['provider'], facts['delivery']), ('completed', 'not_delivered'))
            self.assertEqual((facts['credits']['difference_units'], facts['credits']['net_units']), (3_000_000, 0))
            self.assertEqual((facts['credits']['bearer'], facts['credits']['reason']), ('platform', 'expired'))
            self.assertEqual(facts['platform_cost'], net)
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, self.owner)['available_units'], 4_000_000)
            self.assertNotIn('cost', direct_order.customer_item(cur, self.owner, 'order', 'one'))
        self.assertFalse(self.step().receipt.posted)

    def test_reject_changed_selection_or_material(self):
        self.start(edit=True)
        self.choice = replace(self.choice, selection_revision=4)
        with self.assertRaises(OperationError):
            self.step()
        self.plan = replace(self.plan, reference=replace(self.plan.reference, data=b'bad'))
        with self.assertRaises(ValueError):
            self.step()
        self.post.send.assert_not_called()
        self.assertEqual(self.audit()['provider'], 'not_sent')

    def test_cancel_before_intent(self):
        self.start()
        with tx() as cur:
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (self.e.job_id,))
        self.assertEqual(self.step().receipt.reason, 'cancelled_before_send')
        self.assertFalse(self.step().receipt.posted)
        self.assertEqual(self.audit()['credits']['bearer'], 'none')
        self.post.send.assert_not_called()

    def test_cancel_http_wait_does_not_reissue(self):
        self.start()

        async def interrupt():
            loop = asyncio.get_running_loop()
            sent = asyncio.Event()

            async def blocked(route, request):
                self.assertIs(asyncio.get_running_loop(), loop)
                self.assertEqual(request.method, 'POST')
                sent.set()
                await asyncio.Future()

            self.post.send.side_effect = blocked
            task = asyncio.create_task(self.advance())
            await asyncio.wait_for(sent.wait(), timeout=3)
            # The same loop can service a second step while HTTP is pending.
            prior = await asyncio.wait_for(self.advance(recovery_only=True), timeout=3)
            self.assertFalse(prior.attempt.fresh)
            self.assertEqual(prior.attempt.state, 'submitting')
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            return prior.attempt

        original = asyncio.run(interrupt())
        with tx() as cur:
            self.e = takeover(cur, self.e)
        prior = self.step(recovery_only=True)
        self.assertEqual(prior.attempt.state, 'unknown')
        self.assertEqual(prior.attempt.submission_trace, original.submission_trace)
        self.assertEqual(prior.reconciliation, 'unsupported')
        self.assertEqual(self.audit()['credits']['frozen_units'], 3_000_000)
        self.post.send.assert_awaited_once()

    def test_cancel_task_query_and_download_preserves_original(self):
        self.start('ark-video')
        accepted = self.step().attempt
        query = fake(dict(id=self.api_id, status='succeeded', content=dict(video_url=URL)))

        async def interrupt(operation):
            started = asyncio.Event()

            async def pause(*args, **kwargs):
                started.set()
                await asyncio.Future()

            operation.side_effect = pause
            task = asyncio.create_task(self.advance(query, recovery_only=True))
            await asyncio.wait_for(started.wait(), timeout=3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(interrupt(query.send))
        self.assertEqual(self.audit()['provider'], 'accepted')
        query.send.side_effect = None
        completed = self.step(query, recovery_only=True)
        self.assertEqual(completed.attempt.accepted, accepted.accepted)
        self.assertEqual(completed.attempt.state, 'completed')
        with patch('shared.direct_outputs.download') as network:
            asyncio.run(interrupt(network))
        self.assertFalse(list(self.root.glob('direct-collect-*')))
        self.assertEqual(self.audit()['credits']['frozen_units'], 3_000_000)
        with patch('shared.direct_outputs.download') as network:
            response(network, self.video, 'video/mp4')
            self.assertTrue(self.step(recovery_only=True).receipt.can_publish)
        self.post.send.assert_awaited_once()
        self.assertEqual(query.send.await_count, 2)
        self.assertTrue(all(call.args[1].method == 'GET' for call in query.send.await_args_list))

    def test_query_deadline_retains_acceptance_and_diagnostic(self):
        self.start('ark-video')
        prior = self.step().attempt
        query = fake({})

        async def stall(*args):
            await asyncio.Future()

        query.send.side_effect = stall
        observed = self.step(query, recovery_only=True, deadline=monotonic()+0.5)
        self.assertEqual(observed.attempt.accepted, prior.accepted)
        self.assertEqual(observed.attempt.incident.transport_issue, 'timeout')
        self.assertEqual(self.audit()['provider'], 'accepted')
        self.post.send.assert_awaited_once()
        query.send.assert_awaited_once()

    def test_cancel_during_local_archive_drains_original_observation(self):
        from shared.direct_archive import archive_result

        self.start()

        async def interrupt():
            loop = asyncio.get_running_loop()
            started, resume = asyncio.Event(), Event()
            loop_thread = get_ident()

            def pause(*args, **kwargs):
                self.assertNotEqual(get_ident(), loop_thread)
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(resume.wait(timeout=3))
                return archive_result(*args, **kwargs)

            with patch('shared.direct_archive.archive_result', side_effect=pause):
                task = asyncio.create_task(self.advance())
                try:
                    await asyncio.wait_for(started.wait(), timeout=3)
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                finally:
                    resume.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(interrupt())
        self.assertFalse(list(self.root.glob('direct-receipt-*')))
        self.assertEqual(self.audit()['provider'], 'completed')
        self.assertTrue(self.step(recovery_only=True).receipt.can_publish)
        self.post.send.assert_awaited_once()

    def test_no_second_submission_after_archive_failure(self):
        self.start()
        with patch('shared.direct_archive.archive_result', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.step()
        prior = self.step().attempt
        self.assertEqual(prior.state, 'completed')
        self.assertIsNone(prior.result_ref)
        self.assertEqual(self.post.send.call_count, 1)
        with tx() as cur:
            expire(cur, self.e)
        self.assertEqual(self.step().receipt.reason, 'expired')
        self.assertEqual(self.audit()['credits']['bearer'], 'platform')

    def test_original_rejection_without_replay(self):
        self.start()
        denial = fake(dict(error=dict(code='invalid_value', message='invalid size')), 400)
        self.assertEqual(self.step(denial).attempt.state, 'rejected')
        self.assertEqual(self.step().receipt.reason, 'provider_failed')
        self.assertEqual(self.audit()['credits']['net_units'], 0)
        self.post.send.assert_not_called()
        self.assertEqual(denial.send.call_count, 1)

    def test_accepted_video_cancel_unsupported(self):
        self.start('ark-video')
        self.assertEqual(self.step().attempt.state, 'accepted')
        with tx() as cur:
            self.e = takeover(cur, self.e)
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (self.e.job_id,))
        query = fake(dict(id=self.api_id, status='succeeded', content=dict(video_url=URL)))
        observed = self.step(query, recovery_only=True)
        self.assertTrue(observed.attempt.cancel_requested)
        self.assertEqual(observed.receipt.reason, 'cannot_cancel')
        with patch('shared.direct_outputs.download') as network:
            response(network, self.video, 'video/mp4')
            self.assertTrue(self.step().receipt.can_publish)
        self.assertEqual(self.post.send.call_count, 1)
        self.assertEqual(query.send.call_count, 1)
        self.assertEqual(query.send.call_args.args[1].method, 'GET')
        self.assertEqual(self.audit()['credits']['net_units'], 3_000_000)


def replay_case(case, row):
    from check_media_probe_evidence import fixture
    from shared.direct_bills import inspect

    def replay(self):
        from shared.direct_archive import restore_result
        root = EVIDENCE
        alias, codec, _, _, seconds, _, expected = row
        name = {'G1': 'openai-image', 'A1': 'ark-image', 'A2': 'ark-video', 'H1': 'happywan'}[case[:2]]
        index = {'G1.2': 1, 'G1.3': 2, 'G1.4': 3, 'G1.5': 4, 'A1-T2': 1, 'A1-E1': 2}.get(case, 0)
        if case in ('G1.2', 'A1-E1'):
            self.png = fixture(root, 'gpt/artifact', 1_316_572).read_bytes()
        self.start(name, index=index)
        self.post.send.return_value = Response(200, fixture(root, alias + '/receipt', 24_000_000).read_bytes())
        step = self.step()
        queries = sorted(islice((root / alias).glob('query*'), 66))
        self.assertLessEqual(len(queries), 65)
        for q in queries:
            query = fake({})
            query.send.return_value = Response(200, fixture(root, alias + '/' + q.name, 1_000_000).read_bytes())
            step = self.step(query, recovery_only=True)
            self.assertEqual(query.send.call_args.args[1].method, 'GET')
        self.assertEqual(step.attempt.state, 'completed')
        with tx() as cur:
            report = inspect(cur, self.e.route.account_scope, step.attempt.submission_trace)
        self.assertEqual(report['cost']['state'], 'unknown')
        self.assertEqual(set(report['provider_reported']), {'succeeded'})
        complete = report['provider_reported']['succeeded']
        self.assertEqual(complete['source'], 'query' if queries else 'submit')
        self.assertGreater(complete['observed_at_us'], 0)
        snapshot = complete['fields']
        if case == 'H1-T1':
            self.assertEqual(snapshot, {'usage.duration':2, 'usage.input_video_duration':0,
                                        'usage.output_video_duration':2, 'usage.SR':480,
                                        'usage.video_count':1, 'usage.fps':24})
        elif case == 'A2-T1':
            self.assertEqual(snapshot, {'duration':4, 'usage.completion_tokens':40594, 'usage.total_tokens':40594})
        elif case.startswith('A1'):
            self.assertEqual(snapshot['usage.generated_images'], 1)
            self.assertEqual(snapshot['usage.input_images'], int(case == 'A1-E1'))
        elif case.startswith('G1'):
            self.assertIn('usage.total_tokens', snapshot)
            if case == 'G1.2':
                self.assertEqual(snapshot['usage.input_tokens_details.image_tokens'], 1024)
        raw = fixture(root, alias + '/artifact', 50_000_000).read_bytes()
        result = restore_result(self.store, self.root, step.attempt, deadline=monotonic()+10)
        if case == 'H1-T1':
            self.assertEqual(dict(result.usage)['output_video_duration'], 2)
            self.assertEqual(dict(result.usage)['sr'], 480)
        if case == 'G1.2':
            self.assertEqual(dict(result.usage)['input_image_tokens'], 1024)
        with patch('shared.direct_outputs.download') as mock:
            response(mock, raw, 'video/mp4' if seconds else 'image/jpeg')
            # The only transport here is a local fixture. No live allow list is derived.
            hosts = frozenset() if codec == 'png' else frozenset([urlsplit(result.artifact).hostname])
            self.assertTrue(self.step(allowed_hosts=hosts, recovery_only=True).receipt.can_publish)
            self.assertEqual(mock.call_count, int(codec != 'png'))
        self.assertEqual(self.post.send.call_count, 1)
        self.assertEqual(self.audit()['cost']['state'], 'unknown')
        with tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s', (self.e.job_id,))
            ref = db.decode(cur.fetchone()['result'])['ref']
        self.assertEqual(ref, dict(sha256=expected, size=len(raw)))

    return replay


if __name__ == '__main__':
    if '--evidence-root' in sys.argv:
        from check_media_probe_evidence import FILES
        arg = sys.argv.index('--evidence-root')
        EVIDENCE = Path(sys.argv.pop(arg + 1)).resolve(strict=True)
        sys.argv.pop(arg)
        for case, data in FILES.items():
            if case != 'PVT1':  # No raw HTTP envelope in this fixture.
                setattr(Generation, 'test_replay_' + case, replay_case(case, data))

    with isolated_schema(), patch.dict(os.environ, XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE="20"):
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
        unittest.main()
