"""Offline checks for direct-route selection, approval and original recovery."""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.errors import OperationError
from shared.media_routes import (
    AcceptedRequest, Adapter, ApprovedQuote, MediaRoute, RouteAccess, RouteChoice,
    RouteRef, RouteRegistry, ReconciliationPolicy, Reconciler,
)


IMAGE = Adapter("image", "sync", "v1")
VIDEO = Adapter("video", "async", "v1")
PRIMARY = MediaRoute(
    ref=RouteRef("primary", "v1"), adapter=IMAGE, provider="first", model="sample",
    region="local", account_scope="one", endpoint_ref="official-v1",
    upstream_kind="model", upstream_id="sample-release",
    reconciliation=ReconciliationPolicy(execution_mode="sync", progress_mode="stage"),
    capability_version="cap-v1", price_version="price-v1",
)
PRIVATE = replace(
    PRIMARY, ref=RouteRef("other", "v1"), upstream_kind="deployment",
    provider="second", endpoint_ref="private-v1", account_scope="two",
)
MOVIE = replace(PRIMARY, ref=RouteRef("movie", "v1"), adapter=VIDEO)
CHOICE = RouteChoice(role="image", selection_revision=1, default=PRIMARY.ref)
DIGESTS = {"scope_digest": "a" * 64, "quote_digest": "b" * 64}


def verified(route):
    return RouteAccess(route, "release-report", verified=True, deployed=True, allowed=True)


def registry(*routes, access=()):
    return RouteRegistry(adapters=(IMAGE, VIDEO), routes=routes, access=access, limit=8)


class MediaRoutesTest(unittest.TestCase):
    def setUp(self):
        routes = (PRIMARY, PRIVATE, MOVIE)
        self.catalog = registry(*routes, access=tuple(verified(route) for route in routes))
        self.approved = ApprovedQuote(self.catalog.quote(CHOICE, **DIGESTS), "confirmation-1")
        self.receipt = AcceptedRequest(PRIMARY, "request-1", "task-1")

    def test_capability_flags_and_async_readers_are_enforced(self):
        base = replace(PRIMARY.reconciliation, evidence_id="fixture")
        for field in ("supports_streaming", "supports_task_query", "supports_charge_lookup",
                      "supports_submission_lookup", "supports_cancel"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(base, **{field: 1})
        for fields in (dict(supports_cancel=True), dict(supports_streaming=True),
                       dict(progress_mode="percentage"), dict(progress_mode="preview"),
                       dict(progress_mode="other"), dict(execution_mode="unknown")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                replace(PRIMARY, reconciliation=replace(base, **fields))
        changed = replace(PRIMARY, reconciliation=replace(base, supports_charge_lookup=True))
        with self.assertRaises(ValueError):
            Reconciler(route=changed, lookup_charge=lambda original: None)

        async def reader(original):
            return None

        catalog = RouteRegistry(adapters=(IMAGE,), routes=(changed,), access=(verified(changed),),
                                reconcilers=(Reconciler(route=changed, lookup_charge=reader),), limit=1)
        with self.assertRaises(OperationError):
            catalog.authorize_submission(CHOICE, approved=self.approved, **DIGESTS)
        with self.assertRaises(OperationError):
            catalog.recover(self.receipt)

    def test_roles_and_selection_precedence_are_independent(self):
        session = replace(CHOICE, session=PRIVATE.ref)
        video = RouteChoice(role="video", selection_revision=0, default=MOVIE.ref)
        self.assertEqual(self.catalog.resolve(CHOICE), PRIMARY)
        self.assertEqual(self.catalog.resolve(session), PRIVATE)
        self.assertEqual(self.catalog.resolve(replace(session, explicit=PRIMARY.ref)), PRIMARY)
        self.assertEqual(self.catalog.resolve(video), MOVIE)
        self.assertEqual(self.catalog.authorize_submission(CHOICE, approved=self.approved, **DIGESTS), PRIMARY)

    def test_unsupported_choice_never_falls_back(self):
        for choice in (
            replace(CHOICE, explicit=MOVIE.ref), replace(CHOICE, session=RouteRef("unknown", "v1")),
            replace(CHOICE, explicit=RouteRef("primary", "v2")), replace(CHOICE, default=None),
        ):
            with self.subTest(choice=choice), self.assertRaises(OperationError) as err:
                self.catalog.resolve(choice)
            self.assertEqual(err.exception.failure.code, "generation_route_unavailable")
            self.assertFalse(err.exception.failure.retryable)
            self.assertEqual(err.exception.failure.side_effect_state, "none")

    def test_unverified_disabled_or_unlisted_routes_block_new_requests_only(self):
        for access in ((), (RouteAccess(PRIMARY, "draft"),),
                       (replace(verified(PRIMARY), verified=False),),
                       (replace(verified(PRIMARY), deployed=False),),
                       (replace(verified(PRIMARY), allowed=False),)):
            current = registry(PRIMARY, PRIVATE, access=(*access, verified(PRIVATE)))
            choice = replace(CHOICE, explicit=PRIMARY.ref, default=PRIVATE.ref)
            with self.subTest(access=access), self.assertRaises(OperationError):
                current.authorize_submission(choice, approved=self.approved, **DIGESTS)
            self.assertEqual(current.recover(self.receipt), self.receipt)

    def test_route_or_scope_or_price_change_requires_confirmation(self):
        for choice, digests in (
            (replace(CHOICE, session=PRIVATE.ref), DIGESTS),
            (replace(CHOICE, selection_revision=3), DIGESTS),
            (CHOICE, dict(DIGESTS, scope_digest="c" * 64)),
            (CHOICE, dict(DIGESTS, quote_digest="d" * 64)),
        ):
            with self.subTest(choice=choice), self.assertRaises(OperationError) as err:
                self.catalog.authorize_submission(choice, approved=self.approved, **digests)
            self.assertEqual(err.exception.failure.code, "generation_reconfirmation_required")
            self.assertEqual(err.exception.failure.side_effect_state, "none")
            new = self.catalog.quote(choice, **digests)
            with self.assertRaises(OperationError):
                self.catalog.authorize_submission(choice, approved=new, **digests)
            approved = ApprovedQuote(new, "confirmation-2")
            self.assertEqual(self.catalog.authorize_submission(choice, approved=approved, **digests), new.route)

    def test_same_model_name_cannot_substitute_stale_or_private_bindings(self):
        for field, value in (
            ("provider", "other"), ("account_scope", "other"), ("region", "other"),
            ("endpoint_ref", "private-v1"), ("upstream_kind", "deployment"), ("upstream_id", "other"),
            ("price_version", "v2"), ("capability_version", "v2"), ("model", "other"),
            ("adapter", replace(IMAGE, version="v2")),
        ):
            changed = replace(PRIMARY, **{field: value})
            args = dict(adapters=(changed.adapter,), routes=(changed,), limit=1)
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    RouteRegistry(**args, access=(verified(PRIMARY),))
                current = RouteRegistry(**args, access=(verified(changed),))
                with self.assertRaises(OperationError):
                    current.authorize_submission(CHOICE, approved=self.approved, **DIGESTS)
                with self.assertRaises(OperationError) as err:
                    current.recover(self.receipt)
                self.assertEqual(err.exception.failure.side_effect_state, "accepted")
                self.assertEqual(err.exception.failure.phase, "reconciliation")
                self.assertFalse(err.exception.failure.retryable)

    def test_retained_version_never_uses_replacement_or_receives_new_orders(self):
        replacement = replace(PRIMARY, ref=RouteRef("primary", "v2"))
        current = registry(PRIMARY, replacement, access=(verified(replacement),))
        self.assertEqual(current.recover(self.receipt), self.receipt)
        self.assertEqual(current.resolve(replace(CHOICE, default=replacement.ref)), replacement)
        with self.assertRaises(OperationError):
            current.resolve(CHOICE)
        with self.assertRaises(OperationError):
            registry(replacement).recover(self.receipt)
        with self.assertRaises(ValueError):
            current.recover(self.approved)
        with self.assertRaises(OperationError):
            current.authorize_submission(replace(CHOICE, default=replacement.ref),
                                         approved=self.receipt, **DIGESTS)

    def test_bounded_immutable_registration_rejects_duplicates_and_missing_adapters(self):
        for args in (
            dict(routes=(PRIMARY, PRIMARY)), dict(routes=(PRIMARY, replace(PRIMARY, model="other"))),
            dict(adapters=(IMAGE, IMAGE)), dict(adapters=(VIDEO,)),
            dict(access=(verified(PRIMARY), verified(PRIMARY))),
            dict(limit=0), dict(limit=1, routes=(PRIMARY, PRIVATE)), dict(limit=True),
            dict(routes=[PRIMARY]),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                defaults = dict(routes=(PRIMARY,), adapters=(IMAGE,), limit=8)
                RouteRegistry(**(defaults | args))
        with self.assertRaises(FrozenInstanceError):
            self.approved.quote.route.model = "new"
        with self.assertRaises(TypeError):
            self.catalog._routes[PRIVATE.ref] = PRIMARY

    def test_original_sync_result_can_be_collected_without_task_number(self):
        receipt = AcceptedRequest(PRIMARY, "sync-request", result_ref="protected-result")
        self.assertEqual(registry(PRIMARY).recover(receipt), receipt)
        with self.assertRaises(ValueError):
            AcceptedRequest(PRIMARY, "sync-request")

    def test_no_implicit_coercions_or_raw_endpoints(self):
        for invalid in ("", None, True, [], "a" * 129, "https://private.test/", "bad\n"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                replace(PRIMARY, endpoint_ref=invalid)
        with self.assertRaises(ValueError):
            replace(verified(PRIMARY), evidence_id="")
        with self.assertRaises(ValueError):
            replace(verified(PRIMARY), verified=1)
        with self.assertRaises(ValueError):
            replace(CHOICE, explicit="")
        with self.assertRaises(ValueError):
            replace(CHOICE, selection_revision=True)
        with self.assertRaises(ValueError):
            replace(self.approved.quote, scope_digest="bad")
        with self.assertRaises(ValueError):
            replace(self.receipt, provider_task_id="")
        with self.assertRaises(ValueError):
            replace(PRIMARY, upstream_kind="inferred")


if __name__ == "__main__":
    unittest.main()
