"""Compile an offline ai-tool user price snapshot. Never enables sales or reads provider credentials."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat

from shared import credit_pricing as money, direct_offers, direct_runtime
from shared.media_capabilities import CANDIDATE_ROUTES, capabilities
from shared.media_routes import RouteAccess


# Only billing tiers with a known output profile. Custom boundary probes have no corresponding SKU.
_IMAGES = {
    'gpt-image-2': {('1024x1024', 'low'): '1k/low', ('1344x576', 'low'): '1k/low',
                    ('3840x2160', 'low'): '4k/low'},
    'seedream-5.0-pro': {('2048x2048', None): '2k'},
}
_VIDEO = {'sed2': ('doubao-seedance-2-0', 4), 'happywan': ('happywan', 2), 'paiwo-v7': ('paiwo-v7', 3)}
_CASES = {
    'openai-image': {'G1.1', 'G1.2', 'G1.3', 'G1.5'},
    'ark-image': {'A1-T1', 'A1-E1', 'A1-J1'},
    'ark-video': {'A2-T1', 'A2-T8', 'A2-T5A', 'A2-T5', 'A2-C5', 'A2-J1', 'A2-I', 'A2-IA'},
    'happywan': {'H1-T1', 'H1-T22', 'H1-T45', 'H1-D1', 'H1-D2', 'H1-D3', 'H1-D4', 'H1-G1'},
    'pixverse-v7': {'PVT1'},
}
_MAX_BYTES = 1024 * 1024


def _require(ok):
    if not ok:
        raise ValueError('unrecognized or inconsistent price snapshot')


def _rates(data):
    _require(type(data) is list and 0 < len(data) <= 2048)
    result = {}
    models = set(_IMAGES) | {v[0] for v in _VIDEO.values()}
    for row in data:
        _require(type(row) is dict and type(row['model_name']) is str)
        if row['model_name'] not in models:
            continue
        key = tuple(row[k] for k in ('model_name', 'service_type', 'quality', 'has_sound', 'has_ref_video'))
        _require(type(key[1]) is str and type(key[2]) is str and type(key[3]) is bool
                 and type(key[4]) is bool and key not in result)
        weights = tuple(money._scaled(row[k], 6, k) for k in (
            'input_credit_weight', 'ref_image_credit_weight', 'ref_video_credit_weight'))
        # Public list prices omit private floors. Never invent an additional minimum.
        minimum = money._scaled(row.get('min_charge_credits', 0), 6, 'minimum')
        result[key] = (*weights, minimum)
    return result


def _decimal(micros):
    return f'{micros // 1_000_000}.{micros % 1_000_000:06d}'


def _price(rates, model, sample, profiles):
    seconds = 0
    if model in _IMAGES:
        tier = _IMAGES[model][sample['resolution'], sample.get('quality')]
        key = (model, 'IMAGE', tier, False, False)
    else:
        name, duration = _VIDEO[model]
        duration = {'A2-T8': 8, 'A2-T5A': 5, 'A2-T5': 5, 'A2-C5': 5, 'H1-T22': 22, 'H1-T45': 45, 'H1-D4': 5, 'H1-G1': 5}.get(sample['case'], duration)
        gesture = sample['case'] == 'H1-G1'
        if gesture:
            _require(model == 'happywan' and sample['mode'] == 'template_to_video'
                     and sample['aspect_ratio'] == '9:16' and sample['reference_videos'] == 1)
        _require(sample['resolution'] == ('720p' if gesture else '480p') and sample['duration_sec'] == duration)
        # HappyWan bills reference seconds separately, always on the non-reference row.
        if sample['reference_videos']:
            profile = profiles[sample['mode']]
            if sample['mode'] in ('dual_reference_to_video', 'template_to_video'):
                pair, = [entry for entry in profile['combinations'] if entry['duration_sec'] == duration]
                _require(sample['reference_images'] == 1 and not sample['reference_audios'] and not sample['enable_audio'])
                visual = pair['video']
            else:
                visual = profile['visual']
            _require(model == 'happywan' and sample['reference_videos'] == 1 and visual['kind'] == 'video'
                     and visual['duration_sec'] == duration and duration in (2, 5))
            seconds = visual['duration_sec']
        key = (name, 'VIDEO', sample['resolution'], sample['enable_audio'], False)
        # Seedance 2.0 only publishes the common sound tier for this profile.
        if key not in rates and model == 'sed2' and sample['enable_audio']:
            key = (name, 'VIDEO', '480p', False, False)
    unit, image, video, minimum = rates[key]
    _require(unit > 0 and (not video if model in _IMAGES else not image))
    # Approved input and output lengths are equal (2s or 5s). Preserve both source
    # weights in the audit file. The existing per-output-second ledger is exact here.
    weight = unit + (video if seconds else 0)
    policy = dict(unit_weight=_decimal(weight), reference_weight=_decimal(image), minimum=_decimal(minimum))
    return policy, dict(key=key, input_credit_weight=_decimal(unit), ref_image_credit_weight=_decimal(image),
                        ref_video_credit_weight=_decimal(video), reference_seconds=seconds)


def compile_snapshot(raw, sha256, *, ttl_seconds, valid_seconds):
    _require(0 < len(raw) <= _MAX_BYTES and hashlib.sha256(raw).hexdigest() == sha256)
    doc = json.loads(raw.decode('utf-8'), object_pairs_hook=direct_runtime._unique)
    rates = _rates(doc['data'])
    routes, audit = {}, {}
    for (role, model), route in CANDIDATE_ROUTES.items():
        if route not in _CASES:
            continue
        detail = capabilities(role, model, route=route)
        prices = {}
        for sample in detail['samples']:
            case = sample['case']
            if case in _CASES[route]:
                _require(case not in audit)
                prices[case], audit[case] = _price(rates, model, sample, detail.get('reference_profiles', {}))
        _require(prices.keys() == _CASES[route])
        terms = dict(prices=prices, ttl_seconds=ttl_seconds, valid_seconds=valid_seconds)
        routes[route] = dict(**terms, price_version=direct_offers.price_version(route, **terms))
    _require(routes.keys() == _CASES.keys())
    return dict(source_sha256=sha256, routes=routes, audit=audit)


def stage(catalog, compiled, *, version):
    """Prepare new disabled bindings from a single unpriced probe version per route."""
    staged, offers, seen = [], [], set()
    _require(0 < len(catalog) <= len(_CASES))
    for row in catalog:
        original = direct_runtime._route(row)
        name = original.ref.route_id
        _require(not row['active'] and original.price_version == 'unpriced'
                 and original.ref.version != version and name not in seen)
        seen.add(name)
        terms = compiled['routes'][name]
        updated = dict(row, version=version, price_version=terms['price_version'])
        access = RouteAccess(direct_runtime._route(updated), 'ai-tool-' + compiled['source_sha256'])
        staged.append(updated)
        offers.append(dict(**terms, route_id=name, version=version, verified=False, deployed=False,
                           allowed=False, evidence_id=access.evidence_id, binding=direct_offers.binding_digest(access)))
    return staged, offers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='Private copy of /api/credit/billing/policies')
    parser.add_argument('--sha256', required=True, help='Reviewed source file SHA-256')
    parser.add_argument('--ttl-seconds', type=int, required=True, help='Candidate hold duration')
    parser.add_argument('--valid-seconds', type=int, required=True, help='Candidate approval duration')
    parser.add_argument('--output', type=Path, help='Create a new private audit file. Default is dry-run.')
    args = parser.parse_args()
    try:
        fd = os.open(args.source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            _require(stat.S_ISREG(os.fstat(fd).st_mode))
            result = compile_snapshot(stream.read(_MAX_BYTES + 1), args.sha256,
                                      ttl_seconds=args.ttl_seconds, valid_seconds=args.valid_seconds)
        if args.output:
            payload = json.dumps(result, sort_keys=True, indent=2).encode()
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload)
        print(json.dumps(dict(written=bool(args.output), routes=len(result['routes']), cases=len(result['audit']))))
    except (TypeError, KeyError, ValueError, RecursionError, OSError) as error:
        parser.exit(1, f'Price import failed ({type(error).__name__})\n')


if __name__ == '__main__':
    main()
