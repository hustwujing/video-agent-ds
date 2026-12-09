"""Homepage projections; no task admission or scheduling decisions belong here."""

# Split the OR so each terminal-kind branch can use (conversation_id,kind,seq).
# MAX avoids sorting all qualifying events. The assistant branch still requires
# a media turn in this conversation; orphan terminal events remain valid.
# The caller uses the conversations alias `c` and applies ownership/pagination.
LATEST_MEDIA_SEQUENCE_SQL = """GREATEST(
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
