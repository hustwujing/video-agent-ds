"""Stable video moderation identity. This can block new work, never authorize it."""
import hashlib
import json
import re

from .errors import record


UNCHANGED = 'CONTENT_POLICY_UNCHANGED_INPUT'
TERMINAL = 'TASK_CONTENT_POLICY'
REFUSALS = frozenset(('CONTENT_POLICY', TERMINAL, UNCHANGED))


def fingerprint(prompt, params):
    # Same ordered, moderation-relevant wire fields as execution/cli_adapter.
    payload = {
        'prompt':str(prompt or '').strip(),
        'generate_type':str(params.get('generate_type') or ''),
        'duration':params.get('duration'),
        'aspect_ratio':str(params.get('aspect_ratio') or ''),
        'ref_images':params.get('ref_images') or params.get('image_urls') or [],
        'ref_videos':params.get('ref_videos') or params.get('video_urls') or [],
        'ref_audios':params.get('audio_urls') or params.get('ref_audios') or [],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def identity(body):
    if not isinstance(body.get('params'),dict) or not isinstance(body.get('prompt'),str):
        return {}
    return {'model':body['model'],'input_fingerprint':fingerprint(body['prompt'],body['params'])}


def original(receipt, job_id, key, item_id, tier):
    value = record(receipt.get('video_input'))
    model, digest = value.get('model'), value.get('input_fingerprint')
    if (isinstance(model,str) and 0 < len(model) <= 100 and isinstance(digest,str)
            and re.fullmatch(r'[a-f0-9]{64}',digest)):
        return {'model':model, 'input_fingerprint':digest}
    ref = receipt.get('generation_input_ref')
    if not ref:
        return {}
    from .generation_inputs import restore
    return identity(restore(ref, job_id, key, 'video', item_id, tier))


def terminal_policy(task, error):
    """Caller has already proven a matching terminal task, never infer acceptance from text."""
    for part in (task, record(task.get('error')), error):
        for candidate in (part.get('code'), part.get('error_code'), part.get('backend_code'),
                          record(part.get('details')).get('backend_code'), record(part.get('data')).get('backend_code')):
            if isinstance(candidate, str) and candidate.strip().upper() == 'CONTENT_POLICY':
                return True
        for key in ('message','error_message'):
            message = part.get(key)
            if isinstance(message,str) and any(word in message for word in
                    ('CONTENT_POLICY','敏感','版权限制','侵犯版权','违规','审核未通过','不合规')):
                return True
    return False


def rejected_inputs(attempts):
    blocked = set()
    for row in attempts:
        if not isinstance(row,dict) or row.get('status') not in ('failed','failed_after_wait','skipped'):
            continue
        if (row.get('error_category') != 'content_policy'
                and record(row.get('error')).get('code') not in REFUSALS):
            continue
        model, digest = row.get('model'), row.get('input_fingerprint')
        if isinstance(model,str) and isinstance(digest,str) and len(digest) in (16,64):
            blocked.add((model,digest))
    return blocked


def aggregate(shot_id, attempts):
    terminal = {}
    for row in attempts:
        if row.get('action') == 'wait' or record(row.get('error')).get('code') == 'UNSUPPORTED_DURATION':
            continue
        terminal[row['route'],row['model']] = row
    rows = list(terminal.values())
    actual = [r for r in rows if record(r.get('error')).get('code') != UNCHANGED]
    last = next((r['error'] for r in reversed(actual or rows or attempts) if r.get('error')),
                {'code':'VIDEO_FAILED','message':'视频未完成，未取得可用生成结果'})
    result = {'shot_id':shot_id, 'status':'failed', 'attempts':attempts, 'error':last}
    if rows and all(row.get('error_category') == 'content_policy' for row in rows):
        result['content_policy_blocked'] = True
        if not actual:
            result['content_policy_unchanged_input'] = True
    return result
