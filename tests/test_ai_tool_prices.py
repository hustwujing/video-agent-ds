"""Offline ai-tool snapshot through offer admission and the same quote path used by the director."""
import hashlib
import json
import unittest
from unittest.mock import patch

from scripts import import_ai_tool_prices as pricing
from shared import direct_runtime, direct_offers, media_quote
from shared.media_capabilities import CANDIDATE_ROUTES, REQUIREMENT_FIELDS
from shared.media_routes import RouteAccess
from test_direct_media_adapters import PROFILES


def fixture():
    def row(model, tier, base, image=0, video=0, *, sound=False):
        return dict(model_name=model, service_type='VIDEO' if tier in ('480p', '720p') else 'IMAGE',
                    quality=tier, has_sound=sound, has_ref_video=False, input_credit_weight=str(base),
                    ref_image_credit_weight=str(image), ref_video_credit_weight=str(video))

    return [
        row('gpt-image-2', '1k/low', 10, 20), row('gpt-image-2', '4k/low', 35, 20),
        row('seedream-5.0-pro', '2k', 60), row('doubao-seedance-2-0', '480p', 50),
        row('happywan', '480p', 30, video=30), row('happywan', '480p', 30, video=30, sound=True),
        row('paiwo-v7', '480p', 30, video=30), row('happywan', '720p', 60, video=60),
    ]


def compile_rows(rows, **changes):
    raw = json.dumps(dict(data=rows)).encode()
    options = dict(sha256=hashlib.sha256(raw).hexdigest(), valid_seconds=300, ttl_seconds=3600)
    options.update(changes)
    return pricing.compile_snapshot(raw, **options)


def probes():
    return [dict(route_id=name, version='v1', price_version='unpriced', account_scope='fixture',
                 endpoint_ref='a'*64, upstream_id=profile[3], active=False) for name, profile in PROFILES.items()]


def load(catalog, offers):
    files = {'direct-catalog.json': catalog, 'direct-offers.json': offers}
    with patch.object(direct_runtime, '_read', side_effect=files.__getitem__):
        return direct_offers.load_offers(direct_runtime.load_catalog())


class PriceImport(unittest.TestCase):
    def test_closed_until_independent_grant_and_all_quotes(self):
        snapshot = compile_rows(fixture())
        catalog, offers = pricing.stage(probes(), snapshot, version='v2')
        self.assertFalse(load(catalog, offers).access)
        for route, offer in zip(catalog, offers, strict=True):
            self.assertFalse(any((route['active'], offer['verified'], offer['allowed'], offer['deployed'])))
            route.update(active=True)
            access = RouteAccess(direct_runtime._route(route), offer['evidence_id'], True, True, True)
            offer.update(verified=True, deployed=True, allowed=True, binding=direct_offers.binding_digest(access))
        enabled = load(catalog, offers)
        expected = {'G1.1': 10, 'G1.2': 30, 'G1.3': 10, 'G1.5': 35, 'A1-T1': 60, 'A1-E1': 60, 'A1-J1': 60,
                    'A2-T8': 400, 'A2-T5A': 250, 'A2-T5': 250, 'A2-C5': 250, 'H1-T22': 660, 'H1-T45': 1350, 'A2-J1': 200,
                    'A2-T1': 200, 'A2-I': 200, 'A2-IA': 200, 'H1-T1': 60, 'H1-D1': 120,
                    'H1-D2': 120, 'H1-D3': 120, 'H1-D4': 300, 'H1-G1': 600, 'PVT1': 90}
        self.assertEqual(len(expected), 24)
        self.assertEqual(set(snapshot['audit']), set(expected))
        self.assertEqual(snapshot['audit']['A1-J1']['key'], ('seedream-5.0-pro', 'IMAGE', '2k', False, False))
        for role, model in CANDIDATE_ROUTES:
            offer = enabled.resolve(role, model)
            for row in offer.samples:
                amount = expected.pop(row['case'])
                request = {k: row[k] for k in REQUIREMENT_FIELDS if k in row}
                estimate = media_quote.preview(role, model, request, 3, offer=offer)
                self.assertEqual(estimate['per_item_credits'], f'{amount}.0000')
                self.assertEqual(estimate['estimated_credits'], f'{amount*3}.0000')
        self.assertFalse(expected)
        self.assertEqual(snapshot['audit']['H1-D1']['reference_seconds'], 2)
        self.assertEqual(snapshot['audit']['H1-D3']['reference_seconds'], 2)
        self.assertEqual(snapshot['audit']['H1-D4']['reference_seconds'], 5)
        self.assertEqual(snapshot['audit']['H1-G1']['key'], ('happywan','VIDEO','720p',False,False))
        self.assertEqual(snapshot['audit']['H1-G1']['reference_seconds'], 5)
        self.assertEqual(snapshot['audit']['H1-D4']['key'], ('happywan','VIDEO','480p',False,False))
        self.assertEqual(snapshot['audit']['A2-IA']['key'][-2:], (False, False))
        offers[0]['prices']['G1.1']['unit_weight'] = 1
        with self.assertRaises(ValueError):
            load(catalog, offers)

    def test_exact_surcharge_and_version_change(self):
        rows = fixture()
        old = compile_rows(rows)
        rows[4].update(ref_video_credit_weight='1.250001')
        changed = compile_rows(rows)
        self.assertNotEqual(old['routes']['happywan']['price_version'], changed['routes']['happywan']['price_version'])
        self.assertEqual(changed['routes']['happywan']['prices']['H1-D2']['unit_weight'], '31.250001')
        self.assertEqual(old['routes']['happywan']['prices']['H1-T1']['unit_weight'], '30.000000')
        self.assertEqual(old['routes']['ark-video'], changed['routes']['ark-video'])

    def test_malformed_missing_duplicate_or_wrong_source_is_rejected(self):
        rows = fixture()
        for bad in (rows[1:], rows + [rows[0]], [dict(rows[0], has_sound=0), *rows[1:]],
                    [dict(rows[0], input_credit_weight=1.2), *rows[1:]],
                    [dict(rows[0], ref_image_credit_weight='-1'), *rows[1:]],
                    [dict(rows[0], quality='1k/medium'), *rows[1:]]):
            with self.assertRaises((ValueError, KeyError)):
                compile_rows(bad)
        with self.assertRaises(ValueError):
            compile_rows(rows, sha256='a'*64)
        with self.assertRaises(ValueError):
            compile_rows(rows, ttl_seconds=0)

    def test_no_in_place_update_or_repricing_active_routes(self):
        source = probes()
        snapshot = compile_rows(fixture())
        for original, version in ((source, 'v1'), (source*2, 'v2'),
                                  ([dict(source[0], active=True, price_version='retained')], 'v2'),
                                  ([dict(source[0], price_version='retained')], 'v2')):
            with self.assertRaises(ValueError):
                pricing.stage(original, snapshot, version=version)
        catalog, offers = pricing.stage(source[:-1], snapshot, version='v2')
        self.assertEqual(len(offers), 4)
        self.assertFalse(load(catalog, offers).access)
        self.assertEqual(source, probes())


if __name__ == '__main__':
    unittest.main()
