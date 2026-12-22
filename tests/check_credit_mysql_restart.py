"""C17. Private MySQL outage across a real deadline, then recovery with a late provider fact."""
from contextlib import contextmanager
from dataclasses import replace
import errno
import os
from pathlib import Path
import socket
import sys
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import pymysql

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check_credit_ledger as accounts
import check_direct_execution as jobs
from credit_private_mysql import isolated
from shared import credit_expiry, credit_ledger as ledger, credit_views, db, direct_execution as host
from shared import direct_order, telemetry
from shared.direct_media import Result
from sql_case_capture import Profile, emit, outcome

EXPECTED_ERRORS = [
    {'code': 'mysql_2003', 'phase': 'admission', 'injection_point': 'stopped_before_new_order',
     'min_count': 1, 'max_count': 1, 'expected_data': {'blocked_count': 1}},
    {'code': 'mysql_2003', 'phase': 'expiry', 'injection_point': 'stopped_after_deadline',
     'min_count': 1, 'max_count': 1, 'expected_data': {'blocked_count': 1}},
]
TTL = 12


class PrivateProfile(Profile):
    launches = 0

    def __call__(self, frame, event, arg):
        if (self.active and event == 'call' and frame.f_code.co_name == '_execute_child'
                and frame.f_globals.get('__name__') == 'subprocess'):
            args = frame.f_locals
            server = self.owner.server
            if (self.launches < 3 and args.get('args') == server.argv(self.launches == 0)
                    and args.get('env') == server.environment() and args.get('cwd') == server.root):
                self.launches += 1
                return
        super().__call__(frame, event, arg)

    def statement(self, connection, query):
        if getattr(connection, 'unix_socket', None) != self.owner.server.socket:
            self.foreign = True
        elif not connection.db and query.startswith(('SELECT @@server_uuid AS instance',
                f'CREATE DATABASE {accounts.DATABASE} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')):
            return
        else:
            super().statement(connection, query)

    def complete(self):
        return super().complete() and self.launches == 3


def create_schema():
    with db.tx() as cur:
        schema = (ROOT / 'shared/schema.sql').read_text().split(';')
        for table in ('accounts', 'conversations', 'approvals', 'media_jobs',
                      'media_admission', 'provider_attempts', 'turns', 'conversation_events'):
            cur.execute(next(s for s in schema if f'CREATE TABLE IF NOT EXISTS {table} (' in s))
        for name in ('credit_schema.sql', 'direct_execution_schema.sql', 'provider_cost_schema.sql'):
            for sql in (ROOT / 'shared' / name).read_text().split(';'):
                if sql.strip():
                    cur.execute(sql)


def forbidden(*args, **kwargs):
    raise AssertionError('Only the fresh private MySQL socket is permitted')


@contextmanager
def private_transactions(server):
    # Keep the original driver, SQL and commit boundaries. Replace *only*
    # connection selection so even the scheduler cannot use a configured DB.
    env = dict(XIAOBAI_PROVIDER_INFLIGHT_LIMIT='120', XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE='150',
               XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='100', XIAOBAI_PROVIDER_VIDEO_REQUESTS_PER_MINUTE='100')
    connect = socket.socket.connect

    def owned_socket(client, address):
        if client.family != socket.AF_UNIX or address != server.socket:
            raise AssertionError('Unexpected socket address')
        return connect(client, address)

    with (patch.dict(os.environ, env, clear=True), patch.object(socket, 'create_connection', forbidden),
          patch.object(socket.socket, 'connect', owned_socket), patch.object(db, 'connect', server.connect)):
        yield


class MySQLRestart(unittest.TestCase):
    def run(self, result=None):
        # The usual SQL profile rejects every child. Here the only permitted
        # children are the exact init/start/restart commands of this instance.
        if result is None or sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            raise RuntimeError('A dedicated unittest process is required')
        self.scope = dict(case=self._testMethodName, execution_id=uuid4().hex)
        self.faults = []
        profile = PrivateProfile(getattr(self, self._testMethodName))
        profile.database = accounts.DATABASE.encode()
        previous, count = outcome(result), result.testsRun
        with telemetry.bind(**self.scope):
            start = emit(dict(**self.scope, event='case.phase', phase='execution', outcome='started'))
            threading.setprofile(profile)
            try:
                sys.setprofile(profile)
                returned = super().run(result)
                intact = sys.getprofile() is profile and threading.getprofile() is profile
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
            if outcome(result) != previous or result.testsRun != count + 1:
                return returned
            if not intact or not profile.complete() or threading.active_count() != 1 or len(self.faults) != 2:
                raise AssertionError('Incomplete private database evidence')
            end = emit(dict(**self.scope, event='case.phase', phase='execution', outcome='completed',
                            result_count=profile.statements, matched_count=profile.assertions,
                            mysql_version=self.server.version, processes=self.server.logs))
            sources = [{'source_id': 'process_output'}]
            logs = dict(complete=True, sources=sources, phases=['execution'], phase_refs={'execution': [start, end]},
                        errors=[dict(row, recovery_asserted=True, recovery_refs=[self.recovery, end])
                                for row in self.faults])
            routing = dict(complete=True, mode='not_applicable', sources=sources, absence_asserted=True,
                           agent_calls=profile.tools, reason='SQL and three owned MySQL lifecycle children, no Agent')
            emit(dict(case=self._testMethodName, passed=True, acceptance=dict(schema_version=1,
                      identities=dict(execution_id=self.scope['execution_id']), collection_scope='isolated_process',
                      process_logs=logs, tool_routing=routing)))
        return returned

    @contextmanager
    def unavailable(self, phase, injection):
        with self.assertRaises(pymysql.err.OperationalError) as blocked:
            yield
        exc = blocked.exception
        self.assertEqual(exc.args[0], 2003)
        self.assertEqual(exc.original_exception.errno, errno.ENOENT)
        data = dict(blocked_count=1)
        code = f'mysql_{exc.args[0]}'
        reason = 'private_socket_absent'
        ref = emit(dict(**self.scope, event='credit.mysql.unavailable', error_code=code, error_phase=phase,
                        injection_point=injection, reason=reason, errno=exc.original_exception.errno, **data))
        self.faults.append(dict(code=code, phase=phase, count=1, reason=reason, data=data,
                                injection_point=injection, observation_refs=[ref]))

    def _freeze(self):
        freeze = ledger.freeze

        def short_hold(*args, items, **kwargs):
            self.assertEqual(len(items), 1)
            return freeze(*args, items=[replace(items[0], ttl_seconds=TTL)], **kwargs)

        with patch.object(ledger, 'freeze', short_hold), db.tx() as cur:
            e = jobs.setup(cur)
        with db.tx() as cur:
            fresh = jobs.prepare(cur, e)
            self.assertTrue(fresh.fresh)
        original = jobs.accepted(e, fresh)
        with db.tx() as cur:
            host.observe(cur, e, Result('accepted', accepted=original))
        self._scan(0)
        with db.tx() as cur:
            before = direct_order.customer_item(cur, e.owner_id, e.order_key, e.target)
            self.assertEqual(before['stage'], 'provider_accepted')
            self.assertEqual(ledger.balance(cur, e.owner_id), dict(available_units=10_000, frozen_units=40_000, version=2))
            prior = ledger.history(cur, e.owner_id, limit=4)['items']
            self.assertEqual([(x['kind'], x['units']) for x in prior], [('freeze', 40_000), ('grant', 50_000)])
            now = ledger._clock(cur)
            self.assertTrue(0 < before['deadline_us'] - now <= TTL * 1_000_000)
        self.scope.update(job_id=e.job_id, conversation_id=e.conversation_id)
        emit(dict(**self.scope, event='credit.mysql.held', request_key=e.request,
                  submission_trace=fresh.submission_trace, deadline_us=before['deadline_us'],
                  server_us=now, frozen_units=before['frozen_units']))
        return e, fresh, original, before['deadline_us'], prior

    def _outage(self, deadline):
        self.server.stop()
        stopped = time.time_ns() // 1000
        self.assertTrue(0 < deadline - stopped <= TTL * 1_000_000)
        with self.unavailable('admission', 'stopped_before_new_order'), db.tx() as cur:
            jobs.setup(cur)
        self.assertLess(time.time_ns() // 1000, deadline)
        time.sleep((deadline - stopped) / 1_000_000 + .1)
        self.assertGreater(time.time_ns() // 1000, deadline)
        with self.unavailable('expiry', 'stopped_after_deadline'):
            credit_expiry.run_once(limit=2)
        emit(dict(**self.scope, event='credit.mysql.stopped', stopped_us=stopped,
                  deadline_us=deadline, observed_us=time.time_ns() // 1000))

    def _scan(self, expected):
        page = credit_expiry.run_once(limit=2, budget_seconds=5)
        self.assertEqual((page['released'], page['page_items'], page['page_units']),
                         (expected, expected, expected * 40_000))
        self.assertTrue(page['complete'])
        self.assertIsNone(page['next_cursor'])
        self.assertEqual((page['failures'], page['skipped']), ([], 0))

    def _recover(self, e, fresh, original, deadline, prior):
        with db.tx() as cur:
            now = ledger._clock(cur)
            self.assertGreater(now, deadline)
            pending = direct_order.customer_item(cur, e.owner_id, e.order_key, e.target)
            self.assertEqual((pending['deadline_us'], pending['reason']), (deadline, 'expiry_pending'))
            self.assertIn('待解冻', pending['stage_message'])
            self.assertEqual((pending['frozen_units'], pending['released_units']), (40_000, 0))
            self.assertEqual(ledger.history(cur, e.owner_id, limit=4)['items'], prior)
            self.assertEqual(ledger.balance(cur, e.owner_id), dict(available_units=10_000, frozen_units=40_000, version=2))
            cur.execute('SELECT id FROM credit_order_items WHERE owner_id=%s AND order_key=%s AND target=%s',
                        (e.owner_id, e.order_key, e.target))
            item = cur.fetchone()['id']
        self._scan(1)
        self._scan(0)
        with db.tx() as cur:
            closed = direct_order.customer_item(cur, e.owner_id, e.order_key, e.target)
            self.assertEqual((closed['reason'], closed['bearer'], closed['released_units']), ('expired', 'platform', 40_000))
            self.assertEqual((closed['settled_units'], closed['net_units'], closed['frozen_units']), (0, 0, 0))
            self.assertIn('已解冻', closed['stage_message'])
            history = ledger.history(cur, e.owner_id, limit=4)['items']
            self.assertEqual(history[1:], prior)
            release = history[0]
            self.assertEqual((release['op_key'], release['kind'], release['units'], release['reason']),
                             (f'credit.expiry.{item}', 'release', 40_000, 'expired'))
            self.assertEqual((release['order_key'], release['target']), (e.order_key, e.target))
            self.assertEqual((release['available_before'], release['frozen_before'], release['available_after'],
                              release['frozen_after'], release['account_version']), (10_000, 40_000, 50_000, 0, 3))
        with db.tx() as cur:
            current = jobs.takeover(cur, e)
            replay = host.intent(cur, current, authorize=None, recovery_only=True)
            self.assertFalse(replay.fresh)
            self.assertTrue(replay.settlement_due)
            self.assertEqual((replay.state, replay.accepted, replay.submission_trace),
                             ('accepted', original, fresh.submission_trace))
        for _ in range(2):
            with db.tx() as cur:
                late = host.observe(cur, e, Result('succeeded', accepted=original), result_ref='late-original')
                self.assertEqual((late.state, late.accepted, late.result_ref), ('completed', original, 'late-original'))
            with db.tx() as cur:
                decision = host.settle(cur, current, evidence='late', deliver=host.Delivery('late-original', 'b'*64, 4))
                self.assertEqual((decision.reason, decision.posted, decision.can_publish), ('already_closed', False, False))
        self._scan(0)
        with db.tx() as cur:
            audit = direct_order.audit_item(cur, e.owner_id, e.order_key, e.target)
            self.assertEqual((audit['delivery'], audit['provider'], audit['credits']), ('not_delivered', 'completed', closed))
            self.assertEqual(ledger.history(cur, e.owner_id, limit=4)['items'], history)
            self.assertEqual(credit_views.balance(cur, e.owner_id),
                             dict(account_exists=True, available='5.0000', frozen='0.0000', version='3'))
            cur.execute('SELECT request_key,task_id FROM provider_attempts WHERE job_id=%s LIMIT 2', (e.job_id,))
            self.assertEqual(list(cur.fetchall()), [dict(request_key=e.request, task_id=original.provider_task_id)])
            costs = host.pending_costs(cur, 'private', limit=2)
            self.assertEqual([(x['job_id'], x['target'], x['submission_trace']) for x in costs],
                             [(e.job_id, e.target, fresh.submission_trace)])
        self.recovery = emit(dict(**self.scope, event='credit.mysql.recovered', server_us=now,
                                  deadline_us=deadline, released_units=closed['released_units'],
                                  net_units=closed['net_units'], version=release['account_version'],
                                  submission_trace=fresh.submission_trace, provider=audit['provider']))

    def test_stopped_across_deadline_then_late_success(self):
        with isolated(ROOT, accounts.DATABASE) as self.server, private_transactions(self.server):
            self.server.initialize()
            self.server.start()
            create_schema()
            e, fresh, original, deadline, prior = self._freeze()
            self._outage(deadline)
            self.server.start()
            self._recover(e, fresh, original, deadline, prior)
            self.server.stop()
            self.assertEqual(len(self.server.logs), 3)
        self.assertFalse(self.server.root.exists())


if __name__ == '__main__':
    unittest.main()
