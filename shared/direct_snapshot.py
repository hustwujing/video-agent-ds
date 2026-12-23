"""Private, bounded JSON for original direct plans. No storage or authorization authority."""
from dataclasses import asdict
import re

from . import credit_ledger, db, direct_chain, direct_clips
from .credit_pricing import CreditPolicy, price_image_units, price_video_units
from .direct_batch import Batch, approved_manifest, compile_batch
from .direct_inputs import BoundInput, LoadedInput
from .direct_media import DirectMediaAdapter, MediaIntent
from .direct_plan import Compiled, Plan, video_policy_key
from .media_errors import Scope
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


def _selector(identity, owner, cid, run, kind="image", *, target=None, maximum=None):
    _require(type(identity) is dict)
    if kind == 'tail':
        from . import direct_tail
        base = dict(identity)
        meta = base.pop('continuation', None)
        _selector(base, owner, cid, run, 'video', maximum=direct_tail.MAX_SOURCE)
        direct_tail.validate(identity, target)
        return dict(base, continuation=meta)
    source = identity.get('source')
    common = ('schema', 'owner_id', 'conversation_id', 'source', 'kind', 'ref_digest', 'sha256', 'size', 'version')
    if source == 'asset':
        if 'original' in identity:
            from .reference_formats import valid_original
            _require(maximum is None and valid_original(identity['original'], kind))
            common += ('original',)
        _fields(identity, common + ('asset_id', 'media_type'))
        _require(identity['media_type'] == direct_clips.MIMES[kind] and identity['version'] == identity['ref_digest']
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
             and identity['conversation_id'] == cid and identity['kind'] == ('image' if kind == 'design' else kind)
             and type(identity['size']) is int and 33 <= identity['size'] <= (maximum or direct_clips.LIMITS[kind])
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
        if type(plan.reference) is tuple:
            ref = [source.identity() for source in plan.reference]
        else:
            ref = plan.reference.identity() if plan.reference is not None else None
        rows.append(dict(target=plan.target, profile=indexes[key], ttl_seconds=plan.ttl_seconds, reference=ref))
    body = dict(version=1, owner_id=batch.owner_id, conversation_id=batch.conversation_id, run_id=batch.run_id,
                revision=batch.revision, route=asdict(batch.route), selection_revision=batch.selection_revision,
                quote_digest=batch.quote_digest, direct_batch=batch.scope()['direct_batch'], profiles=profiles, plans=rows)
    body['sha256'] = db.fingerprint(body)
    _inspect(body, batch.quote_digest, limit=value('GENERATION_INPUT_MAX_BYTES'))
    return body


def _profiles(rows, count, adapter):
    _require(type(rows) is list and 0 < len(rows) <= count)
    profiles = []
    for row in rows:
        _fields(row, ('intent', 'policy'))
        intent = MediaIntent(**_fields(row['intent'], _FIELDS))
        policy = CreditPolicy(**_fields(row['policy'], ('unit_weight', 'reference_weight', 'minimum', 'free')))
        _require(type(intent.prompt) is str and intent.prompt.strip() and policy.free is False)
        references = int(intent.mode in ('edit_image', direct_chain.MODE))
        adapter.validate_profile(intent, reference_images=direct_clips.image_count(intent))
        if adapter.route.adapter.role == 'image':
            quantity = 1
            units = price_image_units(policy, images=quantity, reference_images=references)
        else:
            quantity = intent.duration_sec
            units = price_video_units(policy, billable_seconds=quantity)
        profiles.append((intent, policy, quantity, references, units))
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
    _require(all(type(k) is str and re.fullmatch('[0-9a-f]{32}', k) for k in (owner, cid))
             and type(run) is str and re.fullmatch('[A-Za-z0-9_.-]{1,80}', run)
             and len(route.account_scope) <= 96)
    preview = Scope(owner, 'preview', 'preview', 'preview', 'preview', 'preview', route.ref.version)
    profiles = _profiles(body['profiles'], len(rows), DirectMediaAdapter(route, preview))
    fields = ('target', 'profile', 'ttl_seconds', 'reference')
    targets = [_fields(row, fields)['target'] for row in rows]
    scope = dict(shot_ids=targets, domain=route.adapter.role, quote_digest=digest, direct_batch=body['direct_batch'])
    manifest = approved_manifest(scope, owner, cid, run, route.adapter.role, digest)
    _require(manifest and type(revision) is int and revision == body['direct_batch']['revision'])
    items, quotes, amounts, inputs = [], [], [], []
    used = 0
    for row in rows:
        index, target, ref = row['profile'], row['target'], row['reference']
        _require(type(index) is int and 0 <= index <= used and index < len(profiles))
        used += int(index == used)
        intent, policy, quantity, references, units = profiles[index]
        terms = manifest[target]
        _require(type(row['ttl_seconds']) is int and row['ttl_seconds'] == terms.ttl_seconds)
        kinds = direct_clips.kinds(intent)
        if intent.mode == direct_chain.MODE:
            _require(direct_chain.symbolic(ref))
        elif kinds:
            _require(type(ref) is list and len(ref) == len(kinds))
            _require('tail' not in kinds or len(rows) == 1)
            ref = [_selector(r, owner, cid, run, k, target=target) for r, k in zip(ref, kinds, strict=True)]
            from . import direct_gesture
            if intent.mode == direct_gesture.MODE:
                _require(len(rows) == 1 and target == direct_gesture.TARGET)
                direct_gesture.check_originals(ref)
            _require(all(r['source'] == 'asset' for r in ref) and len({r['asset_id'] for r in ref}) == len(ref))
        else:
            if ref is not None:
                ref = _selector(ref, owner, cid, run)
            _require(references == int(ref is not None))
        _require(units == terms.amount)
        scope_id = db.fingerprint(['direct-input-v1', owner, cid, run, target, revision, asdict(intent), ref])
        item = credit_ledger.Item(target, route.adapter.role, policy, quantity, references, terms.ttl_seconds)
        quote_id = db.fingerprint(['direct-quote-v1', scope_id, asdict(route), selection, asdict(item), units])
        key = video_policy_key(owner, cid, run, target, route, intent, ref)
        quotes.append(RouteQuote(route, selection, scope_id, quote_id, key))
        items.append(item)
        amounts.append(units)
        inputs.append((intent, ref))
    _require(used == len(profiles))
    direct_chain.validate(targets, inputs)
    # Rebuilding Batch recomputes every quote fingerprint, ledger terms and
    # the full ordered scope. No image bytes or provider requests are needed.
    batch = Batch(owner, cid, run, revision, tuple(items), tuple(quotes), tuple(amounts), _approved_digest=digest)
    _require(batch.scope() == scope)
    return batch, inputs


def _approved(snapshot, digest):
    _require(type(digest) is str and _HEX.fullmatch(digest))
    return _inspect(snapshot, digest)


def batch_manifest(snapshot, *, expected_quote_digest: str) -> Batch:
    """Rebuild the approved batch for accounting without loading any files."""
    return _approved(snapshot, expected_quote_digest)[0]


def reference_identities(snapshot, *, expected_quote_digest: str) -> dict:
    """Selectors only. The host must separately authorize and reload each exact original."""
    batch, inputs = _approved(snapshot, expected_quote_digest)
    return {item.target: ref for item, (_, ref) in zip(batch.items, inputs, strict=True) if ref is not None}


def _entry(batch, inputs, index, reference=None) -> tuple[Plan, Compiled]:
    item = batch.items[index]
    intent, _ = inputs[index]
    plan = Plan(owner_id=batch.owner_id, conversation_id=batch.conversation_id, run_id=batch.run_id,
                target=item.target, revision=batch.revision, route=batch.route, selection_revision=batch.selection_revision,
                intent=intent, policy=item.policy, ttl_seconds=item.ttl_seconds, reference=reference)
    return plan, Compiled(intent, batch.quotes[index], item, batch.amounts[index])


def _one(snapshot, digest, target):
    _require(type(target) is str and 0 < len(target) <= 96)
    batch, inputs = _approved(snapshot, digest)
    targets = batch.targets
    _require(target in targets)
    return batch, inputs, targets.index(target)


def recover_one(snapshot, *, expected_quote_digest: str, target: str) -> tuple[Plan, Compiled]:
    """Metadata only for a host-fenced existing intent. Never authorize or send from this result."""
    return _entry(*_one(snapshot, expected_quote_digest, target))


def _restore(batch, inputs, index, reference):
    from .direct_tail import Tail
    _, ref = inputs[index]
    if ref is None:
        _require(reference is None)
    elif direct_chain.symbolic(ref):
        _require(type(reference) is direct_chain.Parent and reference.loaded is not None and reference.identity() == ref)
    elif type(ref) is list:
        _require(type(reference) is tuple and len(reference) == len(ref)
                 and all(type(loaded) is (Tail if 'continuation' in expected else LoadedInput) and loaded.identity() == expected
                         for loaded, expected in zip(reference, ref, strict=True)))
    else:
        _require(type(reference) is LoadedInput and type(reference.bound) is BoundInput
                 and type(reference.data) is bytes and reference.size == ref['size']
                 and db.encode(reference.identity()) == db.encode(ref))
    plan, original = _entry(batch, inputs, index, reference)
    compiled = plan.compile()
    _require(compiled.quote == original.quote and compiled.item == original.item and compiled.units == original.units)
    return plan


def decode_one(snapshot, *, expected_quote_digest: str, target: str, reference: LoadedInput | direct_chain.Parent | tuple[LoadedInput, ...] | None = None) -> Plan:
    """Compile just the selected item after the host reloads its authorized original."""
    return _restore(*_one(snapshot, expected_quote_digest, target), reference)


def decode(snapshot, *, expected_quote_digest=None, references=None) -> tuple[Plan, ...]:
    """Restore private plans. For live execution always bind the independently approved digest."""
    batch, inputs = _inspect(snapshot, expected_quote_digest)
    loaded = {} if references is None else references
    required = {item.target for item, (_, ref) in zip(batch.items, inputs, strict=True) if ref is not None}
    _require(type(loaded) is dict and len(loaded) == len(required) and set(loaded) == required)
    return tuple(_restore(batch, inputs, index, loaded.get(item.target)) for index, item in enumerate(batch.items))
