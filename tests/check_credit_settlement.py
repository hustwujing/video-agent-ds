"""Offline item-level decisions only. No DB, provider, pricing or concurrency claims."""
from itertools import product
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.credit_settlement import (
    CreditState,
    DeliveryState,
    ProviderState,
    Reason,
    Settlement,
    decide_settlement,
)


class CreditSettlementTests(unittest.TestCase):
    def decide(self, **changes):
        values = dict(
            state=CreditState.FROZEN,
            frozen_units=100,
            now=9,
            deadline=10,
            provider=ProviderState.COMPLETED,
            delivery=DeliveryState.PENDING,
        )
        return decide_settlement(**(values | changes))

    def test_terminal_replay_is_inert_even_after_late_delivery_or_failure(self):
        for state, provider, delivered in product(
            (CreditState.SETTLED, CreditState.RELEASED), ProviderState, (True, False)
        ):
            with self.subTest(state=state, provider=provider, delivered=delivered):
                result = self.decide(
                    state=state, frozen_units=0, now=11, provider=provider, cancel_requested=True,
                    delivery=DeliveryState.COMMITTED if delivered else DeliveryState.UNDELIVERABLE,
                    committed_at=8 if delivered else None, charge_units=100 if delivered else None,
                )
                self.assertEqual(result, Settlement(state, Reason.ALREADY_CLOSED))

    def test_at_or_after_deadline_without_prior_decision_releases_every_item(self):
        # A delayed scanner, lock wait or outage cannot create a grace period.
        for now, provider, publishing in product((10, 11), ProviderState, (True, False)):
            with self.subTest(now=now, provider=provider, publishing=publishing):
                result = self.decide(
                    now=now, provider=provider,
                    delivery=DeliveryState.PUBLISHING if publishing else DeliveryState.PENDING,
                    charge_units=80 if publishing else None,
                )
                self.assertEqual(result, Settlement(CreditState.RELEASED, Reason.EXPIRED, release_units=100))

    def test_recovery_uses_committed_decision_time_not_receipt_time(self):
        for committed_at in (9, 10, 11):
            result = self.decide(
                now=11, delivery=DeliveryState.COMMITTED, committed_at=committed_at,
                charge_units=80, cancel_requested=True,
            )
            if committed_at == 9:
                self.assertEqual(result, Settlement(CreditState.SETTLED, Reason.DELIVERED, 80, 20))
            else:
                self.assertEqual(result, Settlement(CreditState.RELEASED, Reason.EXPIRED, 0, 100))

    def test_cancel_before_and_after_intent(self):
        for supported in (True, False):
            cancel = dict(cancel_requested=True, cancel_supported=supported)
            self.assertEqual(
                self.decide(provider=ProviderState.NOT_SENT, **cancel),
                Settlement(CreditState.RELEASED, Reason.CANCELLED_BEFORE_SEND, release_units=100),
            )
            self.assertEqual(
                self.decide(provider=ProviderState.UNKNOWN, **cancel),
                Settlement(CreditState.FROZEN, Reason.UNCONFIRMED),
            )
            self.assertEqual(
                self.decide(provider=ProviderState.ACCEPTED, **cancel),
                Settlement(CreditState.FROZEN, Reason.CANCEL_PENDING if supported else Reason.CANNOT_CANCEL),
            )
            self.assertEqual(
                self.decide(provider=ProviderState.CANCELLED, **cancel),
                Settlement(CreditState.RELEASED, Reason.PROVIDER_CANCELLED, release_units=100),
            )
            self.assertEqual(
                self.decide(delivery=DeliveryState.PUBLISHING, charge_units=100, **cancel),
                Settlement(CreditState.SETTLED, Reason.DELIVERED, 100, 0),
            )

    def test_conflicting_evidence_requires_verification(self):
        self.assertEqual(
            self.decide(provider=ProviderState.CONFLICT, cancel_requested=True),
            Settlement(CreditState.FROZEN, Reason.CONFLICT),
        )
        for provider in set(ProviderState) - {ProviderState.COMPLETED}:
            for delivery in (DeliveryState.PUBLISHING, DeliveryState.COMMITTED):
                with self.subTest(provider=provider, delivery=delivery):
                    self.assertEqual(
                        self.decide(
                            provider=provider, delivery=delivery, charge_units=80,
                            committed_at=8 if delivery is DeliveryState.COMMITTED else None,
                        ),
                        Settlement(CreditState.FROZEN, Reason.CONFLICT),
                    )

    def test_provider_success_alone_never_charges(self):
        self.assertEqual(self.decide(), Settlement(CreditState.FROZEN, Reason.AWAITING_DELIVERY))
        for provider in (ProviderState.COMPLETED, ProviderState.NOT_SENT):
            # Irrecoverable artifact loss or a blocked dependency.
            self.assertEqual(
                self.decide(provider=provider, delivery=DeliveryState.UNDELIVERABLE),
                Settlement(CreditState.RELEASED, Reason.UNDELIVERABLE, release_units=100),
            )

    def test_bad_facts_fail_closed(self):
        for invalid in (
            dict(state='frozen'), dict(provider='completed'), dict(delivery='publishing'),
            dict(cancel_requested=1), dict(cancel_supported='no'),
            dict(frozen_units=0), dict(state=CreditState.SETTLED), dict(now=-1), dict(deadline=0),
            dict(delivery=DeliveryState.PUBLISHING),
            dict(delivery=DeliveryState.COMMITTED, charge_units=100),
            dict(delivery=DeliveryState.COMMITTED, charge_units=100, committed_at=10),
            dict(delivery=DeliveryState.PUBLISHING, charge_units=100, committed_at=8),
            dict(charge_units=0), dict(committed_at=8),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.decide(**invalid)
        for field, value in product(
            ('frozen_units', 'charge_units', 'now', 'deadline', 'committed_at'),
            (-1, 1 << 63, 1.0, '1', True, None),
        ):
            values = dict(delivery=DeliveryState.COMMITTED, charge_units=1, committed_at=8)
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.decide(**(values | {field: value}))

    def test_ledger_precision_limits_do_not_change_time_bounds(self):
        for field in ('frozen_units', 'charge_units'):
            facts = dict(delivery=DeliveryState.PUBLISHING, charge_units=1)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.decide(**(facts | {field: 10**18}))
        self.assertEqual(self.decide(now=10**18, deadline=10**18 + 1).state, CreditState.FROZEN)

    def test_release_difference_and_cap_without_rounding(self):
        for charge, expected in ((0, 0), (1, 1), (99, 99), (100, 100), (101, 100), (10**18 - 1, 100)):
            with self.subTest(charge=charge):
                result = self.decide(delivery=DeliveryState.PUBLISHING, charge_units=charge)
                self.assertEqual(result.state, CreditState.SETTLED if expected else CreditState.RELEASED)
                self.assertEqual((result.settle_units, result.release_units), (expected, 100 - expected))
        result = self.decide(
            frozen_units=10**18 - 1, delivery=DeliveryState.PUBLISHING, charge_units=10**18 - 2,
        )
        self.assertEqual((result.settle_units, result.release_units), (10**18 - 2, 1))

    def test_pending_states_preserve_hold_without_cancellation(self):
        for provider, reason in (
            (ProviderState.NOT_SENT, Reason.AWAITING_SUBMISSION),
            (ProviderState.ACCEPTED, Reason.AWAITING_PROVIDER),
            (ProviderState.UNKNOWN, Reason.UNCONFIRMED),
        ):
            self.assertEqual(self.decide(provider=provider), Settlement(CreditState.FROZEN, reason))

    def test_conservation_and_replay_across_all_state_combinations(self):
        for provider, delivery, cancel, supported, now in product(
            ProviderState, DeliveryState, (True, False), (True, False), (9, 10, 11),
        ):
            delivering = delivery in (DeliveryState.PUBLISHING, DeliveryState.COMMITTED)
            facts = dict(
                provider=provider, delivery=delivery, cancel_requested=cancel, cancel_supported=supported,
                now=now, committed_at=8 if delivery is DeliveryState.COMMITTED else None,
                charge_units=75 if delivering else None,
            )
            with self.subTest(**facts):
                result = self.decide(**facts)
                remaining = 100 if result.state is CreditState.FROZEN else 0
                self.assertEqual(result.settle_units + result.release_units + remaining, 100)
                self.assertGreaterEqual(result.release_units, 0)
                self.assertEqual(result.settle_units, 75 if result.state is CreditState.SETTLED else 0)
                if result.settle_units:
                    self.assertIs(provider, ProviderState.COMPLETED)
                    self.assertTrue(delivering)
                    self.assertTrue(delivery is DeliveryState.COMMITTED or now < 10)
                replay = self.decide(state=result.state, frozen_units=remaining, **facts)
                expected = result if remaining else Settlement(result.state, Reason.ALREADY_CLOSED)
                self.assertEqual(replay, expected)

    def test_five_item_recovery_and_conservation(self):
        # C01. Use fictitious units and time ticks only.
        delivered = self.decide(delivery=DeliveryState.PUBLISHING, charge_units=100)
        results = [
            delivered, delivered,
            self.decide(provider=ProviderState.NOT_SENT, cancel_requested=True),
            self.decide(provider=ProviderState.FAILED),
            self.decide(provider=ProviderState.UNKNOWN),
        ]

        def balances():
            settled = sum(item.settle_units for item in results)
            released = sum(item.release_units for item in results)
            frozen = sum(100 for item in results if item.state is CreditState.FROZEN)
            self.assertEqual(settled + released + frozen, 500)
            return 500 + released, frozen, settled, released

        self.assertEqual(balances(), (700, 100, 200, 200))
        results[-1] = self.decide(provider=ProviderState.UNKNOWN, now=10)
        self.assertEqual(balances(), (800, 0, 200, 300))
        late = self.decide(
            state=results[-1].state, frozen_units=0, now=11,
            delivery=DeliveryState.PUBLISHING, charge_units=100,
        )
        self.assertEqual(late, Settlement(CreditState.RELEASED, Reason.ALREADY_CLOSED))


if __name__ == '__main__':
    unittest.main()
