"""Host file failures. Local labels for public output, bound facts for a private turn."""
from dataclasses import dataclass, field
import re

from .error_diagnostics import boundary_detail
from .errors import Failure, OperationError


_CHILD = {
    'stored_file_missing': ('存储中找不到文件', '请核对原文件或重新上传'),
    'stored_file_corrupt': ('文件版本已变化或校验失败', '请检查原文件版本或重新上传'),
    'storage_access_denied': ('文件访问被拒绝', '请核对文件访问权限或提供排查编号联系管理员'),
    'storage_read_failed': ('暂时无法读取文件', '请保留排查编号，核对原文件状态'),
    'storage_write_failed': ('文件未能归档', '请保留排查编号，核对原文件归档状态'),
}
# Exact child labels only, without accepting arbitrary "reason" fields.
_ORIGINAL = {
    'stored_file_missing': '文件记录存在，但存储中找不到文件',
    'stored_file_corrupt': '文件校验失败',
    'storage_access_denied': '文件服务拒绝访问存储对象',
    'storage_read_failed': '从文件存储读取失败',
    'storage_write_failed': '文件归档失败',
}
_LOCAL = {
    'storage_process_failed': '文件传输中断',
    'storage_failed': '文件传输未完成',
    'storage_timeout': '文件传输超时',
    'deadline': '处理时间已用尽，未启动文件传输',
    'object_size_invalid': '文件大小不符合传输要求',
    'object_reference_limit': '文件引用超出处理范围',
}
_PHASES = {'video_read': ('video_review',), 'reference_analyze': ('video_analysis', 'video_analysis_media')}
_SCOPE = ('kind', 'id', 'owner_id', 'conversation_id', 'turn_id', 'lease')


def child_code(code):
    return code if isinstance(code, str) and code in _CHILD else 'storyboard_storage_failed'


def original_reason(detail):
    if detail.code == 'storage_write_failed' and detail.side_effect_state == 'unknown':
        return '文件归档结果未能确认'
    return _ORIGINAL.get(detail.code, detail.message)


def failure(code, phase, effect):
    if code in _CHILD:
        message, guidance = _CHILD[code]
    else:
        suffix = code.removeprefix(phase + '_')
        if suffix not in _LOCAL:
            code, suffix = phase + '_storage_failed', 'storage_failed'
        message = _LOCAL[suffix]
        guidance = '请保留排查编号，核对原任务和文件状态'
    if effect == 'unknown' and not code.endswith('_deadline'):
        message, guidance = '文件归档结果尚未确认', '请保留排查编号，核对原归档结果，勿重复提交'
    return Failure(code, message, phase, guidance, False, effect)


def public_failure(kind, error):
    """Rebuild even a legacy storage message. Leave other media failures alone."""
    if not isinstance(error, dict):
        return None
    phase, code = error.get('phase'), error.get('code')
    if phase not in _PHASES.get(kind, ()) or not isinstance(code, str):
        return None
    # These deadline codes also identify non-storage failures in the model ledger.
    if code not in _CHILD and (not code.startswith(phase + '_') or code.endswith('_deadline')
                               or code.removeprefix(phase + '_') not in _LOCAL):
        return None
    effect = error.get('side_effect_state')
    return failure(code, phase, effect if effect in ('unknown', 'none', 'completed', 'accepted') else 'unknown')


def object_fields(ref, size):
    fields = {}
    digest = (ref or {}).get('sha256')
    if type(digest) is str and re.fullmatch('[0-9a-f]{64}', digest):
        fields['sha256'] = digest
    if type(size) is int and 0 <= size < 2**63:
        fields['object_bytes'] = size
    return fields


def _scope(job):
    return tuple(job.get(key) for key in _SCOPE)


@dataclass(frozen=True)
class _Receipt:
    # Scope, including the lease, never enters the child, JSON, log or prompt.
    scope: tuple = field(repr=False)
    action: str
    boundary: dict
    identity: dict


def bind(error, job, action, evidence, ref, size):
    if (isinstance(job, dict) and action in ('get', 'put')
            and error.failure.phase in _PHASES.get(job.get('kind'), ())):
        error.storage_receipt = _Receipt(_scope(job), action, boundary_detail(evidence), object_fields(ref, size))
    return error


def authorized(error, job, current, parent, result):
    """Called with the existing live conversation and owned running job locked."""
    if not isinstance(error, OperationError) or not parent or current.get('cancel_requested'):
        return None
    receipt = getattr(error, 'storage_receipt', None)
    if (not isinstance(receipt, _Receipt) or not all(type(key) is str and key for key in receipt.scope)
            or receipt.scope != _scope(job) or receipt.scope != _scope(current)
            or current.get('status') != 'running' or parent.get('id') != current['conversation_id']
            or parent.get('owner_id') != current['owner_id']):
        return None
    public = public_failure(job['kind'], result.get('error'))
    if not public or (public.code, public.phase) != (error.failure.code, error.failure.phase):
        return None
    return dict(action=receipt.action, error_code=public.code, error_phase=public.phase,
                reason=original_reason(public), side_effect_state=public.side_effect_state,
                boundary=receipt.boundary, **receipt.identity)
