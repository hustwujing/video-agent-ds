"""Private, bounded JSON for original direct plans. No storage or authorization authority."""
from dataclasses import asdict, replace
import re

from . import credit_ledger, db
from .credit_pricing import CreditPolicy
from .direct_batch import approved_manifest, compile_batch
from .direct_inputs import LoadedInput
from .direct_media import MediaIntent
from .direct_plan import Plan
from .media_capabilities import CANDIDATE_PROMPT_LIMIT
from .media_routes import Adapter, MediaRoute, ReconciliationPolicy, RouteQuote, RouteRef
from .runtime_config import OPTIONS, value
from .run_state import TAKE_INPUT_MARKERS


_HEX = re.compile('[0-9a-f]{64}')
_PRIVATE = re.compile(
    r'(?i)://|data:\s*(?:image|audio|video)/|;base64,|\bbearer\s+|\bsk-[a-z0-9_-]{12,}'
    r'|(?:authorization|cookie|api[-_ ]?key|password|secret|token|signature)["\x27]?\s*[:=：]')
_FIELDS = ('mode', 'prompt', 'resolution', 'aspect_ratio', 'quality', 'duration_sec', 'enable_audio')
_MAX_BYTES = OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]


def _require(ok):
    if not ok:
        raise ValueError('直连原计划或授权摘要无效')


def _fields(row, keys):
    _require(type(row) is dict and len(row) == len(keys) and all(k in row for k in keys))
    return row


def _bounded(obj, limit):
    # Refuse deep trees, aliases with exponential expansion and non-JSON types
    # before allocating a canonical representation for hashing.
    left = limit
    nodes = 8192

    def visit(value, depth):
        nonlocal nodes, left
        nodes -= 1
        _require(depth <= 6 and nodes >= 0)
        if type(value) is dict:
            _require(len(value) <= 20)
            for key, child in value.items():
                _require(type(key) is str and len(key) <= 40)
                visit(child, depth + 1)
        elif type(value) is list:
            _require(len(value) <= credit_ledger.MAX_ITEMS)
            for child in value:
                visit(child, depth + 1)
        elif type(value) is str:
            left -= len(value)
            _require(left >= 0 and len(value) <= CANDIDATE_PROMPT_LIMIT and not _PRIVATE.search(value))
        else:
            _require(value is None or type(value) is bool or type(value) is int and 0 <= value < 2**64)

    visit(obj, 0)
    _require(len(db.encode(obj).encode()) <= limit)


def _route(row):
    data = dict(_fields(row, ('ref', 'adapter', 'provider', 'region', 'account_scope', 'endpoint_ref', 'model',
                              'upstream_kind', 'upstream_id', 'capability_version', 'price_version', 'reconciliation')))
    data['ref'] = RouteRef(**_fields(data['ref'], ('route_id', 'version')))
    data['adapter'] = Adapter(**_fields(data['adapter'], ('role', 'protocol', 'version')))
    data['reconciliation'] = ReconciliationPolicy(**_fields(data['reconciliation'], (
        'execution_mode', 'progress_mode', 'supports_streaming', 'supports_task_query',
        'supports_submission_lookup', 'supports_charge_lookup', 'supports_cancel', 'evidence_id')))
    return MediaRoute(**data)


def _selector(identity, owner, cid, run):
    _require(type(identity) is dict)
    source = identity.get('source')
    common = ('schema', 'owner_id', 'conversation_id', 'source', 'kind', 'ref_digest', 'sha256', 'size', 'version')
    if source == 'asset':
        _fields(identity, common + ('asset_id', 'media_type'))
        _require(identity['media_type'] == 'image/png' and identity['version'] == identity['ref_digest']
                 and type(identity['asset_id']) is str and re.fullmatch('[0-9a-f]{32}', identity['asset_id']))
    else:
        _require(source in ('take', 'reference'))
        extra = ('take_id',) if source == 'take' else ('stage', 'index')
        _fields(identity, common + ('run_id', 'item_id') + extra)
        item, version = identity['item_id'], identity['version']
        _require(identity['run_id'] == run and type(item) is str and re.fullmatch(r'[\w.-]{1,100}', item)
                 and item not in ('.', '..'))
        if source == 'take':
            _require(type(version) is int and 0 < version < 2**63 and identity['take_id'] == f'{item}_v{version}')
        else:
            _require(identity['stage'] in ('video_shots', 'design_image_stage') and version == identity['ref_digest']
                     and type(identity['index']) is int and 0 <= identity['index'] < TAKE_INPUT_MARKERS)
    _require(identity['schema'] == 'direct-input/v1' and identity['owner_id'] == owner
             and identity['conversation_id'] == cid and identity['kind'] == 'image'
             and type(identity['size']) is int and 0 < identity['size'] <= 1_316_572
             and all(type(identity[k]) is str and _HEX.fullmatch(identity[k]) for k in ('sha256', 'ref_digest')))
    return dict(identity)


def encode(plans) -> dict:
    """Build only from trusted host Plans before approval. Never pass raw input bytes into JSON."""
    _require(type(plans) in (list, tuple) and 0 < len(plans) <= credit_ledger.MAX_ITEMS)
    plans = tuple(plans)
    batch = compile_batch(plans)
    profiles, indexes, rows = [], {}, []
    for plan in sorted(plans, key=lambda p: p.target):
        intent = {k: getattr(plan.intent, k) for k in _FIELDS}
        profile = dict(intent=intent, policy=asdict(plan.policy))
        key = db.fingerprint(profile)
        if key not in indexes:
            indexes[key] = len(profiles)
            profiles.append(profile)
        ref = plan.reference.identity() if plan.reference is not None else None
        rows.append(dict(target=plan.target, profile=indexes[key], ttl_seconds=plan.ttl_seconds, reference=ref))
    body = dict(version=1, owner_id=batch.owner_id, conversation_id=batch.conversation_id, run_id=batch.run_id,
                revision=batch.revision, route=asdict(batch.route), selection_revision=batch.selection_revision,
                quote_digest=batch.quote_digest, direct_batch=batch.scope()['direct_batch'], profiles=profiles, plans=rows)
    body['sha256'] = db.fingerprint(body)
    _inspect(body, batch.quote_digest, limit=value('GENERATION_INPUT_MAX_BYTES'))
    return body


def _profiles(rows, count):
    _require(type(rows) is list and 0 < len(rows) <= count)
    profiles = []
    for row in rows:
        _fields(row, ('intent', 'policy'))
        intent = MediaIntent(**_fields(row['intent'], _FIELDS))
        policy = CreditPolicy(**_fields(row['policy'], ('unit_weight', 'reference_weight', 'minimum', 'free')))
        _require(type(intent.prompt) is str and intent.prompt.strip() and policy.free is False)
        profiles.append((intent, policy))
    _require(len(set(db.fingerprint(row) for row in rows)) == len(rows))
    return profiles


def _inspect(snapshot, expected, *, limit=_MAX_BYTES):
    _bounded(snapshot, limit)
    _fields(snapshot, ('version', 'owner_id', 'conversation_id', 'run_id', 'revision', 'route', 'selection_revision',
                       'quote_digest', 'direct_batch', 'profiles', 'plans', 'sha256'))
    _require(type(snapshot['version']) is int and snapshot['version'] == 1)
    body = dict(snapshot)
    checksum = body.pop('sha256')
    _require(checksum == db.fingerprint(body))
    owner, cid, run = body['owner_id'], body['conversation_id'], body['run_id']
    revision, selection = body['revision'], body['selection_revision']
    route = _route(body['route'])
    digest, rows = body['quote_digest'], body['plans']
    _require(type(digest) is str and _HEX.fullmatch(digest) and (expected is None or digest == expected)
             and type(rows) is list and 0 < len(rows) <= credit_ledger.MAX_ITEMS)
    profiles = _profiles(body['profiles'], len(rows))
    fields = ('target', 'profile', 'ttl_seconds', 'reference')
    targets = [_fields(row, fields)['target'] for row in rows]
    scope = dict(shot_ids=targets, domain=route.adapter.role, quote_digest=digest, direct_batch=body['direct_batch'])
    manifest = approved_manifest(scope, owner, cid, run, route.adapter.role, digest)
    _require(manifest and type(revision) is int and revision == body['direct_batch']['revision'])
    parsed = []
    used = 0
    for row in rows:
        index, target, ref = row['profile'], row['target'], row['reference']
        _require(type(index) is int and 0 <= index <= used and index < len(profiles))
        used += int(index == used)
        intent, policy = profiles[index]
        terms = manifest[target]
        _require(type(row['ttl_seconds']) is int and row['ttl_seconds'] == terms.ttl_seconds)
        if ref is not None:
            ref = _selector(ref, owner, cid, run)
        _require((intent.mode == 'edit_image') == (ref is not None))
        plan = Plan(owner_id=owner, conversation_id=cid, run_id=run, target=target, revision=revision, route=route,
                    selection_revision=selection, intent=intent, policy=policy, ttl_seconds=terms.ttl_seconds)
        # Check the original selector before the host even considers loading an
        # asset. Revalidate against actual bytes and Plan.compile on decode.
        scope_id = db.fingerprint(['direct-input-v1', owner, cid, run, target, revision, asdict(intent), ref])
        media = route.adapter.role
        item = credit_ledger.Item(target, media, policy, 1 if media == 'image' else intent.duration_sec,
                                  int(ref is not None), terms.ttl_seconds)
        quote_id = db.fingerprint(['direct-quote-v1', scope_id, asdict(route), selection, asdict(item), terms.amount])
        quote = RouteQuote(route, selection, scope_id, quote_id)
        _require(db.fingerprint(asdict(quote)) == terms.quote_fingerprint)
        parsed.append((plan, ref, quote, terms.amount))
    _require(used == len(profiles))
    return parsed


def reference_identities(snapshot, *, expected_quote_digest: str) -> dict:
    """Selectors only. The host must separately authorize and reload each exact original."""
    _require(type(expected_quote_digest) is str and _HEX.fullmatch(expected_quote_digest))
    return {plan.target: ref for plan, ref, _, _ in _inspect(snapshot, expected_quote_digest) if ref is not None}


def decode(snapshot, *, expected_quote_digest=None, references=None) -> tuple[Plan, ...]:
    """Restore private plans. For live execution always bind the independently approved digest."""
    parsed = _inspect(snapshot, expected_quote_digest)
    inputs = {} if references is None else references
    _require(type(inputs) is dict and len(inputs) <= len(parsed)
             and set(inputs) == {plan.target for plan, ref, _, _ in parsed if ref is not None})
    plans = []
    for plan, ref, quote, amount in parsed:
        if ref is not None:
            loaded = inputs[plan.target]
            _require(type(loaded) is LoadedInput and db.encode(loaded.identity()) == db.encode(ref))
            plan = replace(plan, reference=loaded)
        result = plan.compile()
        _require(result.quote == quote and result.units == amount)
        plans.append(plan)
    return tuple(plans)
