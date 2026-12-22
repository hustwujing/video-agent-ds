"""One owner-scoped media policy snapshot, shared by API and director reads."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from . import agent_policy, agent_settings, direct_channel
from .errors import Failure, OperationError
from .runtime_config import value


@dataclass(frozen=True, slots=True)
class Catalog:
    role: str
    models: tuple[str, ...]
    default: str
    selected: str | None
    policy_revision: int
    selection_revision: int
    direct: Mapping | None = field(default=None, repr=False)

    @property
    def current(self):
        return self.selected or self.default

    def require(self, explicit=None):
        name = self.current if explicit is None else explicit
        if name not in self.models:
            raise OperationError(Failure('generation_model_unavailable', '指定模型当前不可选',
                                         'model_selection', '请查看当前会话可用模型，重新选择后再确认'))
        return name

    def offer(self, model):
        return self.direct[self.require(model)] if self.direct is not None else None

    def summary(self):
        providers = {k: v.route.provider for k, v in self.direct.items()} if self.direct is not None else None
        return dict(role=self.role, policy_revision=self.policy_revision, selection_revision=self.selection_revision,
                    current_model=self.current if self.current in self.models else None,
                    selection_unavailable=self.current not in self.models, default_model=self.default,
                    provider=providers.get(self.current) if providers is not None else None,
                    preview_only=True, **({'providers': providers} if providers is not None else {}))


def available(role, models, *, selected=None, provider=None):
    """Intersect the checked SQL policy with the immutable host snapshot. Empty is a valid outage."""
    offers = direct_channel.current()
    if offers is None or role not in ('image', 'video'):
        return None
    result = {}
    for name in models:
        if not offers.has_model(role, name):
            continue
        try:
            result[name] = offers.resolve(role, name, provider if name == selected else None)
        except OperationError as error:
            if error.failure.code != 'generation_route_unavailable':
                raise
    return MappingProxyType(result)


def read(cur, parent, role):
    """Parent is the authorized conversation from the caller's transaction."""
    if role not in ('image', 'video'):
        raise OperationError(Failure('media_role_invalid', '请选择图片或视频', 'input_validation'))
    policy = agent_settings.read_policy(cur, role)
    models = agent_policy.checked_models(role, policy['default_model'], policy['allowed_models'])
    cur.execute('SELECT revision,model,profile FROM conversation_agent_settings '
                'WHERE conversation_id=%s AND role=%s AND owner_id=%s AND is_deleted=0',
                (parent['id'], role, parent['owner_id']))
    selection = agent_settings.decode_selection(role, cur.fetchone() or {})
    enabled = value('CONVERSATION_MODEL_OVERRIDES_ENABLED')
    direct = available(role, models, selected=selection.get('model') if enabled else None,
                       provider=selection.get('provider') if enabled else None)
    return Catalog(role, tuple(direct if direct is not None else models), policy['default_model'],
                   selection.get('model') if enabled else None, policy['revision'], selection.get('revision', 0), direct)
