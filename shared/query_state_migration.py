"""Backfill derived query state while API, workers and model gateway are paused."""

def initialize(cur):
    for table,parent,key in (('tool_receipts','turns','turn_id'),('provider_attempts','media_jobs','job_id'),
                             ('sandbox_agent_jobs','media_jobs','job_id'),('sandbox_agent_updates','media_jobs','job_id')):
        cur.execute('UPDATE '+table+' child JOIN '+parent+' parent ON parent.id=child.'+key
                    +' SET child.conversation_id=parent.conversation_id WHERE child.conversation_id IS NULL')
        cur.execute('SELECT COUNT(*) AS n FROM '+table+' child JOIN '+parent+' parent ON parent.id=child.'+key
                    +' WHERE child.conversation_id<>parent.conversation_id')
        if cur.fetchone()['n']:raise RuntimeError('Inconsistent conversation ownership in '+table)
        # Orphans stay NULL, just as the former joined DELETE left them alone.

    cur.execute("UPDATE media_jobs m JOIN conversation_events e ON e.conversation_id=m.conversation_id "
                "AND e.turn_id=m.turn_id AND e.kind='turn.queued' SET "
                "m.root_turn_id=COALESCE(NULLIF(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.root_turn_id')),''),'null'),m.turn_id),"
                "m.root_queued_at=COALESCE(JSON_EXTRACT(e.payload,'$.root_queued_at'),JSON_EXTRACT(e.payload,'$.queued_at'),JSON_EXTRACT(e.payload,'$.at')) "
                "WHERE m.root_turn_id IS NULL OR m.root_queued_at IS NULL")

    cur.execute("UPDATE sandbox_agent_jobs a JOIN media_jobs m ON m.id=a.job_id SET "
                "a.auth_harness=JSON_UNQUOTE(JSON_EXTRACT(m.payload,'$.harness')),"
                "a.auth_model=JSON_UNQUOTE(JSON_EXTRACT(m.payload,'$.model')),a.auth_expires_at=m.execution_deadline "
                "WHERE a.capability_hash IS NOT NULL AND a.execution_id IS NOT NULL "
                "AND (a.auth_harness IS NULL OR a.auth_model IS NULL OR a.auth_expires_at IS NULL) "
                "AND m.kind='agent_edit' AND m.status='running' AND m.cancel_requested IS NULL "
                "AND m.sandbox_id IS NOT NULL "
                "AND JSON_TYPE(JSON_EXTRACT(m.payload,'$.harness'))='STRING' AND JSON_TYPE(JSON_EXTRACT(m.payload,'$.model'))='STRING'")
    cur.execute("UPDATE sandbox_agent_jobs a LEFT JOIN media_jobs m ON m.id=a.job_id SET a.auth_expires_at=NULL "
                "WHERE a.capability_hash IS NOT NULL AND (m.id IS NULL OR m.kind<>'agent_edit' OR m.status<>'running' "
                "OR m.cancel_requested IS NOT NULL OR m.sandbox_id IS NULL)")

    cur.execute("UPDATE conversations c SET director_turn_id=(SELECT t.id FROM turns t WHERE t.conversation_id=c.id "
                "AND t.status='running' ORDER BY t.sequence_id LIMIT 1) WHERE c.lease_until>NOW(6)")
    cur.execute("UPDATE conversations SET director_turn_id=NULL,director_cancel_requested=NULL WHERE lease_until IS NULL OR lease_until<=NOW(6)")
    cur.execute("UPDATE conversations c LEFT JOIN turns t ON t.id=c.director_turn_id AND t.conversation_id=c.id "
                "SET c.director_cancel_requested=t.cancel_requested WHERE c.lease_until>NOW(6)")
