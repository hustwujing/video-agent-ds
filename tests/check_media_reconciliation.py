"""Test the common reader contract in isolated MySQL. No external calls."""
from dataclasses import replace
from time import monotonic
import unittest
from unittest.mock import Mock
from uuid import uuid4

import check_direct_generation as fixture
from check_direct_execution import tx, isolated_schema, expire
from shared import direct_execution as host, direct_order
from shared.direct_media import Result
from shared.errors import OperationError
from shared.media_reconciliation import (
    Bill, CANDIDATE_POLICIES, Submission, direct_reader, reconcile, record_bill,
)
from shared.media_routes import ReconciliationPolicy, Reconciler, RouteRegistry
from test_direct_media_adapters import adapter, intents, PROFILES


def register(route, *readers):
    return RouteRegistry(routes=(route,), adapters=(route.adapter,), reconcilers=readers, limit=2)


class Reconciliation(unittest.TestCase):
    def test_candidate_profiles_and_fail_closed(self):
        self.assertEqual(set(CANDIDATE_POLICIES), set(PROFILES))
        for name, policy in CANDIDATE_POLICIES.items():
            route = replace(adapter(name).route, reconciliation=policy)
            reader = direct_reader(route)
            self.assertIs(register(route, reader).reconciler(route), reader)
            self.assertEqual(policy.query_task, name in ('happywan', 'ark-video', 'pixverse-v7'))
            self.assertFalse(policy.lookup_submission or policy.lookup_charge)
            if policy.query_task:
                with self.assertRaises(ValueError):
                    register(route)
            with self.assertRaises(ValueError):
                register(route, reader, reader)
            with self.assertRaises(ValueError):
                direct_reader(replace(route, reconciliation=ReconciliationPolicy(
                    lookup_charge=True, evidence_id='absent-reader')))
        with self.assertRaises(ValueError):
            ReconciliationPolicy(query_task=True)
        with self.assertRaises(ValueError):
            ReconciliationPolicy(lookup_charge=1, evidence_id='invalid')

    def create(self):
        self.route = replace(adapter('ark-video').route, account_scope=uuid4().hex,
                             reconciliation=ReconciliationPolicy(lookup_submission=True, lookup_charge=True,
                                                                 evidence_id='synthetic'))
        self.submission = Mock(return_value=None)
        self.charge = Mock(return_value=None)
        self.reader = Reconciler(route=self.route, lookup_submission=self.submission, lookup_charge=self.charge)
        self.registry = register(self.route, self.reader)
        plan = fixture.Plan(owner_id=uuid4().hex, conversation_id=uuid4().hex, run_id='run1', target='one',
                            revision=1, route=self.route, selection_revision=3, intent=next(intents('ark-video')),
                            ttl_seconds=120, policy=fixture.CreditPolicy(unit_weight=75, reference_weight=0, minimum=0))
        with tx() as cur:
            self.e = fixture.bind(cur, plan)
            host.intent(cur, self.e, authorize=lambda cur, e: e.route)
        with tx() as cur:
            self.prior = host.observe(cur, self.e, Result('unknown'))

    def read(self, operation, **options):
        return reconcile(self.registry, self.e, self.prior, **{
            **dict(operation=operation, transport=Mock(), deadline=monotonic()+5), **options})

    def test_disabled_miss_timeout_wrong_route_and_ambiguous_identity(self):
        self.create()
        self.assertEqual(self.read('query_task').status, 'unsupported')
        self.assertEqual(self.read('lookup_charge').status, 'unconfirmed')
        self.assertEqual(self.read('lookup_submission').status, 'unconfirmed')
        with self.assertRaises(TimeoutError):
            self.read('lookup_submission', deadline=monotonic()-1)
        self.submission.assert_called_once()
        self.submission.side_effect = lambda o, **kw: Submission(replace(o, submission_trace=str(uuid4())), 'task')
        with self.assertRaises(OperationError):
            self.read('lookup_submission')
        self.charge.side_effect = lambda o, **kw: Bill(replace(o, request='other'), 'bill', 'charge', 'USD', '1')
        with self.assertRaises(OperationError):
            self.read('lookup_charge')
        changed = replace(self.route, provider='other', reconciliation=ReconciliationPolicy())
        self.registry = register(changed)
        with self.assertRaises(OperationError):
            self.read('lookup_charge')
        self.assertEqual(self.charge.call_count, 2)
        with tx() as cur:
            self.assertEqual(len(host.pending_costs(cur, self.route.account_scope)), 1)
            self.assertIsNone(direct_order.audit_item(cur, self.e.owner_id, 'order', 'one')['cost']['net'])

    def test_verified_correlations_fencing_and_late_charge(self):
        self.create()
        e = self.e
        self.submission.side_effect = lambda o, **kw: Submission(o, 'late-task')
        result = self.read('lookup_submission').result
        self.assertEqual(result.accepted.provider_task_id, 'late-task')
        with tx() as cur:
            expire(cur, e)
            self.assertEqual(host.settle(cur, e, evidence='expired').reason, 'expired')
            self.prior = host.observe(cur, e, result)
        self.charge.side_effect = lambda o, **kw: Bill(o, 'invoice', 'charge', 'CNY', '2')
        bill = self.read('lookup_charge').bill
        with self.assertRaises(OperationError), tx() as cur:
            record_bill(cur, e, self.prior, bill, fence=lambda *_: False)
        with self.assertRaises(OperationError), tx() as cur:
            other = str(uuid4())
            record_bill(cur, e, replace(self.prior, submission_trace=other),
                        replace(bill, original=replace(bill.original, submission_trace=other)), fence=lambda *_: True)
        with tx() as cur:
            self.assertTrue(record_bill(cur, e, self.prior, bill, fence=lambda *_: True))
            self.assertFalse(record_bill(cur, e, self.prior, bill, fence=lambda *_: True))
            self.assertEqual(host.pending_costs(cur, self.route.account_scope), [])
        self.charge.side_effect = lambda o, **kw: Bill(o, 'reversal', 'reverse', 'CNY', '2')
        reversal = self.read('lookup_charge').bill
        with tx() as cur:
            self.assertTrue(record_bill(cur, e, self.prior, reversal, fence=lambda *_: True))
            facts = direct_order.audit_item(cur, e.owner_id, 'order', 'one')
            self.assertEqual(facts['credits']['bearer'], 'platform')
            self.assertEqual(facts['credits']['net_units'], 0)
            self.assertEqual(facts['cost']['state'], 'reversed')
            self.assertEqual(facts['platform_cost'], 0)


if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            cur.execute((fixture.ROOT / 'shared/provider_cost_schema.sql').read_text())
        unittest.main()
