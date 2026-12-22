"""Private, synthetic catalog and price fixtures. No live storage, payments or provider calls."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import direct_offers as pricing, direct_runtime as runtime
from shared.credit_pricing import CreditPolicy, price_image_units, price_video_units
from shared.errors import OperationError
from shared.media_capabilities import capabilities
from shared.media_routes import AcceptedRequest, RouteAccess, RouteChoice
from test_direct_media_adapters import PROFILES, intents


def offer_pair(name='ark-video', *, version='v1', allowed=True, active=True, verified=True,
               deployed=True, ttl_seconds=600, valid_seconds=300, cases=None):
    """Return independent synthetic dicts for direct-catalog.json and direct-offers.json."""
    role, _, model, upstream = PROFILES[name]
    if cases is None:
        cases = [s['case'] for s in capabilities(role, model, route=name)['samples']]
    prices = {case: dict(unit_weight=1, reference_weight=0, minimum=0) for case in cases}
    terms = dict(prices=prices, ttl_seconds=ttl_seconds, valid_seconds=valid_seconds)
    identity = dict(route_id=name, version=version, price_version=pricing.price_version(name, **terms))
    catalog = dict(**identity, account_scope='test', endpoint_ref='a'*64, upstream_id=upstream, active=active)
    access = RouteAccess(runtime._route(catalog), 'test-sale', verified, deployed, allowed)
    offer = dict(**identity, **terms, verified=verified, deployed=deployed, allowed=allowed,
                 evidence_id=access.evidence_id, binding=pricing.binding_digest(access))
    return catalog, offer


def make_offers(*names, **kwargs):
    pairs = [offer_pair(name, **kwargs) for name in (names or ('ark-image', 'ark-video'))]
    rows = {'direct-catalog.json': [p[0] for p in pairs], 'direct-offers.json': [p[1] for p in pairs]}
    with patch.object(runtime, '_read', side_effect=rows.__getitem__):
        return pricing.load_offers(runtime.load_catalog())


def multi_provider(*, alternate=True, default=True):
    """Two controlled deployments of the same protocol. No production credentials."""
    original = offer_pair(active=default)
    catalog, offer = offer_pair(version='v2', active=alternate, cases=['A2-T1'])
    catalog.update(provider='test-secondary', endpoint_ref='b'*64, account_scope='test-local',
                   upstream_id='ep-secondary')
    offer['prices']['A2-T1']['unit_weight'] = 2
    catalog['price_version'] = offer['price_version'] = pricing.price_version(
        'ark-video', ttl_seconds=offer['ttl_seconds'], valid_seconds=offer['valid_seconds'], prices=offer['prices'])
    offer['binding'] = pricing.binding_digest(RouteAccess(runtime._route(catalog), 'test-sale', True, True, True))
    rows = {'direct-catalog.json':[catalog, original[0]], 'direct-offers.json':[offer, original[1]]}
    with patch.object(runtime, '_read', side_effect=rows.__getitem__):
        return pricing.load_offers(runtime.load_catalog())


class OfferTests(unittest.TestCase):
    def test_owned_canary_uses_only_current_sale(self):
        from run_real_direct_orders import selected_offer
        retired, old = offer_pair('ark-video', version='previous', active=False, allowed=False)
        current, sale = offer_pair('ark-video', version='new')
        self.write(self.catalog, retired, current)
        self.write(self.file, old, sale)
        route, chosen = selected_offer(runtime.load_catalog(), 'ark-video')
        self.assertEqual((route.ref.version, chosen), ('new', sale))
        self.write(self.file, old)
        with self.assertRaises(ValueError):
            selected_offer(runtime.load_catalog(), 'ark-video')

    def test_same_model_never_falls_back(self):
        offers = multi_provider()
        self.assertEqual(set(offers.providers('video','sed2')), {'ark','test-secondary'})
        self.assertEqual(offers.resolve('video','sed2').route.provider, 'ark')
        secondary = offers.resolve('video','sed2','test-secondary').route
        self.assertEqual(secondary.upstream_id, 'ep-secondary')
        with self.assertRaises(OperationError):
            multi_provider(default=False).resolve('video','sed2')
        retired = multi_provider(alternate=False)
        for name in ('test-secondary', 'unknown', ''):
            with self.assertRaises(OperationError):
                retired.resolve('video','sed2',name)
        original = AcceptedRequest(secondary, 'original', provider_task_id='video')
        self.assertIs(retired.registry.recover(original), original)
        with self.assertRaises(OperationError):
            retired.registry.resolve(RouteChoice(role='video', selection_revision=2, explicit=secondary.ref))

    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.data' / 'tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.enterContext(patch.object(runtime, 'DATA', self.data))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network forbidden')))
        self.enterContext(patch('shared.db.connect', side_effect=AssertionError('database forbidden')))
        folder = self.data / 'config'
        folder.mkdir(mode=0o700)
        self.catalog = folder / 'direct-catalog.json'
        self.file = folder / 'direct-offers.json'

    @staticmethod
    def write(path, *rows):
        path.write_text(json.dumps({'version': 1, 'routes': rows}))
        path.chmod(0o600)

    def rejected(self, catalog):
        with self.assertRaisesRegex(ValueError, 'direct media offers rejected') as caught:
            pricing.load_offers(catalog)
        self.assertNotIn('PRIVATE', str(caught.exception))

    def test_no_sale_retains_original_and_disallows_legacy_fallback(self):
        empty = pricing.load_offers(None)
        self.assertFalse(empty.installed)
        self.assertFalse(empty.has_model('video', 'sed2'))
        row, sale = offer_pair()
        self.write(self.catalog, row)
        catalog = runtime.load_catalog()
        route = next(iter(catalog.routes.values()))
        accepted = AcceptedRequest(route, 'original', provider_task_id='video')
        choice = RouteChoice(role='video', selection_revision=5, explicit=route.ref)
        stale = catalog.with_access((RouteAccess(route, 'old', True, True, True),))
        unavailable = [pricing.load_offers(stale)]
        for switch in ('active', 'verified', 'deployed', 'allowed'):
            unavailable.append(make_offers(**{switch: False}))
        for offers in unavailable:
            self.assertTrue(offers.installed)
            self.assertTrue(offers.has_model('video', 'sed2'))
            self.assertFalse(offers.has_model('image', 'sed2'))
            self.assertEqual(offers.access, ())
            self.assertIs(offers.registry.recover(accepted), accepted)
            self.assertIsNotNone(offers.registry.reconciler(route).query_task)
            with self.assertRaises(OperationError):
                offers.registry.resolve(choice)
        for offers in [empty, *unavailable]:
            with self.assertRaises(OperationError) as error:
                offers.resolve('video', 'sed2')
            self.assertEqual(error.exception.failure.code, 'generation_route_unavailable')
            self.assertEqual(error.exception.failure.side_effect_state, 'none')
        self.write(self.file, sale)
        self.rejected(None)

    def test_reject_drift_unknown_fields_and_invalid_flags(self):
        row, sale = offer_pair()
        self.write(self.catalog, row)
        catalog = runtime.load_catalog()
        for change in (dict(route_id='unknown'), dict(version='v2'), dict(price_version='old'),
                       dict(secret='PRIVATE'), dict(evidence_id=''), dict(evidence_id='PRIVATE'),
                       dict(allowed=1), dict(verified=False), dict(deployed='true'), dict(binding=None),
                       dict(prices={}), dict(ttl_seconds=601), dict(valid_seconds=1),
                       dict(prices={'A2-T1': dict(unit_weight=2, reference_weight=0, minimum=0)})):
            with self.subTest(fields=list(change)):
                self.write(self.file, {**sale, **change})
                self.rejected(catalog)
        self.write(self.file, sale, sale)
        self.rejected(catalog)
        self.write(self.file, sale)
        for change in (dict(endpoint_ref='b'*64), dict(account_scope='other'), dict(upstream_id='ep-other')):
            self.write(self.catalog, {**row, **change})
            self.rejected(runtime.load_catalog())

    def test_identical_price_range_required_and_positive_exact_amount(self):
        weights = dict(unit_weight=1, reference_weight=0, minimum=0)
        def version(prices, hold=30, valid=2):
            return pricing.price_version('ark-video', ttl_seconds=hold, valid_seconds=valid, prices=prices)
        cases = {'A2-T1': weights}
        for bad in (0, -1, 2**31, 1.0, '1', True, None):
            with self.assertRaises(ValueError):
                version(cases, hold=bad)
            with self.assertRaises(ValueError):
                version(cases, valid=bad)
        for bad in ({}, {'H1-T1': weights}, {'unknown': weights}, {'A2-T1': None}, [], None):
            with self.assertRaises(ValueError):
                version(bad)
        for change in (dict(unit_weight='0.000001'), dict(unit_weight=False), dict(unit_weight=-5),
                       dict(unit_weight=1.0), dict(unit_weight='1e2'), dict(unit_weight=10**12),
                       dict(unit_weight='0.0000001'), dict(reference_weight=1), dict(minimum='1.00001'),
                       dict(free=True), dict(currency='USD')):
            with self.assertRaises(ValueError):
                version({'A2-T1': {**weights, **change}})

    def test_bad_private_files_never_echo_contents(self):
        row, sale = offer_pair()
        self.write(self.catalog, row)
        catalog = runtime.load_catalog()
        self.write(self.file, sale)
        valid = self.file.read_bytes()
        for raw in (valid.replace(b'"allowed":', b'"allowed": true, "allowed":'),
                    b'PRIVATE', b' '*262145, b'['*1100, b'\xff'):
            self.file.write_bytes(raw)
            self.rejected(catalog)
        self.write(self.file, sale)
        self.file.chmod(0o644)
        self.rejected(catalog)
        self.file.chmod(0o600)
        link = self.file.with_suffix('.extra')
        link.hardlink_to(self.file)
        self.rejected(catalog)
        self.file.unlink()
        self.file.symlink_to(link)
        self.rejected(catalog)

    def test_only_sell_exact_verified_samples_and_allow_one_reference_edit(self):
        rows = [offer_pair(name) for name in PROFILES]
        self.write(self.catalog, *(c for c, _ in rows))
        self.write(self.file, *(s for _, s in reversed(rows)))
        catalog = runtime.load_catalog()
        with patch.object(runtime, '_read', wraps=runtime._read) as read:
            offers = pricing.load_offers(catalog)
        read.assert_called_once_with('direct-offers.json')
        self.assertEqual(len(offers.access), len(rows))
        worker = runtime.Runtime(catalog.routes, catalog.active_refs, catalog.registry, {}, None, self.data)
        consumer = worker.with_access(pricing.load_offers(worker).access)
        self.assertIsInstance(consumer, runtime.Runtime)
        self.assertFalse(hasattr(offers, '_bindings'))
        seen = 0
        for name, (role, _, model, _) in PROFILES.items():
            offer = offers.resolve(role, model)
            self.assertEqual((offer.ttl_seconds, offer.valid_seconds), (600, 300))
            choice = RouteChoice(role=role, explicit=offer.route.ref, selection_revision=4)
            self.assertEqual(consumer.registry.resolve(choice), offers.registry.resolve(choice))
            self.assertEqual(consumer.registry.resolve(choice), offer.route)
            self.assertNotIn(offer.route.upstream_id, repr(offer))
            samples = capabilities(role, model, route=name)['samples']
            self.assertEqual(offer.samples, tuple(samples))
            with self.assertRaises(TypeError):
                offer.samples[0]['mode'] = 'unknown'
            for intent in intents(name):
                refs = int(intent.reference_png is not None)
                clean = replace(intent, reference_png=None)
                policy = offer.policy_for(clean, reference_images=refs)
                self.assertEqual(policy, CreditPolicy(unit_weight=1, reference_weight=0, minimum=0))
                if role == 'video':
                    self.assertEqual(price_video_units(policy, billable_seconds=intent.duration_sec),
                                     10_000 * intent.duration_sec)
                    with self.assertRaises(ValueError):
                        offer.policy_for(replace(clean, enable_audio=0))
                if refs:
                    with self.assertRaises(ValueError):
                        offer.policy_for(intent, reference_images=refs)
                with self.assertRaises(ValueError):
                    offer.policy_for(clean, reference_images=1 - refs)
                with self.assertRaises(ValueError):
                    offer.policy_for(clean, reference_images=bool(refs))
                seen += 1
        self.assertEqual(seen, 16)

    def test_price_is_per_exact_case_with_immutable_version(self):
        name = 'ark-image'
        row, sale = offer_pair(name, cases=['A1-T1', 'A1-E1'])
        editor = dict(unit_weight='1.000049', reference_weight='0.250001', minimum='1.0000')
        sale['prices']['A1-E1'] = editor
        version = pricing.price_version(name, prices=sale['prices'], ttl_seconds=600, valid_seconds=300)
        self.assertNotEqual(row['price_version'], version)
        row['price_version'] = sale['price_version'] = version
        access = RouteAccess(runtime._route(row), 'test-sale', True, True, True)
        sale['binding'] = pricing.binding_digest(access)
        self.write(self.catalog, row)
        self.write(self.file, sale)
        offers = pricing.load_offers(runtime.load_catalog())
        offer = offers.resolve('image', 'seedream-5.0-pro')
        square, small, edit = intents(name)
        with self.assertRaises(OperationError):
            offer.policy_for(small)
        self.assertEqual(offer.policy_for(square).unit_weight, 1)
        policy = offer.policy_for(replace(edit, reference_png=None), reference_images=1)
        self.assertEqual(asdict(policy), dict(**editor, free=False))
        self.assertEqual(price_image_units(policy, images=1, reference_images=1), 12_501)
        sale['prices']['A1-T1']['unit_weight'] = 42
        self.write(self.file, sale)
        self.rejected(runtime.load_catalog())
        self.assertEqual(offer.policy_for(square).unit_weight, 1)
        with self.assertRaises(ValueError):
            offer.policy_for(replace(square, prompt=' '))

    def test_prior_approval_cannot_follow_new_price_but_original_task_can_recover(self):
        from shared.media_routes import ApprovedQuote

        old, old_sale = offer_pair(active=False)
        new, new_sale = offer_pair(version='v2', valid_seconds=301)
        self.assertNotEqual(old['price_version'], new['price_version'])
        self.write(self.catalog, new, old)
        self.write(self.file, old_sale, new_sale)
        catalog = runtime.load_catalog()
        offers = pricing.load_offers(catalog)
        old_route = runtime._route(old)
        prior = make_offers('ark-video')
        choice = RouteChoice(role='video', selection_revision=1, explicit=old_route.ref)
        digests = dict(scope_digest='1'*64, quote_digest='2'*64)
        approved = ApprovedQuote(prior.registry.quote(choice, **digests), 'one')
        new_route = offers.resolve('video', 'sed2').route
        with self.assertRaises(OperationError):
            offers.registry.authorize_submission(choice, approved=approved, **digests)
        with self.assertRaises(OperationError) as changed:
            offers.registry.authorize_submission(replace(choice, explicit=new_route.ref),
                                                  approved=approved, **digests)
        self.assertEqual(changed.exception.failure.code, 'generation_reconfirmation_required')
        task = AcceptedRequest(old_route, 'original', provider_task_id='video')
        self.assertIs(offers.registry.recover(task), task)
        self.assertEqual(offers.registry.reconciler(old_route).route, old_route)
        self.assertEqual([entry.route for entry in offers.access], [new_route])


if __name__ == '__main__':
    unittest.main()
