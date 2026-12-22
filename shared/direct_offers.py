"""Host-only new-sale policy. Original requests recover through the retained route registry."""
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType

from . import db, direct_runtime
from .credit_pricing import CreditPolicy, price_image_units, price_video_units
from .direct_media import DirectMediaAdapter, MediaIntent
from .errors import Failure, OperationError
from .media_capabilities import CANDIDATE_ROUTES, capabilities
from .media_errors import Scope
from .runtime_config import direct_sales_enabled
from .media_routes import MediaRoute, RouteAccess, RouteRef, RouteRegistry


_MODELS = {name: key for key, name in CANDIDATE_ROUTES.items()}
_WEIGHTS = {'unit_weight', 'reference_weight', 'minimum'}
_KEYS = {'route_id', 'version', 'price_version', 'valid_seconds', 'ttl_seconds', 'prices',
         'evidence_id', 'verified', 'deployed', 'allowed', 'binding'}
_PROFILE = ('mode', 'resolution', 'aspect_ratio', 'quality', 'duration_sec', 'enable_audio')


def _require(ok):
    if not ok:
        raise ValueError('invalid direct offer')


def _terms(route_id, *, ttl_seconds, valid_seconds, prices):
    _require(type(route_id) is str and route_id in _MODELS)
    _require(all(type(n) is int and 0 < n < 2**31 for n in (ttl_seconds, valid_seconds)))
    role, model = _MODELS[route_id]
    samples = capabilities(role, model, route=route_id)['samples']
    _require(type(prices) is dict and 0 < len(prices) <= len(samples))
    rows = []
    for sample in samples:
        if sample['case'] not in prices:
            continue
        weights = prices[sample['case']]
        _require(type(weights) is dict and weights.keys() == _WEIGHTS)
        policy = CreditPolicy(**weights)
        if role == 'image':
            price_image_units(policy, images=1, reference_images=sample['reference_images'])
        else:
            price_video_units(policy, billable_seconds=sample['duration_sec'])
        rows.append((sample, policy))
    _require(len(rows) == len(prices))
    # Bind the observed parameters too. Reusing a case ID for a different
    # spec, or changing a single weight or deadline, must invalidate the quote.
    digest = db.fingerprint(['direct-price-v1', route_id, ttl_seconds, valid_seconds,
                             [[s, asdict(p)] for s, p in rows]])
    return digest, rows


def price_version(route_id, *, ttl_seconds, valid_seconds, prices) -> str:
    """Provisioning helper for the immutable catalog price_version, without credentials."""
    version, _ = _terms(route_id, ttl_seconds=ttl_seconds, valid_seconds=valid_seconds, prices=prices)
    return version


def binding_digest(access: RouteAccess) -> str:
    """Provisioning cross-check for one exact deployment, evidence ID and admin decision."""
    _require(type(access) is RouteAccess)
    return db.fingerprint(['direct-access-v1', asdict(access)])


@dataclass(frozen=True, slots=True, repr=False)
class Offer:
    route: MediaRoute
    ttl_seconds: int
    valid_seconds: int
    samples: tuple[Mapping, ...]
    _policies: Mapping[str, CreditPolicy]
    _adapter: DirectMediaAdapter

    def policy_for(self, intent: MediaIntent, *, reference_images: int = 0) -> CreditPolicy:
        """Quote an exact plan profile. The host supplies the authorized reference count."""
        self._adapter.validate_profile(intent, reference_images=reference_images)
        if intent.reference_png is not None:
            raise ValueError('请单独提供已授权的参考图，报价参数不能包含图片数据')
        for row in self.samples:
            if (row['reference_images'] == reference_images
                    and all(row.get(k) == getattr(intent, k) for k in _PROFILE)):
                return self._policies[row['case']]
        raise OperationError(Failure(
            'generation_route_unavailable', '当前生成规格尚未开放报价', 'authorization',
            '请保留原方案，选择已开放的规格后重新报价并确认'))


@dataclass(frozen=True, slots=True, repr=False)
class Offers:
    registry: RouteRegistry
    access: tuple[RouteAccess, ...]
    _models: frozenset[tuple[str, str]]
    _enabled: Mapping[tuple[str, str, str], Offer]

    @property
    def installed(self) -> bool:
        return bool(self._models)

    def has_model(self, role: str, model: str) -> bool:
        """Installed, including retained and disabled versions. Never use legacy fallback."""
        return type(role) is str and type(model) is str and (role, model) in self._models

    def providers(self, role: str, model: str) -> tuple[str, ...]:
        return tuple(p for r, m, p in self._enabled if (r, m) == (role, model))

    def resolve(self, role: str, model: str, provider: str | None = None) -> Offer:
        if self.has_model(role, model):
            if provider is None:
                name = CANDIDATE_ROUTES[role, model]
                provider = direct_runtime._ENDPOINTS[name][0]
            if type(provider) is str and (offer := self._enabled.get((role, model, provider))) is not None:
                return offer
        raise OperationError(Failure(
            'generation_route_unavailable', '当前模型或供应商尚未开放生成', 'authorization',
            '请保留原方案，选择可用模型和供应商后重新报价并确认'))


def _parse(catalog, row):
    _require(type(row) is dict and row.keys() == _KEYS)
    route = catalog.routes[RouteRef(row['route_id'], row['version'])]
    access = RouteAccess(route, row['evidence_id'], row['verified'], row['deployed'], row['allowed'])
    _require(row['binding'] == binding_digest(access))
    version, terms = _terms(route.ref.route_id, ttl_seconds=row['ttl_seconds'],
                            valid_seconds=row['valid_seconds'], prices=row['prices'])
    _require(route.price_version == row['price_version'] == version)
    preview = Scope('host', 'preview', 'item', 'scope', 'check', 'request', route.ref.version)
    offer = Offer(route, row['ttl_seconds'], row['valid_seconds'],
                  tuple(MappingProxyType(s) for s, _ in terms),
                  MappingProxyType({s['case']: p for s, p in terms}), DirectMediaAdapter(route, preview))
    return access, offer


def load_offers(catalog: direct_runtime.Catalog | None) -> Offers:
    """Read once before serving. Never retain runtime secrets or inherit prior grants."""
    stage = 'offers_file'
    try:
        rows = direct_runtime._read('direct-offers.json')
        if catalog is None:
            _require(rows is None)
            registry = RouteRegistry(adapters=(), routes=(), limit=1)
            return Offers(registry, (), frozenset(), MappingProxyType({}))
        _require(isinstance(catalog, direct_runtime.Catalog))
        models = frozenset((r.adapter.role, r.model) for r in catalog.routes.values())
        enabled, seen, grants = {}, set(), []
        for number, row in enumerate(rows or (), 1):
            stage = f'offers_row_{number}'
            access, offer = _parse(catalog, row)
            route = offer.route
            _require(route.ref not in seen)
            seen.add(route.ref)
            if (route.ref in catalog.active_refs and access.verified and access.deployed and access.allowed
                    and direct_sales_enabled(route.adapter.role)):
                key = (route.adapter.role, route.model, route.provider)
                _require(key not in enabled)
                enabled[key] = offer
                grants.append(access)
        stage = 'offers_access'
        access = tuple(grants)
        registry = catalog.with_access(access).registry
        return Offers(registry, access, models, MappingProxyType(enabled))
    except Exception as error:
        raise ValueError(f'direct media offers rejected ({stage}, {type(error).__name__})') from None
