"""Read immutable event payloads only after checking their SQL byte lengths."""
from fastapi import HTTPException
from shared.errors import Failure
from shared.runtime_config import value


class EventPage(list):
    def __init__(self, rows=(), *, more=False):
        super().__init__(rows)
        self.more = more


def select_prefix(metadata, limit):
    selected = []
    used = 0
    budget = value('EVENT_PAGE_BYTES')
    maximum = value('EVENT_PAYLOAD_BYTES')
    for row in metadata:
        if len(selected) >= limit:
            break
        size = row['payload_bytes']
        if size > maximum:
            if selected:
                break
            raise HTTPException(503, Failure('history_message_limit','历史消息超过读取容量，请联系管理员；原始消息仍保留',
                'history_read','提供排查编号检查读取上限，请勿重复发送原消息'))
        if selected and used+size > budget:
            break
        selected.append(row['seq'])
        used += size
    return selected, len(selected) < len(metadata), used


def page(cur, cid, query, args, limit, *, context_budget=None):
    """query is a static internal FROM/WHERE/ORDER fragment, always row limited."""
    cur.execute('SELECT e.seq,OCTET_LENGTH(e.payload) AS payload_bytes '+query, args)
    metadata = list(cur.fetchall())
    if context_budget is None:
        ids, more, _ = select_prefix(metadata, limit)
    else:
        # Context cannot be silently truncated: control cards may depend on it.
        total = sum(row['payload_bytes'] for row in metadata)
        if total > context_budget[0] or any(row['payload_bytes'] > value('EVENT_PAYLOAD_BYTES') for row in metadata):
            raise HTTPException(503, Failure('history_context_limit','历史上下文超过读取容量，请联系管理员；原始消息仍保留',
                'history_read','提供排查编号检查读取上限，请勿重复发送原消息'))
        context_budget[0] -= total
        ids = [row['seq'] for row in metadata]
        more = False
    if not ids:
        return EventPage(more=more)
    marks = ','.join(['%s']*len(ids))
    cur.execute('SELECT e.seq,e.kind,e.payload,e.turn_id FROM conversation_events e FORCE INDEX(ix_event_live) '
                f'WHERE e.conversation_id=%s AND e.is_deleted=0 AND e.seq IN ({marks}) ORDER BY e.seq LIMIT %s',
                (cid,*ids,len(ids)))
    rows = {row['seq']:row for row in cur.fetchall()}
    return EventPage((rows[seq] for seq in ids if seq in rows), more=more)
