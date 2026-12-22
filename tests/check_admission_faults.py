"""Real SQL admission boundaries. No credentials, transport or paid provider calls."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import sys
from threading import Barrier
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import admission_crash
from admission_fault_evidence import AdmissionEvidence
import check_direct_admission as sales
import check_priority_dispatch as priority
from shared import admission, credit_ledger as ledger, db, direct_admission, direct_execution as execution
from shared import media, provider_capacity, turns
from shared.errors import OperationError
from shared.media_routes import RouteRegistry


class Checkout(AdmissionEvidence, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        priority.PriorityDispatch.setUpClass.__func__(cls)
        cls.redis_url = cls.url

    restore_environment = classmethod(priority.PriorityDispatch.restore_environment.__func__)
    close_database = sales.Admission.close_database
    start = sales.Admission.start
    offer = sales.Admission.offer
    approve = sales.Admission.approve
    submit = sales.Admission.submit
    check_state = sales.Admission.check_state
    released = sales.Admission.released

    def setUp(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_MEDIA_RECOVERY_ONLY='',
                                     XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='6',
                                     XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE='4'))
        sales.Admission.setUp(self)

    def no_intent(self):
        with db.tx() as cur:
            for table in ('provider_attempts', 'direct_execution_bindings'):
                cur.execute('SELECT 1 FROM ' + table + ' LIMIT 1')
                self.assertIsNone(cur.fetchone(), table)

    def untouched(self, status):
        self.no_intent()
        with db.tx() as cur:
            self.assertEqual(ledger.balance(cur, self.uid), dict(available_units=100_000, frozen_units=0, version=1))
            cur.execute('SELECT status,consumed_job_id FROM approvals WHERE conversation_id=%s LIMIT 2', (self.cid,))
            self.assertEqual(list(cur.fetchall()), [] if not status else [dict(status=status, consumed_job_id=None)])
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    def test_missing_price_rejects_paid_quote(self):
        self.start()
        with self.assertRaisesRegex(ValueError, 'credit policy'):
            direct_admission.Sale.from_plans([replace(p, policy=None) for p in self.plans],
                                             self.sale.registry, self.sale.choice)
        self.untouched(None)

    def test_offer_after_director_lease_loss(self):
        self.start()
        with self.assertRaises(db.LeaseLost):
            direct_admission.request(self.cid, db.ident(), self.turn['id'], self.phase, self.sale, valid_seconds=300)
        self.untouched(None)

    def test_quote_response_lost_replays_same_expiry(self):
        self.start()
        first = self.offer()
        with db.tx() as cur:
            cur.execute("SELECT id,scope FROM approvals WHERE conversation_id=%s", (self.cid,))
            row = cur.fetchone()
            self.assertEqual(first['approval_id'], row['id'])
            self.assertEqual(db.decode(row['scope'])['direct_expires_us'] // 1000, first['quote']['expires_at'])
            cur.execute("SELECT seq FROM conversation_events WHERE kind='approval.required' LIMIT 2")
            self.assertEqual(len(cur.fetchall()), 1)
        self.assertEqual(first, self.offer())
        self.untouched('pending')

    def test_offer_event_rollback(self):
        self.start()
        with patch.object(db, 'event', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.offer()
        self.untouched(None)
        self.assertEqual(self.offer(), self.offer())
        self.untouched('pending')

    def test_cross_user_decision(self):
        self.start()
        aid = self.offer()['approval_id']
        with self.assertRaises(HTTPException) as exc:
            sales.decide(self.cid, aid, 'approved', db.ident())
        self.assertEqual(exc.exception.status_code, 404)
        self.untouched('pending')

    def test_expired_before_decision(self):
        self.start()
        aid = self.offer()['approval_id']
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_expires_us',1) WHERE id=%s", (aid,))
        with self.assertRaises(HTTPException) as exc:
            sales.decide(self.cid, aid, 'approved', self.uid)
        self.assertEqual(exc.exception.status_code, 409)
        self.assertIn('过期', exc.exception.detail)
        self.untouched('pending')

    def test_declined_cannot_reapprove(self):
        self.start()
        self.aid = self.offer()['approval_id']
        sales.decide(self.cid, self.aid, 'declined', self.uid)
        with self.assertRaises(HTTPException) as exc:
            sales.decide(self.cid, self.aid, 'approved', self.uid)
        self.assertEqual(exc.exception.status_code, 409)
        with self.assertRaisesRegex(ValueError, '确认最新方案'):
            self.submit()
        self.untouched('declined')

    def test_competing_decisions_one_continuation(self):
        self.start()
        aid = self.offer()['approval_id']
        turns.finish(self.conv, self.turn)
        gate = Barrier(2, timeout=5)

        def approve(_):
            gate.wait()
            return sales.decide(self.cid, aid, 'approved', self.uid)

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(approve, range(2))), [{'status':'approved'}] * 2)
        with db.tx() as cur:
            cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND source='approval' LIMIT 2", (self.cid,))
            self.assertEqual(len(cur.fetchall()), 1)
            cur.execute("SELECT seq FROM conversation_events WHERE kind='approval.decided' LIMIT 2")
            self.assertEqual(len(cur.fetchall()), 1)
        self.untouched('approved')

    def test_approval_enqueue_failure_rolls_back_decision(self):
        self.start()
        aid = self.offer()['approval_id']
        with patch.object(db, 'enqueue', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            sales.decide(self.cid, aid, 'approved', self.uid)
        self.untouched('pending')
        with db.tx() as cur:
            cur.execute("SELECT seq FROM conversation_events WHERE kind='approval.decided' LIMIT 1")
            self.assertIsNone(cur.fetchone())
        self.approve()

    def test_retire_expired_before_new_quote(self):
        sales.Admission.test_expired_offer_frees_capacity(self)
        self.no_intent()

    def test_insufficient_batch_rolls_back(self):
        self.start(units=15_000)
        self.approve()
        with self.assertRaises(ledger.LedgerError) as caught:
            self.submit()
        failure = caught.exception.failure
        self.assertEqual((failure.code, failure.phase), ('credit_insufficient', 'credit_settlement'))
        self.assertEqual(failure.message, '需要 2.0000 积分，可用 1.5000，还差 0.5000')
        self.check_state(0, 0)
        self.no_intent()

    def test_concurrent_same_approval(self):
        sales.Admission.test_lost_ack_and_concurrent_submit(self)
        self.no_intent()

    def contend_checkout(self, scope):
        self.start()
        self.approve()
        with db.connect() as conn, conn.cursor() as holder:
            self.assertTrue(admission._initial_lock(holder, scope, self.uid))
            with patch.dict(os.environ, XIAOBAI_DB_READ_TIMEOUT='1'), self.assertRaises(admission.Overloaded) as exc:
                self.submit()
            self.assertEqual(exc.exception.status, 503)
            self.check_state(0, 0)
            self.no_intent()
        self.assertEqual(self.submit(), self.submit())
        self.check_state(1, self.sale.batch.units)
        self.no_intent()

    def test_checkout_media_category_busy(self):
        self.contend_checkout('image_generation')

    def test_checkout_media_owner_busy(self):
        self.contend_checkout('media_owner_usage')

    def test_cancel_rollback_and_retry(self):
        sales.Admission.test_cancel_is_atomic_and_idempotent(self)

    def test_cancel_queue_competes_with_new_sale(self):
        self.competing_sale(expire=False)

    def test_expire_queue_competes_with_new_sale(self):
        self.competing_sale(expire=True)

    def competing_sale(self, *, expire):
        self.start(count=1)
        self.approve()
        first_cid, first_job = self.cid, self.submit()['job_id']
        self.closing_job = first_job
        turns.finish(self.conv, self.turn)
        self.start(count=2, existing_owner=self.uid)
        self.assertNotEqual(first_cid, self.cid)
        self.approve()
        if expire:
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET queue_deadline=NOW(6)-INTERVAL 1 MINUTE WHERE id=%s', (first_job,))
                cur.execute('UPDATE media_job_queue SET deadline=NOW(6)-INTERVAL 1 MINUTE WHERE job_id=%s', (first_job,))

        original = media.media_queue.cancel_queued
        tasks = []

        def interleave(cur, job):
            original(cur, job)
            self.assertEqual(job['id'], first_job)
            tasks.append(pool.submit(self.submit))
            # Require an actual row wait, not a sleep or a racing Future.
            # The old inversion let the new transaction pass admission and
            # wait on scheduling while holding the first transaction's next lock.
            end = monotonic() + 2
            while monotonic() < end:
                cur.execute("SELECT OBJECT_NAME FROM performance_schema.data_locks "
                            "WHERE OBJECT_SCHEMA=%s AND LOCK_STATUS='WAITING' LIMIT 2", (self.name,))
                waiting = [r['OBJECT_NAME'] for r in cur.fetchall()]
                if waiting:
                    self.assertEqual(waiting, ['queue_admission_usage'])
                    return
                if tasks[0].done():
                    tasks[0].result()
                    self.fail('Competing sale completed before the original queue transition')
                sleep(.005)
            self.fail('New sale did not wait for admission under the original queue transition')

        with ThreadPoolExecutor(max_workers=1) as pool:
            with patch.object(media.media_queue, 'cancel_queued', interleave):
                if expire:
                    self.assertIsNone(media.claim('image_generation'))
                else:
                    with db.tx() as cur:
                        self.assertEqual(media.cancel(cur, first_cid, first_job), 'cancelled')
            self.assertEqual(len(tasks), 1)
            second_job = tasks[0].result(timeout=5)['job_id']

        self.assertEqual(self.submit()['job_id'], second_job)
        self.assertNotEqual(first_job, second_job)
        with db.tx() as cur:
            cur.execute("SELECT id,status FROM media_jobs WHERE id IN (%s,%s)", (first_job, second_job))
            self.assertEqual({r['id']:r['status'] for r in cur.fetchall()},
                             {first_job: 'failed' if expire else 'cancelled', second_job: 'queued'})
            cur.execute("SELECT job_id,state FROM media_job_queue WHERE job_id IN (%s,%s)", (first_job, second_job))
            self.assertEqual({r['job_id']:r['state'] for r in cur.fetchall()}, {first_job:'done', second_job:'ready'})
            cur.execute("SELECT ready_count,running_count FROM media_owner_queue "
                        "WHERE category='image_generation' AND owner_id=%s", (self.uid,))
            self.assertEqual(cur.fetchone(), dict(ready_count=1, running_count=0))
            cur.execute("SELECT active_count FROM queue_admission_usage "
                        "WHERE category='image_generation' AND owner_id=%s", (self.uid,))
            self.assertEqual(cur.fetchone()['active_count'], 1)
            cur.execute("SELECT kind FROM credit_transactions WHERE owner_id=%s ORDER BY id LIMIT 5", (self.uid,))
            self.assertEqual([r['kind'] for r in cur.fetchall()], ['grant', 'freeze', 'release', 'freeze'])
            self.assertEqual(ledger.balance(cur, self.uid)['frozen_units'], self.sale.batch.units)
        self.no_intent()

    def test_host_amount_injection(self):
        self.start()
        self.approve()
        args = dict(approval_id=self.aid, phase=self.phase, shot_ids=list(self.sale.batch.targets), quote_digest='x')
        with self.assertRaisesRegex(ValueError, '宿主协议字段'):
            media.submit(self.cid, self.conv['lease'], self.turn['id'], 'run_generation', 'run', args, direct=self.sale)
        self.check_state(0, 0)
        self.no_intent()

    def changed(self, sale, code='generation_reconfirmation_required'):
        with self.assertRaises(OperationError) as error:
            self.submit(sale)
        self.assertEqual(error.exception.failure.code, code)
        self.check_state(0, 0)
        self.no_intent()

    def reprice(self, **fields):
        return direct_admission.Sale.from_plans([replace(p, **fields) for p in self.plans],
                                                self.sale.registry, self.sale.choice)

    def test_price_change_after_approval(self):
        self.start()
        self.approve()
        self.changed(self.reprice(policy=replace(self.plans[0].policy, unit_weight=2)))

    def test_hold_duration_change(self):
        self.start()
        self.approve()
        self.changed(self.reprice(ttl_seconds=121))

    def test_prompt_change_after_approval(self):
        self.start()
        self.approve()
        self.changed(self.reprice(intent=replace(self.plans[0].intent, prompt='Revised still life')))

    def test_plan_revision_after_approval(self):
        self.start()
        self.approve()
        with db.tx() as cur:
            cur.execute('UPDATE generation_plans SET plan_version=plan_version+1 WHERE conversation_id=%s', (self.cid,))
        with self.assertRaisesRegex(ValueError, '当前生成内容或依赖已变化'):
            self.submit()
        self.check_state(0, 0)
        self.no_intent()

    def test_partial_targets_after_approval(self):
        self.start()
        self.approve()
        reduced = direct_admission.Sale.from_plans(self.plans[:1], self.sale.registry, self.sale.choice)
        with self.assertRaisesRegex(ValueError, '确认范围不一致'):
            self.submit(reduced)
        self.check_state(0, 0)
        self.no_intent()

    def unavailable(self):
        route = self.sale.batch.route
        return RouteRegistry(adapters=(route.adapter,), routes=(route,), limit=1)

    def test_revoked_route_at_freeze(self):
        self.start()
        self.approve()
        self.changed(replace(self.sale, registry=self.unavailable()), 'generation_route_unavailable')

    def test_expired_after_approval(self):
        self.start()
        self.approve()
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_expires_us',1) WHERE id=%s", (self.aid,))
        self.changed(self.sale, 'generation_quote_expired')

    def lag_after_freeze(self, advance, error):
        self.start()
        self.approve()
        original = ledger.freeze

        def late(cur, *args, **kwargs):
            result = original(cur, *args, **kwargs)
            self.assertTrue(result.posted)
            cur.execute('SET SESSION timestamp=UNIX_TIMESTAMP()+%s', (advance,))
            return result

        with patch.object(ledger, 'freeze', late), self.assertRaises(error) as caught:
            self.submit()
        self.check_state(0, 0)
        self.no_intent()
        return caught.exception

    def test_lost_director_lease_after_freeze(self):
        with patch.dict(os.environ, XIAOBAI_DSH_LEASE_SECONDS='30'):
            self.lag_after_freeze(60, db.LeaseLost)

    def test_expiry_during_freeze(self):
        exc = self.lag_after_freeze(301, OperationError)
        self.assertEqual(exc.failure.code, 'generation_quote_expired')

    def restart(self, point):
        self.start()
        self.approve()
        admission_crash.interrupt(self, point)
        committed = point == 'after_commit'
        self.check_state(int(committed), self.sale.batch.units if committed else 0)
        self.no_intent()
        previous = self.turn['id']
        with db.tx() as cur:
            cur.execute('SELECT consumed_job_id FROM approvals WHERE id=%s FOR UPDATE', (self.aid,))
            original = cur.fetchone()['consumed_job_id']
            cur.execute("UPDATE conversations SET lease_until=NOW(6) WHERE id=%s AND lease=%s",
                        (self.cid, self.conv['lease']))
            self.assertEqual(cur.rowcount, 1)
            cur.execute("UPDATE director_conversation_queue SET lease_until=NOW(6) "
                        "WHERE conversation_id=%s AND lease_token=%s", (self.cid, self.conv['lease']))
            self.assertEqual(cur.rowcount, 1)
        self.assertIsNone(turns.claim())
        with self.assertRaises(db.LeaseLost):
            self.submit()
        with db.tx() as cur:
            cur.execute("SELECT status FROM turns WHERE id=%s", (previous,))
            self.assertEqual(cur.fetchone()['status'], 'interrupted')
            db.enqueue(cur, self.cid, 'resume', 'user', {'text':'请核对原确认后继续'})
        self.conv, self.turn = turns.claim()
        self.assertNotEqual(self.turn['id'], previous)
        first = self.submit()
        self.assertEqual(first, self.submit())
        if committed:
            self.assertEqual(first['job_id'], original)
        self.check_state(1, self.sale.batch.units)
        self.no_intent()
        with db.tx() as cur:
            cur.execute("SELECT order_key,job_id,total_units FROM credit_orders WHERE owner_id=%s", (self.uid,))
            self.assertEqual(cur.fetchone(), dict(order_key='direct.'+self.aid, job_id=first['job_id'],
                                                  total_units=self.sale.batch.units))
            self.assertEqual(ledger.balance(cur, self.uid), dict(available_units=80_000, frozen_units=20_000, version=2))

    def test_exit_before_approval(self):
        self.restart('before_approval')

    def test_exit_after_approval(self):
        self.restart('after_approval')

    def test_exit_before_queue(self):
        self.restart('before_queue')

    def test_exit_after_queue(self):
        self.restart('after_queue')

    def test_exit_before_freeze(self):
        self.restart('before_freeze')

    def test_exit_after_freeze(self):
        self.restart('after_freeze')

    def test_exit_before_commit(self):
        self.restart('before_commit')

    def test_exit_after_commit(self):
        self.restart('after_commit')

    def running(self, *, count=1):
        self.start(count=count)
        self.approve()
        jid = self.submit()['job_id']
        self.job = media.claim('image_generation')
        self.assertEqual(self.job['id'], jid)
        return self.target('target0')

    def target(self, name):
        return self.sale.batch.execution(name, approval_id=self.aid, job_id=self.job['id'],
                                         order_key='direct.' + self.aid, lease=self.job['lease'])

    def authorize(self, cur, e):
        quote = e.approved.quote
        return self.sale.registry.authorize_submission(self.sale.choice, approved=e.approved,
                scope_digest=quote.scope_digest, quote_digest=quote.quote_digest, video_policy_key=quote.video_policy_key)

    def intent(self, e):
        with db.tx() as cur:
            return execution.intent(cur, e, authorize=self.authorize)

    def refused(self, e, code, phase='reconciliation'):
        with self.assertRaises(OperationError) as caught:
            self.intent(e)
        failure = caught.exception.failure
        self.assertEqual((failure.code, failure.phase), (code, phase))
        self.assertTrue(failure.guidance)
        self.assertEqual(failure.retryable, code == 'direct_capacity')
        self.no_intent()

    def only_once(self, e):
        first = self.intent(e)
        self.assertTrue(first.fresh)
        again = self.intent(e)
        self.assertFalse(again.fresh)
        self.assertEqual((first.scope.request, first.submission_trace), (e.request, again.submission_trace))
        with db.tx() as cur:
            cur.execute("SELECT request_key FROM provider_attempts WHERE job_id=%s AND item_id=%s LIMIT 2",
                        (e.job_id, e.target))
            self.assertEqual(list(cur.fetchall()), [dict(request_key=e.request)])
            cur.execute("SELECT submission_trace FROM direct_execution_bindings WHERE job_id=%s AND target=%s LIMIT 2",
                        (e.job_id, e.target))
            self.assertEqual(list(cur.fetchall()), [dict(submission_trace=first.submission_trace)])

    def test_recovery_only_cannot_initiate(self):
        e = self.running()
        with patch.dict(os.environ, XIAOBAI_MEDIA_RECOVERY_ONLY='1'):
            self.refused(e, 'direct_identity_conflict')
        self.only_once(e)

    def test_revoked_route_after_claim(self):
        e = self.running()
        self.sale = replace(self.sale, registry=self.unavailable())
        self.refused(e, 'generation_route_unavailable', 'authorization')
        self.check_state(1, self.sale.batch.units)

    def test_sending_with_wrong_lease(self):
        e = self.running()
        with self.assertRaises(db.LeaseLost):
            self.intent(replace(e, lease=db.ident()))
        self.no_intent()
        self.only_once(e)

    def test_takeover_before_intent(self):
        e = self.running()
        with db.tx() as cur:
            for table, column in [('media_jobs','id'), ('media_job_queue','job_id')]:
                cur.execute(f'UPDATE {table} SET lease_until=NOW(6) WHERE {column}=%s', (e.job_id,))
                self.assertEqual(cur.rowcount, 1)
        with self.assertRaises(db.LeaseLost):
            self.intent(e)
        self.no_intent()
        claimed = media.claim('image_generation')
        self.assertEqual(claimed['id'], e.job_id)
        self.assertNotEqual(claimed['lease'], e.lease)
        self.only_once(replace(e, lease=claimed['lease']))

    def test_cancel_wins_before_intent(self):
        e = self.running()
        with db.tx() as cur:
            media.cancel(cur, self.cid, e.job_id)
        self.refused(e, 'direct_cancelled', 'submission')
        for posted in (True, False):
            with db.tx() as cur:
                receipt = execution.settle(cur, e, evidence='cancel')
                self.assertEqual((receipt.posted, receipt.reason), (posted, 'cancelled_before_send'))
                self.assertEqual(ledger.balance(cur, self.uid), dict(available_units=100_000, frozen_units=0, version=3))
        self.no_intent()

    def test_approval_binding_lost_before_send(self):
        e = self.running()
        with db.tx() as cur:
            cur.execute('UPDATE approvals SET consumed_job_id=%s WHERE id=%s', (db.ident(), self.aid))
        self.refused(e, 'direct_identity_conflict')

    def test_different_user_before_send(self):
        e = self.running()
        self.refused(replace(e, owner_id=db.ident()), 'direct_identity_conflict')
        self.only_once(e)

    def test_wrong_approved_price_version_before_send(self):
        e = self.running()
        changed = replace(e.approved.quote, route=replace(e.route, price_version='changed'))
        self.refused(replace(e, approved=replace(e.approved, quote=changed)), 'direct_identity_conflict')
        self.only_once(e)

    def test_absent_hold_before_send(self):
        e = self.running()
        with db.tx() as cur:
            cur.execute('UPDATE credit_order_items SET is_deleted=1 WHERE owner_id=%s', (e.owner_id,))
        self.refused(e, 'direct_identity_conflict')

    def test_amount_drift_before_send(self):
        e = self.running()
        with db.tx() as cur:
            cur.execute('UPDATE credit_order_items SET amount_units=amount_units+1 WHERE owner_id=%s', (e.owner_id,))
        self.refused(e, 'direct_identity_conflict')

    def test_expired_hold_before_send(self):
        e = self.running()
        with db.tx() as cur:
            cur.execute('UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s', (e.owner_id,))
        self.refused(e, 'direct_hold_closed', 'authorization')
        with db.tx() as cur:
            self.assertEqual(execution.settle(cur, e, evidence='expired').reason, 'expired')
            self.assertEqual(ledger.balance(cur, self.uid), dict(available_units=100_000, frozen_units=0, version=3))
        self.no_intent()

    def test_media_lease_lost_during_capacity_check(self):
        with patch.dict(os.environ, XIAOBAI_MEDIA_LEASE_SECONDS='30'):
            e = self.running()
        real = provider_capacity.blocked

        def late(cur, domain):
            self.assertIsNone(real(cur, domain))
            cur.execute('SET SESSION timestamp=UNIX_TIMESTAMP()+60')

        with patch.object(provider_capacity, 'blocked', late), self.assertRaises(db.LeaseLost):
            self.intent(e)
        self.no_intent()
        self.only_once(e)

    def test_hold_expires_during_capacity_check(self):
        with patch.dict(os.environ, XIAOBAI_MEDIA_LEASE_SECONDS='300'):
            e = self.running()
        real = provider_capacity.blocked

        def late(cur, domain):
            self.assertIsNone(real(cur, domain))
            cur.execute('SET SESSION timestamp=UNIX_TIMESTAMP()+125')

        with patch.object(provider_capacity, 'blocked', late):
            self.refused(e, 'direct_hold_closed', 'authorization')

    def test_intent_rollback(self):
        e = self.running()
        with self.assertRaises(InterruptedError), db.tx() as cur:
            self.assertTrue(execution.intent(cur, e, authorize=self.authorize).fresh)
            raise InterruptedError('controlled disconnect before intent commit')
        self.no_intent()
        self.only_once(e)

    def test_provider_first_lock_busy(self):
        e = self.running()
        with db.connect() as connection, connection.cursor() as holder:
            self.assertTrue(admission._initial_lock(holder, 'media_admission', 'provider'))
            with patch.dict(os.environ, XIAOBAI_DB_READ_TIMEOUT='1'):
                with db.tx() as cur:
                    self.assertEqual(provider_capacity.blocked(cur, 'image'), ('admission_busy', None, None))
                self.refused(e, 'direct_capacity', 'submission')
        self.only_once(e)

    def budget(self, setting, reason):
        occupied = self.running(count=2)
        self.assertTrue(self.intent(occupied).fresh)
        other = self.target('target1')
        with patch.dict(os.environ, {'XIAOBAI_PROVIDER_' + setting: '1'}):
            with db.tx() as cur:
                self.assertEqual(provider_capacity.blocked(cur, 'image'), (reason, 1, 1))
                self.assertFalse(execution.intent(cur, occupied, authorize=None, recovery_only=True).fresh)
            with self.assertRaises(OperationError) as caught:
                self.intent(other)
            self.assertEqual(caught.exception.failure.code, 'direct_capacity')
            self.assertTrue(caught.exception.failure.retryable)
            with db.tx() as cur:
                cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 3', (other.job_id,))
                self.assertEqual(list(cur.fetchall()), [dict(request_key=occupied.request)])
                cur.execute('SELECT target FROM direct_execution_bindings WHERE job_id=%s LIMIT 3', (other.job_id,))
                self.assertEqual(list(cur.fetchall()), [dict(target=occupied.target)])
                self.assertEqual(ledger.balance(cur, self.uid)['frozen_units'], self.sale.batch.units)
        self.only_once(other)

    def test_exhausted_global_inflight(self):
        self.budget('INFLIGHT_LIMIT', 'inflight')

    def test_exhausted_image_inflight(self):
        self.budget('IMAGE_INFLIGHT_LIMIT', 'domain_inflight')

    def test_exhausted_global_rate(self):
        self.budget('REQUESTS_PER_MINUTE', 'submission_rate')

    def test_exhausted_image_rate(self):
        self.budget('IMAGE_REQUESTS_PER_MINUTE', 'domain_submission_rate')


if __name__ == '__main__':
    unittest.main()
