"""One owner-scoped media policy snapshot, shared by API and director reads."""
from dataclasses import dataclass

from . import agent_policy, agent_settings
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

    @property
    def current(self):
        return self.selected or self.default

    def require(self, explicit=None):
        name = self.current if explicit is None else explicit
        if name not in self.models:
            raise OperationError(Failure('generation_model_unavailable', '指定模型当前不可选',
                                         'model_selection', '请查看当前会话可用模型，重新选择后再确认'))
        return name

    def summary(self):
        return dict(role=self.role, policy_revision=self.policy_revision, selection_revision=self.selection_revision,
                    current_model=self.current if self.current in self.models else None,
                    selection_unavailable=self.current not in self.models, default_model=self.default,
                    provider='updream', preview_only=True)


def read(cur, parent, role):
    """Parent is the authorized conversation from the caller's transaction."""
    if role not in ('image', 'video'):
        raise OperationError(Failure('media_role_invalid', '请选择图片或视频', 'input_validation'))
    policy = agent_settings.read_policy(cur, role)
    models = agent_policy.checked_models(role, policy['default_model'], policy['allowed_models'])
    cur.execute('SELECT revision,model FROM conversation_agent_settings '
                'WHERE conversation_id=%s AND role=%s AND owner_id=%s AND is_deleted=0',
                (parent['id'], role, parent['owner_id']))
    selection = cur.fetchone() or {}
    enabled = value('CONVERSATION_MODEL_OVERRIDES_ENABLED')
    return Catalog(role, tuple(models), policy['default_model'], selection.get('model') if enabled else None,
                   policy['revision'], selection.get('revision', 0))
