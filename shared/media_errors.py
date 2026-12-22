"""Direct media failures. Keep the private record out of public job/event payloads.

The adapter supplies verified acceptance and phase facts after matching the
original task. An HTTP or provider code alone never authorizes a new request.
"""
from dataclasses import asdict, dataclass, field
import logging
import re
from uuid import uuid4

from . import telemetry
from .errors import Failure


_PIXVERSE = {
    '10005': 'access', '500020': 'access', '500090': 'funds',
    '500044': 'busy', '712008': 'busy', '500069': 'unavailable',
    '500054': 'policy', '500063': 'policy', '400017': 'input', '400018': 'prompt',
}
_CODES = {
    'InvalidParameter': 'input', 'invalid_value': 'input',
    'RateLimitReached': 'busy', 'rate_limit_exceeded': 'busy',
    'content_policy_violation': 'policy', 'invalid_api_key': 'access',
}
_MESSAGES = {
    'input': ('provider_invalid_arguments', '生成参数不符合当前模型要求', '请检查时长、画幅和参考素材，再确认方案'),
    'prompt': ('provider_prompt_too_long', '生成描述过长', '请缩短描述后重新确认'),
    'busy': ('provider_rate_limited', '生成请求过于频繁或并发已满', '请稍后再试，避免连续提交'),
    'access': ('provider_access_unavailable', '当前生成服务暂时无法访问', '请联系管理员检查服务权限'),
    'funds': ('provider_balance_insufficient', '当前生成通道的服务额度不足', '无需为此充值个人积分，请联系管理员'),
    'policy': ('provider_content_rejected', '生成内容未通过审核', '请检查描述并更换符合要求且有权使用的素材'),
    'unavailable': ('provider_service_unavailable', '生成服务暂时不可用', '请稍后查看任务，保留排查编号'),
    'other': ('provider_unclassified_error', '生成服务未能完成本次请求', '请保留排查编号并联系支持人员'),
}
_PUBLIC_PROGRESS = {code: message for code, message, _ in _MESSAGES.values()}
_PUBLIC_PROGRESS['provider_task_input_invalid'] = _MESSAGES['input'][1]
PUBLIC_PROGRESS_MESSAGES = frozenset(_PUBLIC_PROGRESS.values())


def progress_message(code):
    """Only pre-defined summaries are safe to publish out of an attempt row."""
    return _PUBLIC_PROGRESS.get(code)


_STATES = {'rejected': 'none', 'unknown': 'unknown', 'pending': 'accepted',
           'failed': 'accepted', 'completed': 'completed'}
# Local protocol findings only. Never populate from a vendor code or message.
_COLLECTION_ISSUES = frozenset(('identity', 'busy', 'timeout', 'source', 'network', 'too_large',
                                'format', 'spec', 'digest', 'storage'))
_COLLECTION_OPERATIONS = {
    'receipt_archive': '保存原始结果', 'receipt_restore': '读取原始结果',
    'prepare': '准备交付文件', 'download': '下载原产物', 'verify': '校验原产物', 'output_archive': '保存交付文件',
}
_COLLECTION_MESSAGES = {
    'identity': '原任务信息不一致', 'busy': '处理资源繁忙', 'timeout': '操作超时',
    'source': '来源不可用', 'network': '网络中断', 'too_large': '文件超过限制',
    'format': '文件格式异常', 'spec': '文件与确认规格不符', 'digest': '文件完整性校验失败',
    'storage': '文件读写失败',
}
_ADAPTER_ISSUES = frozenset((
    'invalid_http_response', 'invalid_response_body', 'model_mismatch', 'rejected',
    'invalid_image_receipt', 'invalid_image_result', 'invalid_base64', 'image_spec_mismatch',
    'missing_task_envelope', 'conflicting_identity', 'missing_task_identity', 'task_identity_mismatch',
    'conflicting_receipt', 'conflicting_submission', 'invalid_status', 'conflicting_terminal',
    'remote_cancelled', 'remote_terminal', 'conflicting_status', 'unknown_status',
    'video_spec_mismatch', 'invalid_video_url',
))
_SAFE_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}')
_SENSITIVE = re.compile(
    r'(?i)https?://\S+|data:[^\s]+|(?:/[^\s/]+){2,}|\b[\w.+-]+@[\w.-]+'
    r'|(?:prompt|提示词|cookie|authorization|api[_-]?key|password|secret|token)["\x27]?\s*[:=：].*'
    r'|\b(?:ep-[a-z0-9_-]{6,}|[a-z0-9_+/=-]{64,})'
)


@dataclass(frozen=True, slots=True)
class Scope:
    """Opaque server-side identities, not secrets, URLs or model-supplied fields."""
    owner: str
    job: str
    item: str
    revision: str
    attempt: str
    request: str
    route_version: str

    def __post_init__(self):
        for value in (self.owner, self.job, self.item, self.revision, self.attempt, self.request, self.route_version):
            if type(value) is not str or not _SAFE_ID.fullmatch(value):
                raise ValueError('invalid media error identity')


@dataclass(frozen=True, slots=True)
class Limit:
    """Only facts from the validated request and versioned route capability."""
    parameter: str
    actual: int
    minimum: int
    maximum: int

    def __post_init__(self):
        if self.parameter not in ('duration', 'pixels', 'references'):
            raise ValueError('unsupported public parameter')
        if any(type(v) is not int or not 0 <= v < 10**10 for v in (self.actual, self.minimum, self.maximum)):
            raise ValueError('invalid media limit')
        if self.minimum > self.maximum or self.minimum <= self.actual <= self.maximum:
            raise ValueError('no proven boundary violation')

    def explanation(self):
        title, unit = {'duration': ('视频时长', '秒'), 'pixels': ('图片总像素', '像素'),
                       'references': ('参考素材数量', '件')}[self.parameter]
        return (f'{title}为 {self.actual} {unit}，超出当前模型范围',
                f'请调整到 {self.minimum} 至 {self.maximum} {unit}后重新确认')


def _safe(value, sensitive, limit):
    if type(value) is not str:
        return '', 'missing' if value is None else 'invalid'
    text = value[:4096]
    for private in sensitive:
        if private:
            text = text.replace(private[:4096], '[REDACTED]')
    # A lone surrogate in a broken vendor error must not abort MySQL settlement.
    text = ' '.join(text.split()).encode('utf-8', errors='replace').decode('utf-8')
    clean = telemetry.scrub(_SENSITIVE.sub('[REDACTED]', text))
    flags = []
    if clean != value[:4096]:
        flags.append('filtered')
    if len(value) > 4096 or len(clean) > limit:
        flags.append('truncated')
    return clean[:limit], '+'.join(flags) or ('present' if clean else 'missing')


def safe_reason_excerpt(text):
    """Sanitize the already bounded CLI diagnostic before private persistence."""
    return _safe(text, (), 280)[0]


def _record(value):
    return value if type(value) is dict else {}


@dataclass(frozen=True, slots=True)
class Cause:
    location: str
    code: str
    reason: str = field(repr=False)
    code_status: str
    reason_status: str

    def __post_init__(self):
        states = ('present', 'missing', 'invalid', 'filtered', 'truncated', 'filtered+truncated')
        if self.code_status not in states or self.reason_status not in states:
            raise ValueError('invalid media diagnostic status')
        if self.location not in ('output', 'error', 'data[0].error', 'pixverse', 'Error', 'root'):
            raise ValueError('invalid media error source')
        if type(self.code) is not str or type(self.reason) is not str or len(self.code) > 96 or len(self.reason) > 480:
            raise ValueError('invalid media error text')


def _causes(body, sensitive):
    # Preserve nested causes and top-level context without copying the response.
    root = _record(body)
    data = root.get('data')
    first = _record(data[0]) if type(data) is list and data else {}
    for source, item, code_key, message_key in (
        ('output', _record(root.get('output')), 'code', 'message'),
        ('error', _record(root.get('error')), 'code', 'message'),
        ('data[0].error', _record(first.get('error')), 'code', 'message'),
        ('pixverse', root, 'ErrCode', 'ErrMsg'),
        ('Error', _record(root.get('Error')), 'Type', 'Message'),
        ('root', root, 'code', 'message'),
    ):
        if code_key not in item and message_key not in item:
            continue
        code = item.get(code_key)
        reason, reason_status = _safe(item.get(message_key), sensitive, 480)
        if type(code) is int and abs(code) < 10**12:
            code = str(code)
        if code == '0' and source == 'pixverse':
            continue
        # A short prompt can be a substring of a protocol constant. Only
        # exact known codes are independent of the supplied free text.
        known = _PIXVERSE if source == 'pixverse' else _CODES
        if type(code) is str and code in known:
            code_status = 'present'
        else:
            code, code_status = _safe(code, sensitive, 96)
        yield Cause(source, code, reason, code_status, reason_status)


@dataclass(frozen=True, slots=True, repr=False)
class MediaIncident:
    scope: Scope
    reference: str
    phase: str
    outcome: str
    http_status: int | None
    causes: tuple[Cause, ...]
    limit: Limit | None
    wait_seconds: int | None
    transport_issue: str | None = None
    adapter_issue: str | None = None
    collection_issue: str | None = None
    collection_operation: str | None = None

    def __post_init__(self):
        if type(self.scope) is not Scope or not re.fullmatch('[0-9a-f]{32}', self.reference):
            raise ValueError('invalid incident identity')
        if self.phase not in ('validation', 'submission', 'execution', 'status', 'collection', 'reconciliation'):
            raise ValueError('invalid media phase')
        if self.outcome not in _STATES or (self.limit is not None and type(self.limit) is not Limit):
            raise ValueError('invalid incident evidence')
        if self.http_status is not None and (type(self.http_status) is not int or not 100 <= self.http_status <= 599):
            raise ValueError('invalid HTTP status')
        if self.wait_seconds is not None and (type(self.wait_seconds) is not int or not 1 <= self.wait_seconds <= 86400):
            raise ValueError('invalid retry advice')
        if self.transport_issue is not None and (
                self.transport_issue not in ('timeout', 'transport_failed')
                or self.http_status is not None or self.outcome not in ('pending', 'unknown')):
            raise ValueError('invalid transport evidence')
        if self.adapter_issue is not None and (
                type(self.adapter_issue) is not str or self.adapter_issue not in _ADAPTER_ISSUES
                or self.transport_issue is not None):
            raise ValueError('invalid adapter evidence')
        if (self.collection_issue is not None or self.collection_operation is not None) and (
                type(self.collection_operation) is not str or self.collection_operation not in _COLLECTION_OPERATIONS
                or type(self.collection_issue) is not str or self.collection_issue not in _COLLECTION_ISSUES
                or self.phase != 'collection' or self.outcome != 'completed' or self.causes
                or self.adapter_issue is not None or self.transport_issue is not None):
            raise ValueError('invalid collection evidence')
        if type(self.causes) is not tuple or len(self.causes) > 6 or any(type(c) is not Cause for c in self.causes):
            raise ValueError('invalid cause chain')

    def failure(self):
        # Outcome always takes precedence over a textual or numeric diagnosis.
        if self.outcome == 'unknown':
            return Failure('provider_submission_unknown', '暂时无法确认生成请求是否受理', self.phase,
                           '请保留排查编号，等待原任务核查，避免重复提交', False, 'unknown')
        if self.outcome == 'pending':
            return Failure('provider_task_pending', '生成已受理，暂未确认最终结果', self.phase,
                           '请稍后查看原任务，不要重复提交', False, 'accepted')
        if self.outcome == 'completed':
            message = '生成已完成，产物尚未成功交付'
            if self.collection_issue:
                operation = _COLLECTION_OPERATIONS[self.collection_operation]
                detail = _COLLECTION_MESSAGES[self.collection_issue]
                if self.collection_issue == 'source' and self.http_status in (401, 403):
                    detail = '访问被拒绝'
                message = f'生成已完成，{operation}时{detail}，产物未交付'
            return Failure('artifact_collection_failed', message, self.phase,
                           '请保留原任务与排查编号核查交付记录，不要重复生成', False, 'completed')
        category = 'other'
        for cause in self.causes:
            if cause.code_status != "present":
                continue
            category = (_PIXVERSE if cause.location == 'pixverse' else _CODES).get(cause.code, 'other')
            if category != 'other':
                break
        if category == 'other':
            category = {401: 'access', 403: 'access', 429: 'busy', 503: 'unavailable'}.get(self.http_status, 'other')
        code, message, guidance = _MESSAGES[category]
        if category == 'input':
            if self.outcome == 'failed':
                code = 'provider_task_input_invalid'
            if self.limit:
                message, guidance = self.limit.explanation()
        if category == 'busy' and self.wait_seconds:
            guidance = f'请至少等待 {self.wait_seconds} 秒后再试，避免连续提交'
        return Failure(code, message, self.phase, guidance, False, _STATES[self.outcome])

    def public(self):
        # A later SSE/history request has a different trace. Keep the first reference.
        return dict(asdict(self.failure()), reference=self.reference)

    def private_record(self):
        """For the authorized internal receipt only. Never merge with public()."""
        action = {'rejected': 'review_before_new_approval', 'failed': 'review_terminal_failure',
                  'pending': 'query_original', 'unknown': 'reconcile_original',
                  'completed': 'recover_original_result'}[self.outcome]
        return dict(version=1, action=action, allow_resubmit=False,
                    cause_evidence='observed' if self.causes else 'absent', **asdict(self))

    def for_agent(self, authorized_scope):
        if type(authorized_scope) is not Scope or authorized_scope != self.scope:
            raise PermissionError('media diagnostic scope mismatch')
        return {'error': self.public(), 'untrusted_diagnostic': self.private_record()}

    def log(self):
        name = 'media.collection.error' if self.collection_issue else 'media.provider.error'
        telemetry.event(name, level=logging.WARNING, error_code=self.failure().code,
                        error_phase=self.phase, side_effect_state=_STATES[self.outcome],
                        public_error=self.public(), diagnostic=self.private_record())


def capture(scope, *, phase, outcome, http_status, body, sensitive=(), limit=None, wait_seconds=None,
            transport_issue=None, adapter_issue=None):
    """Called once per distinct error after original identity/terminal checks.

    Pass known prompt, private IDs and request secrets in sensitive. This does
    not accept raw response headers, infer acceptance, retry or alter credits.
    """
    if type(sensitive) is not tuple or len(sensitive) > 128 or any(type(s) is not str for s in sensitive):
        raise ValueError('invalid media redaction inputs')
    return MediaIncident(scope, uuid4().hex, phase, outcome, http_status,
                         tuple(_causes(body, sensitive)), limit, wait_seconds, transport_issue, adapter_issue)


def collection(scope, operation, issue, http_status):
    """A local observation of the original completed result. No URL or exception text."""
    return MediaIncident(scope, uuid4().hex, 'collection', 'completed', http_status, (), None, None,
                         collection_issue=issue, collection_operation=operation)


def _restore_cause(value):
    cause = Cause(**value)
    # Reapply the current redaction policy to retained records. Never turn a
    # previously missing, filtered or truncated code into a trusted machine code.
    code, code_status = _safe(cause.code, (), 96)
    reason, reason_status = _safe(cause.reason, (), 480)
    return Cause(cause.location, code, reason,
                 cause.code_status if code == cause.code else code_status,
                 cause.reason_status if reason == cause.reason else reason_status)


def restore(record, authorized_scope):
    """Rehydrate a trusted private receipt with the original reference."""
    if type(record) is not dict or record.get('version') != 1:
        raise ValueError('unsupported media diagnostic version')
    scope = Scope(**record['scope'])
    if type(authorized_scope) is not Scope or scope != authorized_scope:
        raise PermissionError('media diagnostic scope mismatch')
    causes = record['causes']
    if type(causes) not in (tuple, list) or len(causes) > 6:
        raise ValueError('invalid media error chain')
    return MediaIncident(scope, record['reference'], record['phase'], record['outcome'],
                         record['http_status'], tuple(_restore_cause(c) for c in causes),
                         Limit(**record['limit']) if record['limit'] is not None else None, record['wait_seconds'],
                         record.get('transport_issue'), record.get('adapter_issue'),
                         record.get('collection_issue'), record.get('collection_operation'))
