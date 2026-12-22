"""Constrained planning. Only the caller's trusted operational snapshot can affect ranking."""
from dataclasses import dataclass

from . import media_quote, media_validation
from .credit_pricing import credit_units
from .errors import OperationError


@dataclass(frozen=True, slots=True)
class Signals:
    available: bool | None = None
    success_bps: int | None = None
    latency_ms: int | None = None
    # Reserved for a future reviewed scoring source. Never derived from model names.
    creative_score: int | None = None


def recommend(catalog, requirements, *, model=None, preference='balanced', budget=None, count=1, signals=None):
    selected = model or catalog.selected
    models = (catalog.require(selected),) if selected else catalog.models
    options, excluded = [], []
    for priority, name in enumerate(models):
        offer = catalog.offer(name)
        checked = media_validation.validate(catalog.role, name, requirements, offer=offer)
        signal = (signals or {}).get(name, Signals())
        if not checked['valid']:
            excluded.append(dict(model=name, issue=checked['issues'][0]))
            continue
        if signal.available is False:
            excluded.append(dict(model=name, issue=dict(code='route_unavailable', message='该路线暂不可用')))
            continue
        try:
            quote = media_quote.preview(catalog.role, name, requirements, count, offer=offer)
        except OperationError as error:
            if error.failure.code != 'media_estimate_missing':
                raise
            quote = dict(available=False, reason=error.failure.code)
        cost = credit_units(quote['estimated_credits']) if quote['available'] else None
        if budget is not None and (cost is None or cost > budget):
            issue = (dict(code='estimate_incomplete', message='请补齐报价规格并核对价格')
                     if cost is None else dict(code='over_budget', message='预估超出预算，请调整数量或规格'))
            excluded.append(dict(model=name, issue=issue))
            continue
        options.append((priority, name, cost, signal, quote, checked.get('unverified', [])))

    # Do not rank a missing measurement as zero, or compare unlike samples.
    criteria = []
    if options:
        if preference == 'economy' and all(item[2] is not None for item in options):
            criteria.append(('estimated_credits', lambda row: row[2]))
        if preference == 'speed' and all(item[3].latency_ms is not None for item in options):
            criteria.append(('latency_ms', lambda row: row[3].latency_ms))
        if preference == 'quality' and all(item[3].creative_score is not None for item in options):
            criteria.append(('creative_score', lambda row: -row[3].creative_score))
        if all(item[3].success_bps is not None for item in options):
            criteria.append(('success_bps', lambda row: -row[3].success_bps))
    criteria.extend([('current_model', lambda row: row[1] != catalog.current),
                     ('policy_order', lambda row: row[0])])
    options.sort(key=lambda row: tuple(get(row) for _, get in criteria))
    basis = [key for key, _ in criteria]
    requested = {'speed': 'latency_ms', 'quality': 'creative_score', 'economy': 'estimated_credits'}.get(preference)
    return dict(preference=preference, ranking=basis, missing_comparison=requested if requested not in basis else None,
                candidates=[dict(model=name, **({'provider': quote['provider']} if 'provider' in quote else {}),
                                 requires_selection=name != catalog.current, estimate=quote,
                                 reason=('符合已检查规格，沿用当前模型' if name == catalog.current
                                         else '符合已检查规格，需先切换模型') if requirements else '已在会话授权范围内',
                                 unverified=unknown, latency_ms=signal.latency_ms,
                                 success_bps=signal.success_bps, creative_score=signal.creative_score)
                            for _, name, _, signal, quote, unknown in options[:5]],
                match_count=len(options), excluded=excluded[:5], excluded_count=len(excluded))
