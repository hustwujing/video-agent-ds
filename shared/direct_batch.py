"""Bounded, host-only direct quotes. Compile trusted plans before opening the approval transaction."""
from dataclasses import InitVar, asdict, dataclass, field
from decimal import Decimal
import re

from . import credit_ledger, db
from .credit_pricing import MAX_CREDIT_UNITS
from .direct_plan import Plan
from .media_routes import ApprovedQuote, MediaRoute, RouteQuote
from .runtime_config import OPTIONS, value


_TARGET = re.compile('[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
_HEX = re.compile('[0-9a-f]{64}')
_UNITS = re.compile('[1-9][0-9]{0,17}')
_WEIGHTS = ('unit_weight', 'reference_weight', 'minimum')


def _terms(quantity, references, weights):
    # Ledger DECIMAL values preserve six places. Canonicalize exact policy
    # strings and SQL decimals identically, without converting through float.
    return db.fingerprint([quantity, references, [format(Decimal(x), '.6f') for x in weights]])


def _digest(owner, conversation, run, domain, targets, detail):
    return db.fingerprint(['direct-batch-v1', owner, conversation, run, domain, targets, detail])


@dataclass(frozen=True, slots=True, repr=False)
class Batch:
    owner_id: str
    conversation_id: str
    run_id: str
    revision: int
    items: tuple[credit_ledger.Item, ...]
    quotes: tuple[RouteQuote, ...]
    amounts: tuple[int, ...]
    _approved_digest: InitVar[str | None] = field(default=None, kw_only=True)
    quote_digest: str = field(init=False)
    _encoded: str = field(init=False, compare=False)

    @property
    def route(self) -> MediaRoute:
        return self.quotes[0].route

    @property
    def domain(self):
        return self.route.adapter.role

    @property
    def selection_revision(self):
        return self.quotes[0].selection_revision

    @property
    def targets(self):
        return tuple(item.target for item in self.items)

    @property
    def units(self):
        return sum(self.amounts)

    def __post_init__(self, _approved_digest):
        # Compute once outside SQL. Executing N targets must not hash N full batches.
        rows = []
        for item, quote, amount in zip(self.items, self.quotes, self.amounts, strict=True):
            terms = _terms(item.quantity, item.reference_images, (getattr(item.policy, k) for k in _WEIGHTS))
            if quote.quote_digest != db.fingerprint([
                    'direct-quote-v1', quote.scope_digest, asdict(quote.route),
                    quote.selection_revision, asdict(item), amount]):
                raise ValueError('direct quote terms changed')
            rows.append([db.fingerprint(asdict(quote)), str(amount), terms, item.ttl_seconds])
        targets = list(self.targets)
        detail = dict(version=1, revision=self.revision, units=str(self.units), items=rows)
        digest = _digest(self.owner_id, self.conversation_id, self.run_id, self.domain, targets, detail)
        scope = dict(domain=self.domain, shot_ids=targets, quote_digest=digest, direct_batch=detail)
        encoded = db.encode(scope)
        # A reduced new-approval size limit must not strand a frozen order.
        if _approved_digest is not None and (type(_approved_digest) is not str or digest != _approved_digest):
            raise ValueError('direct batch approval mismatch')
        limit = (OPTIONS['GENERATION_SCOPE_MAX_BYTES'][2] if _approved_digest is not None
                 else value('GENERATION_SCOPE_MAX_BYTES'))
        if len(encoded.encode()) > limit:
            raise ValueError('direct batch exceeds scope budget')
        object.__setattr__(self, 'quote_digest', digest)
        object.__setattr__(self, '_encoded', encoded)

    def scope(self):
        """Merge with the exact same generation_scope targets under the parent lock."""
        return db.decode(self._encoded)

    def execution(self, target, *, approval_id, job_id, order_key, lease):
        """Host-only descriptor. Permission is checked under the original SQL locks."""
        from .direct_execution import Execution

        quote = self.quotes[self.targets.index(target)]
        return Execution(owner_id=self.owner_id, conversation_id=self.conversation_id, job_id=job_id,
                         lease=lease, order_key=order_key, target=target, approved=ApprovedQuote(quote, approval_id),
                         input_digest=quote.scope_digest, batch_digest=self.quote_digest)


def compile_batch(plans: list[Plan] | tuple[Plan, ...]) -> Batch:
    """Quote a single paid scope. The returned batch retains no prompts or reference bytes."""
    if type(plans) not in (list, tuple) or not 1 <= len(plans) <= min(
            credit_ledger.MAX_ITEMS, value('GENERATION_SCOPE_TARGET_LIMIT')):
        raise ValueError('invalid direct batch size')
    plans = tuple(plans)
    if any(type(p) is not Plan or type(p.target) is not str or not _TARGET.fullmatch(p.target)
           or type(p.route) is not MediaRoute or len(p.route.account_scope) > 96 for p in plans):
        raise ValueError('invalid direct batch plan')
    if len({p.target for p in plans}) != len(plans):
        raise ValueError('duplicate direct batch target')
    first = plans[0]
    items, quotes, amounts = [], [], []
    for plan in sorted(plans, key=lambda p: p.target):
        if (plan.owner_id, plan.conversation_id, plan.run_id, plan.revision, plan.route, plan.selection_revision) != (
                first.owner_id, first.conversation_id, first.run_id, first.revision, first.route, first.selection_revision):
            raise ValueError('inconsistent direct batch identity')
        result = plan.compile()
        items.append(result.item)
        quotes.append(result.quote)
        amounts.append(result.units)
    batch = Batch(first.owner_id, first.conversation_id, first.run_id, first.revision,
                  tuple(items), tuple(quotes), tuple(amounts))
    if not 1 <= batch.units <= MAX_CREDIT_UNITS:
        raise ValueError('direct batch exceeds credit range')
    return batch


@dataclass(frozen=True, slots=True)
class FrozenTerms:
    total: int
    amount: int
    terms_digest: str
    ttl_seconds: int
    quote_fingerprint: str

    def matches(self, item):
        return (self.amount == item['amount_units']
                and self.terms_digest == _terms(item['quantity'], item['reference_images'],
                                                (item[k] for k in _WEIGHTS)))


def approved_manifest(scope, owner, conversation, run_id, domain, quote_digest) -> dict[str, FrozenTerms] | None:
    """Check the entire persisted batch independent of today's admission limits."""
    if type(scope) is not dict:
        return None
    targets = scope.get('shot_ids')
    detail = scope.get('direct_batch')
    if (type(targets) is not list or not 1 <= len(targets) <= credit_ledger.MAX_ITEMS
            or any(type(t) is not str or not _TARGET.fullmatch(t) for t in targets)
            or sorted(set(targets)) != targets
            or scope.get('run_id', run_id) != run_id or scope.get('domain') != domain
            or type(detail) is not dict or set(detail) != {'version', 'revision', 'units', 'items'}
            or type(detail['version']) is not int or detail['version'] != 1
            or type(detail['revision']) is not int or not 1 <= detail['revision'] < 2**63
            or type(detail['items']) is not list or len(detail['items']) != len(targets)):
        return None
    total = 0
    for row in detail['items']:
        if (type(row) is not list or len(row) != 4 or any(type(x) is not str for x in row[:3])
                or type(row[3]) is not int or not 1 <= row[3] < 2**31
                or not _HEX.fullmatch(row[0]) or not _UNITS.fullmatch(row[1]) or not _HEX.fullmatch(row[2])):
            return None
        total += int(row[1])
    if (total > MAX_CREDIT_UNITS or detail['units'] != str(total)
            or scope.get('quote_digest') != quote_digest
            or _digest(owner, conversation, run_id, domain, targets, detail) != quote_digest):
        return None
    return {target: FrozenTerms(total, int(amount), terms, ttl, fingerprint)
            for target, (fingerprint, amount, terms, ttl) in zip(targets, detail['items'], strict=True)}


def approved_terms(scope, execution, run_id) -> FrozenTerms | None:
    e = execution
    manifest = approved_manifest(scope, e.owner_id, e.conversation_id, run_id, e.route.adapter.role, e.batch_digest)
    terms = manifest and manifest.get(e.target)
    if terms and terms.quote_fingerprint == db.fingerprint(asdict(e.approved.quote)):
        return terms
    return None
