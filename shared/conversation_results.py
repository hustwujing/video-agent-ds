"""One-time reconstruction of the result cursor; never used by list reads."""

# Freeze the previous list semantics for migration and repair while writers are
# paused. Runtime reads use the stored column instead of this history scan.
LEGACY_MEDIA_SEQUENCE_SQL = """GREATEST(
    COALESCE((SELECT MAX(e.seq) FROM conversation_events e
              WHERE e.conversation_id=c.id AND e.kind='job.completed'),0),
    COALESCE((SELECT MAX(e.seq) FROM conversation_events e
              WHERE e.conversation_id=c.id AND e.kind='job.failed'),0),
    COALESCE((SELECT MAX(e.seq) FROM conversation_events e
              WHERE e.conversation_id=c.id AND e.kind='job.cancelled'),0),
    COALESCE((SELECT MAX(e.seq) FROM conversation_events e
              JOIN turns t ON t.id=e.turn_id AND t.conversation_id=c.id
              WHERE e.conversation_id=c.id AND e.kind='assistant.message'
                AND t.source='media'),0)
)"""


def rebuild(cur,*,only_missing=True,conversation_ids=None):
    args=tuple(conversation_ids) if conversation_ids is not None else ()
    if conversation_ids is not None and not args:return
    scope='c.id IN ('+','.join(['%s']*len(args))+')' if args else ''
    conditions=(['c.latest_media_seq IS NULL'] if only_missing else [])+([scope] if scope else [])
    cur.execute('UPDATE conversations c SET latest_media_seq='+LEGACY_MEDIA_SEQUENCE_SQL
                +(' WHERE '+' AND '.join(conditions) if conditions else ''),args or None)
    cur.execute('SELECT COUNT(*) AS n FROM conversations c WHERE (latest_media_seq<0 OR latest_media_seq>=next_seq)'
                +(' AND '+scope if scope else ''),args or None)
    if cur.fetchone()['n']:
        raise RuntimeError('Conversation event counters are inconsistent; inspect before enabling result cursors')
