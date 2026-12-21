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


def wire_digest(model, prompt, params):
    """Exact local fallback comparison. Never use the narrower moderation key for this."""
    raw = json.dumps([model, prompt, params], ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def identity(body):
    if not isinstance(body.get('params'),dict) or not isinstance(body.get('prompt'),str):
        return {}
    return {'model':body['model'],'input_fingerprint':fingerprint(body['prompt'],body['params']),
            'wire_digest':wire_digest(body['model'],body['prompt'],body['params'])}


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


def terminal_policy(task, error, *, allow_message=True):
    """Caller has already proven a matching terminal task, never infer acceptance from text."""
    for part in (task, record(task.get('error')), error):
        for candidate in (part.get('code'), part.get('error_code'), part.get('backend_code'),
                          record(part.get('details')).get('backend_code'), record(part.get('data')).get('backend_code')):
            if isinstance(candidate, str) and candidate.strip().upper() == 'CONTENT_POLICY':
                return True
        if not allow_message:
            continue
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


# PixVerse business codes are distinct from HTTP and video polling statuses.
# https://docs.platform.pixverse.ai/error-codes-2394992m0
# https://docs.platform.pixverse.ai/error-details-2490131m0
_PIXVERSE_CODES = {
    'INTERNAL_ERROR': {500100},
    TERMINAL: {500052, 500054, 500063},
    'TASK_RATE_LIMIT': {500044, 712008},
    'TASK_INVALID_INPUT': {
        400011, 400013, 400017, 400018, 400019, 400032, 4000012,
        500030, 500032, 500033, 500042, 500047, 500061, 500064, 500071,
        500081, 500113, 701001, 701002, 701003, 701020, 701024, 701025,
    },
    'TASK_PROVIDER_UNAVAILABLE': {
        10001, 10002, 10003, 10004, 10005, 400009, 400012, 500010, 500020,
        500031, 500041, 500058, 500060, 500069, 500070, 500085, 500090,
        500111, 500112, 500170, 500313, 701007, 701009,
    },
}
_PIXVERSE_TYPES = {
    TERMINAL: {'TEXT_CONTENT_REJECTED','AUDIO_CONTENT_REJECTED','IMAGE_CONTENT_REJECTED',
               'VIDEO_CONTENT_REJECTED'},
    'TASK_RATE_LIMIT': {'CONCURRENCY_LIMIT_EXCEEDED','RATE_LIMIT_EXCEEDED'},
    'TASK_PROVIDER_UNAVAILABLE': {
        'API_KEY_INVALID','API_KEY_REQUIRED','FEATURE_ACCESS_DENIED','INSUFFICIENT_CREDITS',
        'PLAN_RESOLUTION_RESTRICTED','MEDIA_UNAVAILABLE','REMOTE_MEDIA_UNAVAILABLE','TEMPLATE_UNAVAILABLE',
    },
    'TASK_INVALID_INPUT': set("""
        AUDIO_DURATION_BELOW_THRESHOLD CAMERA_MOVEMENT_MODEL_UNSUPPORTED DURATION_OUT_OF_RANGE
        EFFECT_QUALITY_UNSUPPORTED EXTENDED_DURATION_EXCEEDS_THRESHOLD FIELD_REQUIRED FIELD_VALUE_INVALID
        FUSION_INPUT_REQUIRED IMAGE_DIMENSIONS_BELOW_THRESHOLD IMAGE_DIMENSIONS_EXCEED_THRESHOLD
        IMAGE_FORMAT_UNSUPPORTED IMAGE_INPUT_REQUIRED IMAGE_REFERENCE_COUNT_EXCEEDS_THRESHOLD
        IMAGE_REFERENCE_REQUIRED IMAGE_SIZE_EXCEEDS_THRESHOLD INPUT_KEY_DUPLICATED INPUT_KEY_REQUIRED
        MEDIA_ACCESS_DENIED MEDIA_FORMAT_UNSUPPORTED MEDIA_INPUT_REQUIRED MEDIA_NOT_FOUND MEDIA_TYPE_MISMATCH
        MEDIA_URL_INVALID MIMIC_VIDEO_DURATION_OUT_OF_RANGE MODIFY_VIDEO_DURATION_OUT_OF_RANGE
        MOTION_MODE_MODEL_UNSUPPORTED MULTI_IMAGE_INPUT_UNSUPPORTED OPTION_MODEL_UNSUPPORTED
        PARAMETER_COMBINATION_UNSUPPORTED PROMPT_REFERENCE_SYNTAX_INVALID PROMPT_REFERENCE_UNDEFINED
        QUALITY_DURATION_EXCEEDS_THRESHOLD QUALITY_DURATION_MODEL_UNSUPPORTED QUALITY_UNSUPPORTED
        REFERENCE_NAME_DUPLICATED REQUEST_BINDING_FAILED REQUEST_FIELD_TYPE_INVALID REQUEST_JSON_INVALID
        SINGLE_IMAGE_INPUT_UNSUPPORTED TEMPLATE_AUDIO_OPTION_CONFLICT TEMPLATE_ENDPOINT_MISMATCH
        TEMPLATE_FEATURE_UNSUPPORTED TEMPLATE_IMAGE_COUNT_MISMATCH TEMPLATE_IMAGE_INPUT_REQUIRED
        TEMPLATE_INPUT_TYPE_CONFLICT TEMPLATE_MEDIA_TYPE_MISMATCH TEXT_LENGTH_EXCEEDS_THRESHOLD
        VIDEO_DIMENSIONS_EXCEED_THRESHOLD VIDEO_DURATION_EXCEEDS_THRESHOLD VIDEO_ID_INVALID
        VIDEO_INPUT_REQUIRED VIDEO_REFERENCE_TOTAL_DURATION_EXCEEDS_THRESHOLD VIDEO_SIZE_EXCEEDS_THRESHOLD
    """.split()),
}
_BY_CODE = {str(n):code for code, numbers in _PIXVERSE_CODES.items() for n in numbers}
_BY_TYPE = {name:code for code, names in _PIXVERSE_TYPES.items() for name in names}


def terminal_failure(task, error, model, original):
    """Only after matching a failed video task. Never classify an unaccepted request here."""
    if terminal_policy(task, error, allow_message=original != 'INTERNAL_ERROR'):
        return TERMINAL
    if model not in ('paiwo-v7', 'paiwo-v6max'):
        return original
    categories = set()
    for part in (task, record(task.get('error')), error):
        for fields in (part, record(part.get('details')), record(part.get('data'))):
            for value in (fields.get('provider_error_type'), fields.get('reason_code'),
                          fields.get('error_code'), fields.get('code'), record(fields.get('Error')).get('Type')):
                if isinstance(value, str) and len(value) <= 64:
                    categories.add(_BY_TYPE.get(value))
            for value in (fields.get('provider_error_code'), fields.get('ErrCode')):
                if isinstance(value, str) and len(value) <= 64:
                    categories.add(_BY_TYPE.get(value) or _BY_CODE.get(value))
                elif type(value) is int and 0 < value < 10000000:
                    categories.add(_BY_CODE.get(str(value)))
    categories.discard(None)
    if TERMINAL in categories:
        return TERMINAL
    if len(categories) == 1 and (original in (None, 'INTERNAL_ERROR', 'TASK_FAILED', 'UPSTREAM_ERROR')
                                 or original in _BY_TYPE):
        return categories.pop()
    return original
