"""Bounded Studio projection. Never mutate the private job or Agent continuation."""
from dataclasses import asdict
import re

from .errors import ACCEPTED_FAILURES, PROVIDER, provider_failure
from .media_errors import PUBLIC_PROGRESS_MESSAGES


_ERROR_KEYS = ('code', 'message', 'phase', 'guidance', 'retryable', 'side_effect_state', 'reference')
_PRIVATE = frozenset(('provider_attempts', 'untrusted_diagnostic', 'receipt', 'provider_diagnostic',
                      'terminal_diagnostic', 'submission_diagnostic'))
_REASONS = PUBLIC_PROGRESS_MESSAGES | frozenset(f.message for group in (ACCEPTED_FAILURES, PROVIDER) for f in group.values())
_TERMINAL = ('job.completed', 'job.failed', 'job.cancelled')
_LEGACY = {
    '生成服务返回内部错误（INTERNAL_ERROR）': ACCEPTED_FAILURES['INTERNAL_ERROR'].message,
    '上游生成任务已失败，生成服务暂时不可用（SERVICE_UNAVAILABLE）':
        PROVIDER['TASK_SERVICE_UNAVAILABLE'].message,
}


def _message(text):
    if not isinstance(text, str):
        return ''
    text = text[:1024]
    for original, public in _LEGACY.items():
        text = text.replace(original, public)
    return re.sub(r'生成服务返回错误（[A-Z][A-Z0-9_]{1,47}）', '生成服务返回了暂时无法识别的错误', text)


def _error(error):
    # Historical executor failures may carry a wire code instead of Failure.public().
    code = error.get('code')
    if (not isinstance(code, str) or not re.fullmatch('[a-z][a-z0-9_]{0,95}', code)
            or not isinstance(error.get('phase'), str) or type(error.get('retryable')) is not bool
            or error.get('side_effect_state') not in ('none', 'accepted', 'completed', 'unknown')):
        failure = provider_failure(code) or provider_failure('UNKNOWN_ERROR')
        return dict(asdict(failure), reference=None)
    out = {k: error[k] for k in _ERROR_KEYS if type(error.get(k)) in (str, bool)}
    if 'message' in out:
        out['message'] = _message(out['message'])
    return out


def result(kind, value):
    if kind != 'run_generation' or value is None:
        return value
    if not isinstance(value, dict):
        return {}
    # The executor's attempts, tasks, billing receipts and nested raw errors
    # belong to the original job. Asset matching requires only the output path.
    public = {key: value[key] for key in ('phase', 'title', 'status', 'code', 'run_id')
              if isinstance(value.get(key), str)}
    if isinstance(value.get('message'), str):
        public['message'] = _message(value['message'])
    for key in ('error', 'publication_error'):
        error = value.get(key)
        if not isinstance(error, dict):
            continue
        public[key] = _error(error)
    if 'code' in public and not re.fullmatch('[a-z][a-z0-9_]{0,95}', public['code']):
        public.setdefault('error', _error(value))
    if 'error' in public and public['error'].get('message'):
        public['code'] = public['error']['code']
        if public.get('message') not in ('任务已取消', '已停止续拍，已提交的上游任务已核对，已获得的产物已保留'):
            public['message'] = public['error']['message']
    if value.get('plan_update') in ('attached', 'unavailable'):
        public['plan_update'] = value['plan_update']
        if public['plan_update'] == 'unavailable' and public.get('error', {}).get('message'):
            public['message'] = public['error']['message'] + '。已交付的文件保存在对话附件中，未能同步到拍摄方案，请勿重复生成'
    for rows, identity in (('design_results', 'design_id'), ('video_results', 'shot_id')):
        if isinstance(value.get(rows), list):
            public[rows] = []
            for item in value[rows][:100]:
                if not isinstance(item, dict):
                    continue
                row = {k: item[k] for k in (identity, 'status', 'local_path') if isinstance(item.get(k), str)}
                aid = item.get('asset_id')
                if ('plan_update' in public and row.get('status') == 'completed'
                        and isinstance(aid, str) and re.fullmatch('[a-f0-9]{32}', aid)):
                    row['asset_id'] = aid
                public[rows].append(row)
    return public


def event(kind, payload):
    if not isinstance(payload, dict):
        return payload
    if kind == 'job.progress' and isinstance(payload.get('generation_counts'), dict):
        counts = {}
        for domain in ('image', 'video', 'audio', 'music', 'text'):
            group = payload['generation_counts'].get(domain)
            if isinstance(group, dict):
                counts[domain] = {k: group[k] for k in ('completed', 'failed', 'pending', 'unconfirmed') if type(group.get(k)) is int}
                if isinstance(group.get('reasons'), list):
                    reasons = (_message(v) for v in group['reasons'][:100])
                    counts[domain]['reasons'] = [v if v in _REASONS else PROVIDER['TASK_FAILED'].message
                                                  for v in reasons]
        return {**_envelope(payload), 'generation_counts': counts}
    if (kind in _TERMINAL or (kind == 'turn.queued' and payload.get('source') == 'media')) and (
            payload.get('kind') == 'run_generation'):
        public = _envelope(payload)
        if 'result' in public:
            public['result'] = result('run_generation', public['result'])
        return public
    return payload


def _envelope(payload):
    return {key: value for key, value in payload.items() if key not in _PRIVATE}


def private_continuation(request):
    """Apply the same isolation to nested and top-level private receipts."""
    if not isinstance(request, dict) or request.get('kind') != 'run_generation':
        return False
    data = request.get('result')
    return bool(_PRIVATE.intersection(request) or isinstance(data, dict) and _PRIVATE.intersection(data))


def failure_summary(request):
    """Do not publish free-form model output from a private failure continuation."""
    if not private_continuation(request):
        return None
    data = request.get('result')
    if not isinstance(data, dict):
        data = {}
    if request.get('status') == 'completed':
        if data.get('plan_update') == 'unavailable':
            return '已交付的文件保存在对话附件中，未能同步到拍摄方案，请勿重复生成。'
        return '生成任务已完成，请查看交付记录。'
    public = result('run_generation', data)
    if request.get('status') == 'cancelled':
        return '任务已取消。请查看任务记录和已保留的产物。'
    error = public.get('error') or {}
    message = public.get('message') if public.get('plan_update') == 'unavailable' and error else error.get('message')
    message = message or '生成未完成'
    guidance = error.get('guidance') or '请核对原任务，避免重复提交'
    return f'{message}。{guidance}。'
