"""Pure server-side routing for direct media generation.

The caller supplies bounded trusted registrations, per-role selection revisions
and the approved quote from durable storage. Endpoint references must identify
immutable server configuration. No URLs, secrets, prompts or provider I/O here.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from inspect import iscoroutinefunction
import re
from types import MappingProxyType

from .errors import Failure, OperationError


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _identifier(value: str) -> None:
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError("生成路线标识格式无效")


def _revision(value: int) -> None:
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("生成路线选择版本无效")


def _role(value: str) -> None:
    if type(value) is not str or value not in ("image", "video"):
        raise ValueError("生成路线只支持图片或视频")


@dataclass(frozen=True, slots=True)
class Adapter:
    role: str
    protocol: str
    version: str

    def __post_init__(self) -> None:
        _role(self.role)
        _identifier(self.protocol)
        _identifier(self.version)


@dataclass(frozen=True, slots=True)
class RouteRef:
    route_id: str
    version: str

    def __post_init__(self) -> None:
        _identifier(self.route_id)
        _identifier(self.version)


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconciliationPolicy:
    """Upstream wire behavior. All local provider I/O is asynchronous."""
    execution_mode: str
    progress_mode: str
    supports_streaming: bool = False
    supports_task_query: bool = False
    supports_submission_lookup: bool = False
    supports_charge_lookup: bool = False
    supports_cancel: bool = False
    evidence_id: str | None = None

    def __post_init__(self):
        if type(self.execution_mode) is not str or self.execution_mode not in ("sync", "async"):
            raise ValueError("生成响应模式无效")
        if type(self.progress_mode) is not str or self.progress_mode not in ("stage", "percentage", "preview"):
            raise ValueError("生成进度模式无效")
        flags = (self.supports_streaming, self.supports_task_query, self.supports_submission_lookup,
                 self.supports_charge_lookup, self.supports_cancel)
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("供应商能力须为布尔值")
        if any(flags) or self.progress_mode != "stage" or self.evidence_id is not None:
            _identifier(self.evidence_id)

    def public(self):
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "evidence_id"}


# Verified samples only. Never infer capabilities from an unbound model name.
CANDIDATE_POLICIES = MappingProxyType({
    "openai-image": ReconciliationPolicy(execution_mode="sync", progress_mode="stage", evidence_id="G1.1"),
    "ark-image": ReconciliationPolicy(execution_mode="sync", progress_mode="stage", evidence_id="A1-T1"),
    "ark-video": ReconciliationPolicy(execution_mode="async", progress_mode="stage",
                                      supports_task_query=True, evidence_id="A2-T1"),
    "happywan": ReconciliationPolicy(execution_mode="async", progress_mode="stage",
                                     supports_task_query=True, evidence_id="H1-T1"),
    "pixverse-v7": ReconciliationPolicy(execution_mode="async", progress_mode="stage",
                                        supports_task_query=True, evidence_id="PVT1"),
})


@dataclass(frozen=True, slots=True, kw_only=True)
class MediaRoute:
    ref: RouteRef
    adapter: Adapter
    provider: str
    region: str
    account_scope: str
    endpoint_ref: str
    model: str
    upstream_kind: str
    upstream_id: str
    capability_version: str
    price_version: str
    reconciliation: ReconciliationPolicy

    def __post_init__(self) -> None:
        if type(self.ref) is not RouteRef or type(self.adapter) is not Adapter:
            raise ValueError("生成路线缺少版本化标识或协议")
        if type(self.reconciliation) is not ReconciliationPolicy:
            raise ValueError("缺少合法的生成能力配置")
        policy = self.reconciliation
        if policy.supports_streaming or policy.supports_cancel or policy.progress_mode != "stage":
            raise ValueError("当前执行器尚未接入该流式、取消或进度能力")
        for field in fields(self):
            if field.name not in ("ref", "adapter", "reconciliation"):
                _identifier(getattr(self, field.name))
        if self.upstream_kind not in ("model", "deployment"):
            raise ValueError("请明确上游使用模型编号还是私有部署编号")


@dataclass(frozen=True, slots=True)
class RouteAccess:
    """Trusted evidence and current policy scoped to one exact binding."""

    route: MediaRoute
    evidence_id: str
    verified: bool = False
    deployed: bool = False
    allowed: bool = False

    def __post_init__(self) -> None:
        flags = (self.verified, self.deployed, self.allowed)
        if type(self.route) is not MediaRoute or any(type(flag) is not bool for flag in flags):
            raise ValueError("生成路线授权无效")
        _identifier(self.evidence_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class RouteChoice:
    role: str
    selection_revision: int
    explicit: RouteRef | None = None
    session: RouteRef | None = None
    default: RouteRef | None = None

    def __post_init__(self) -> None:
        _role(self.role)
        _revision(self.selection_revision)
        for ref in (self.explicit, self.session, self.default):
            if ref is not None and type(ref) is not RouteRef:
                raise ValueError("生成路线选择缺少准确版本")


@dataclass(frozen=True, slots=True)
class RouteQuote:
    """Scope binds owner, plan revision, parameters, prompt and material versions."""

    route: MediaRoute
    selection_revision: int
    scope_digest: str
    quote_digest: str
    video_policy_key: str | None = None

    def __post_init__(self) -> None:
        if type(self.route) is not MediaRoute:
            raise ValueError("生成报价缺少准确路线")
        _revision(self.selection_revision)
        if self.video_policy_key is not None and (self.route.adapter.role != 'video'
                or type(self.video_policy_key) is not str or not _DIGEST.fullmatch(self.video_policy_key)):
            raise ValueError("视频审核摘要无效")
        for digest in (self.scope_digest, self.quote_digest):
            if type(digest) is not str or not _DIGEST.fullmatch(digest):
                raise ValueError("生成范围或报价摘要无效")


@dataclass(frozen=True, slots=True)
class ApprovedQuote:
    """Load only from a committed approval belonging to the current owner."""

    quote: RouteQuote
    approval_id: str

    def __post_init__(self) -> None:
        if type(self.quote) is not RouteQuote:
            raise ValueError("生成确认缺少原报价")
        _identifier(self.approval_id)


@dataclass(frozen=True, slots=True)
class AcceptedRequest:
    """Original ledger identity including a task ID or protected sync result reference."""

    route: MediaRoute
    request_id: str
    provider_task_id: str | None = None
    result_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.route) is not MediaRoute:
            raise ValueError("已受理请求缺少路线快照")
        _identifier(self.request_id)
        if self.provider_task_id is None and self.result_ref is None:
            raise ValueError("已受理请求缺少原任务或结果标识")
        for ref in (self.provider_task_id, self.result_ref):
            if ref is not None:
                _identifier(ref)


@dataclass(frozen=True, slots=True, kw_only=True)
class Reconciler:
    """Registered read-only functions for one route, never a submission transport."""
    route: MediaRoute
    query_task: Callable | None = None
    lookup_submission: Callable | None = None
    lookup_charge: Callable | None = None

    def __post_init__(self):
        if type(self.route) is not MediaRoute:
            raise ValueError("对账适配器需要原路线")
        policy = self.route.reconciliation
        for handler, enabled in ((self.query_task, policy.supports_task_query),
                                 (self.lookup_submission, policy.supports_submission_lookup),
                                 (self.lookup_charge, policy.supports_charge_lookup)):
            if (handler is not None and not iscoroutinefunction(handler)
                    or enabled != (handler is not None)):
                raise ValueError("路线对账配置与异步适配器不符")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class RouteRegistry:
    _routes: Mapping[RouteRef, MediaRoute]
    _enabled: frozenset[RouteRef]
    _reconcilers: Mapping[RouteRef, Reconciler]

    def __init__(self, *, adapters: tuple[Adapter, ...], routes: tuple[MediaRoute, ...],
                 access: tuple[RouteAccess, ...] = (), limit: int,
                 reconcilers: tuple[Reconciler, ...] = ()):
        """Build once per trusted snapshot. The service supplies its entry budget."""
        if type(limit) is not int or limit <= 0:
            raise ValueError("生成路线清单缺少有效上限")
        for entries in (adapters, routes, access, reconcilers):
            if type(entries) is not tuple or len(entries) > limit:
                raise ValueError("生成路线清单格式无效或超过上限")
        if any(type(adapter) is not Adapter for adapter in adapters):
            raise ValueError("生成协议登记无效")
        implemented = frozenset(adapters)
        if len(implemented) != len(adapters):
            raise ValueError("生成协议重复登记")
        catalog = {}
        for route in routes:
            if type(route) is not MediaRoute or route.adapter not in implemented:
                raise ValueError("生成路线缺少已登记的协议实现")
            if route.ref in catalog:
                raise ValueError("生成路线版本重复登记")
            catalog[route.ref] = route

        readers = {}
        for reader in reconcilers:
            if (type(reader) is not Reconciler or catalog.get(reader.route.ref) != reader.route
                    or reader.route.ref in readers):
                raise ValueError("对账适配器重复或与登记路线不符")
            readers[reader.route.ref] = reader
        for ref, route in catalog.items():
            if ref not in readers:
                readers[ref] = Reconciler(route=route)  # Fail if any capability lacks a handler.
        object.__setattr__(self, "_reconcilers", MappingProxyType(readers))

        policies = {}
        for policy in access:
            if type(policy) is not RouteAccess or catalog.get(policy.route.ref) != policy.route:
                raise ValueError("生成路线验收与登记信息不符")
            if policy.route.ref in policies:
                raise ValueError("生成路线重复授权")
            policies[policy.route.ref] = policy
        enabled = frozenset(ref for ref, policy in policies.items()
                            if policy.verified and policy.deployed and policy.allowed)
        object.__setattr__(self, "_routes", MappingProxyType(catalog))
        object.__setattr__(self, "_enabled", enabled)

    def reconciler(self, route: MediaRoute) -> Reconciler:
        if type(route) is not MediaRoute or self._routes.get(route.ref) != route:
            raise OperationError(Failure(
                "generation_route_recovery_blocked", "原对账路线缺失或不一致", "reconciliation",
                "请保留原任务并联系管理员核对原路线，不要重新提交", False, "unknown",
            ))
        return self._reconcilers[route.ref]

    def resolve(self, choice: RouteChoice) -> MediaRoute:
        """Resolve one role. A stale explicit choice never falls through."""
        if type(choice) is not RouteChoice:
            raise ValueError("生成路线选择无效")
        ref = choice.explicit or choice.session or choice.default
        route = self._routes.get(ref) if ref else None
        if not route or route.adapter.role != choice.role or ref not in self._enabled:
            raise OperationError(Failure(
                "generation_route_unavailable", "当前生成路线无法接受新请求", "authorization",
                "请保留原方案，选择可用路线后重新报价并确认",
            ))
        return route

    def quote(self, choice: RouteChoice, *, scope_digest: str, quote_digest: str,
              video_policy_key: str | None = None) -> RouteQuote:
        """Bind the external pricing calculation to the resolved route and scope."""
        return RouteQuote(self.resolve(choice), choice.selection_revision, scope_digest, quote_digest, video_policy_key)

    def authorize_submission(self, choice: RouteChoice, *, approved: ApprovedQuote,
                             scope_digest: str, quote_digest: str, video_policy_key: str | None = None) -> MediaRoute:
        """Check the stored approval against a fresh selection and calculated quote."""
        current = self.quote(choice, scope_digest=scope_digest, quote_digest=quote_digest,
                             video_policy_key=video_policy_key)
        if type(approved) is not ApprovedQuote or approved.quote != current:
            raise OperationError(Failure(
                "generation_reconfirmation_required", "生成路线、方案或报价已变更", "authorization",
                "请核对最新方案和费用，重新确认后再提交",
            ))
        return current.route

    def recover(self, accepted: AcceptedRequest) -> AcceptedRequest:
        """Bypass new-sale policy only for exact retained bindings, never by model name."""
        if type(accepted) is not AcceptedRequest:
            raise ValueError("恢复生成任务需要原受理记录")
        if self._routes.get(accepted.route.ref) != accepted.route:
            raise OperationError(Failure(
                "generation_route_recovery_blocked", "已受理任务的原路线信息缺失或不一致",
                "reconciliation", "请联系管理员恢复原路线后核查任务，请勿重新提交",
                side_effect_state="accepted",
            ))
        return accepted
