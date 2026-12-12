"""Frozen user messages for sandbox requirements, never authority to start work."""
import re

from . import db
from .errors import Failure, OperationError

MAX_TEXT_CHARS = 100000  # API MAX_MESSAGE_CHARS hard ceiling, not its current setting.
MAX_HISTORY_BYTES = 1024 * 1024


def unavailable():
    return OperationError(Failure('sandbox_user_request_unavailable', '无法核对任务的原始用户要求',
                                  'input_validation', '请检查原消息与任务的关联；不要以转述替代原文'))


def capture(cur, cid, root_turn_id):
    # Unique-key read under the caller's existing parent/turn fence. Never scan
    # conversation history or accept a model-supplied source message.
    cur.execute("SELECT id,source,JSON_EXTRACT(payload,'$.text') AS text FROM turns "
                "WHERE id=%s AND conversation_id=%s AND is_deleted=0", (root_turn_id, cid))
    row = cur.fetchone()
    if not row or row['source'] != 'user':
        raise unavailable()
    text = db.decode(row['text']) if row['text'] is not None else ''
    request = {'turn_id': row['id'], 'text': text}
    history([{'user_request': request}])
    return request


def history(payloads):
    """Exact, deduplicated messages; fail before a revision instead of truncating."""
    result, seen, size = [], {}, 2
    for payload in payloads:
        request = payload.get('user_request')
        if request is None:  # Existing executions retain their original contract.
            continue
        if (not isinstance(request, dict) or set(request) != {'turn_id', 'text'}
                or not isinstance(request['turn_id'], str)
                or not re.fullmatch('[a-f0-9]{32}', request['turn_id'])
                or not isinstance(request['text'], str)
                or len(request['text']) > MAX_TEXT_CHARS):
            raise unavailable()
        tid = request['turn_id']
        if tid in seen:
            if seen[tid] != request['text']:
                raise unavailable()
            continue
        size += len(db.encode(request).encode('utf-8')) + (2 if result else 0)
        if size > MAX_HISTORY_BYTES:
            raise OperationError(Failure('sandbox_user_request_too_large', '本任务累积的原始要求已超过处理上限',
                                         'input_validation', '请等待当前任务结束后，整理完整要求再提交新任务'))
        seen[tid] = request['text']
        result.append(dict(request))
    return result
