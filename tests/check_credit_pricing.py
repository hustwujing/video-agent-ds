"""Offline pricing checks. All weights are synthetic, not configured route prices."""
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
from itertools import product
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.credit_pricing import (
    CREDITS_PER_YUAN,
    CURRENCY,
    MAX_CREDIT_UNITS,
    CreditPolicy,
    cny_to_credit_units,
    credit_units,
    format_credits,
    price_image_units,
    price_video_units,
)
from shared.credit_settlement import CreditState, DeliveryState, ProviderState, decide_settlement


class CreditPricingTests(unittest.TestCase):
    def test_missing_zero_and_explicitly_free_are_distinct(self):
        zero = CreditPolicy(unit_weight=0, reference_weight=0, minimum=0)
        for policy in (None, zero, replace(zero, free=1), replace(zero, free=True, minimum='0.0001'),
                       replace(zero, free=True, unit_weight=1), replace(zero, free=True, reference_weight=1),
                       replace(zero, unit_weight='0.000049')):
            with self.subTest(policy=policy):
                with self.assertRaises(ValueError):
                    price_image_units(policy, images=1, reference_images=0)
                with self.assertRaises(ValueError):
                    price_video_units(policy, billable_seconds=1)
        free = replace(zero, free=True)
        self.assertEqual(price_image_units(free, images=2, reference_images=3), 0)
        self.assertEqual(price_video_units(free, billable_seconds=7), 0)

    def test_malformed_amounts_rejected_even_on_zero_usage_terms(self):
        policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
        for value in (
            True, False, 1.0, None, -1, '-1', '+1', '.', '1.', '.2', '1.2.3', 'NaN', 'Infinity',
            '1e2', '1_0', ' 1', '2 ', '1\n', '２', '0.0000001', '0' * 10000, 10**18,
        ):
            with self.subTest(value=str(value)[:20]):
                for parse in (credit_units, cny_to_credit_units):
                    with self.assertRaises(ValueError):
                        parse(value)
                for field in ('unit_weight', 'reference_weight', 'minimum'):
                    with self.assertRaises(ValueError):
                        price_image_units(replace(policy, **{field: value}), images=1, reference_images=0)
        for invalid in ('0.00001', '100000000000000', 10**14):
            with self.assertRaises(ValueError):
                credit_units(invalid)
        for invalid in (True, 0.0, '1', 10**18, -10**18):
            with self.assertRaises(ValueError):
                format_credits(invalid)

    def test_usage_must_be_bounded_integers_even_for_free(self):
        free = CreditPolicy(unit_weight=0, reference_weight=0, minimum=0, free=True)
        for invalid in (None, 1.0, True, '1', -1, 1 << 63, 0):
            with self.subTest(value=invalid):
                with self.assertRaises(ValueError):
                    price_image_units(free, images=invalid, reference_images=0)
                with self.assertRaises(ValueError):
                    price_video_units(free, billable_seconds=invalid)
                if invalid != 0:
                    with self.assertRaises(ValueError):
                        price_image_units(free, images=1, reference_images=invalid)

    def test_policy_limits_and_minimum_must_fit_both_scales(self):
        policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
        for field in ('unit_weight', 'reference_weight', 'minimum'):
            for invalid in (10**12, '1000000000000.000000'):
                with self.assertRaises(ValueError):
                    price_image_units(replace(policy, **{field: invalid}), images=1, reference_images=1)
        for invalid in ('0.000001', '1.00001', '999999999999.999999'):
            with self.assertRaises(ValueError):
                price_video_units(replace(policy, minimum=invalid), billable_seconds=1)
        minimum = replace(policy, minimum='999999999999.999900')
        self.assertEqual(price_video_units(minimum, billable_seconds=1), 9999999999999999)

    def test_ledger_range_checked_after_rounding(self):
        maximum = CreditPolicy(unit_weight='999999999999.999999', reference_weight=0, minimum=0)
        self.assertEqual(price_video_units(maximum, billable_seconds=100), 10**18 - 1)
        with self.assertRaises(ValueError):
            price_video_units(maximum, billable_seconds=101)
        with self.assertRaises(ValueError):
            price_image_units(replace(maximum, reference_weight='0.000001'), images=100, reference_images=1)
        with self.assertRaises(ValueError):
            price_image_units(maximum, images=2**63 - 1, reference_images=2**63 - 1)

    def test_base_currency_and_exact_conversion(self):
        self.assertEqual((CURRENCY, CREDITS_PER_YUAN), ('CNY', 100))
        self.assertEqual(cny_to_credit_units(1), credit_units(100))
        self.assertEqual(cny_to_credit_units('0.01'), credit_units(1))
        self.assertEqual(cny_to_credit_units('0.000001'), credit_units('0.0001'))
        self.assertEqual(credit_units('0.0001'), 1)
        self.assertEqual(credit_units('12.3'), 123000)
        self.assertEqual(MAX_CREDIT_UNITS, 10**18 - 1)
        self.assertEqual(credit_units('99999999999999.9999'), MAX_CREDIT_UNITS)
        for units in (0, 1, 10, 10_000, MAX_CREDIT_UNITS):
            self.assertEqual(credit_units(format_credits(units)), units)
        self.assertEqual(format_credits(10_000), '1.0000')
        self.assertEqual(format_credits(-1), '-0.0001')

    def test_round_once_per_item_then_apply_minimum(self):
        policy = CreditPolicy(unit_weight='0.000025', reference_weight='0.000025', minimum=0)
        self.assertEqual(price_image_units(policy, images=1, reference_images=1), 1)
        self.assertEqual(price_image_units(policy, images=2, reference_images=1), 1)
        self.assertEqual(price_image_units(replace(policy, minimum='0.000200'), images=2, reference_images=1), 2)
        with self.assertRaises(ValueError):
            price_video_units(policy, billable_seconds=2)
        video = replace(policy, reference_weight=0)
        self.assertEqual(price_video_units(video, billable_seconds=2), 1)
        self.assertEqual(price_video_units(video, billable_seconds=6), 2)
        self.assertEqual(price_video_units(replace(video, minimum='0.000100'), billable_seconds=1), 1)

    def test_image_pricing_matches_decimal_oracle(self):
        for weight, ref, minimum, count, refs in product(
            ('2.000049', '2.000050', '2.000051'), ('0', '0.007601'), ('0', '4.500000'), (1, 3), (0, 2, 4)
        ):
            policy = CreditPolicy(unit_weight=weight, reference_weight=ref, minimum=minimum)
            expected = Decimal(weight) * count + count * refs * Decimal(ref)
            rounded = expected.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
            with self.subTest(policy=policy, count=count, refs=refs):
                self.assertEqual(
                    price_image_units(policy, images=count, reference_images=refs),
                    int(max(rounded, Decimal(minimum)) * 10_000),
                )

    def test_video_price_and_settlement_share_the_same_units(self):
        policy = CreditPolicy(unit_weight='1.123456', reference_weight=0, minimum=0)
        hold = price_video_units(policy, billable_seconds=5)
        actual = price_video_units(policy, billable_seconds=4)
        result = decide_settlement(
            state=CreditState.FROZEN, frozen_units=hold, deadline=10, now=9,
            provider=ProviderState.COMPLETED, delivery=DeliveryState.PUBLISHING, charge_units=actual,
        )
        self.assertEqual((result.settle_units, result.release_units), (44_938, 11_235))


if __name__ == '__main__':
    unittest.main()
