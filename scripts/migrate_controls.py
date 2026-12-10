"""Install task controls, server-derived ownership, and queue indexes."""
from shared.db import connect

COLUMNS = {
    "conversations": {"latest_media_seq": "BIGINT NULL DEFAULT NULL", "director_turn_id":"CHAR(32) NULL", "director_cancel_requested":"DATETIME(6) NULL"},
    "turns": {"owner_id": "CHAR(32) NULL", "trace_id": "CHAR(32) NULL", "cancel_requested": "DATETIME(6) NULL",
              "created_at": "DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)"},
    "media_jobs": {"owner_id": "CHAR(32) NULL", "trace_id": "CHAR(32) NULL", "cancel_requested": "DATETIME(6) NULL",
                   "collection_retries": "SMALLINT NOT NULL DEFAULT 0",
                   "created_at": "DATETIME(6) NULL DEFAULT NULL",
                   "started_at": "DATETIME(6) NULL",
                   "finished_at": "DATETIME(6) NULL",
                   "root_turn_id": "CHAR(32) NULL", "root_queued_at": "BIGINT NULL"},
    "provider_attempts": {"receipt": "JSON NULL", "created_at": "DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)","conversation_id":"CHAR(32) NULL"},
    "sandbox_agent_jobs": {"execution_id": "CHAR(32) NULL", "execution_revision": "INT NOT NULL DEFAULT 0", "conversation_id":"CHAR(32) NULL",
                           "auth_harness":"VARCHAR(32) NULL","auth_model":"TEXT NULL","auth_expires_at":"BIGINT NULL"},
    "sandbox_agent_updates":{"conversation_id":"CHAR(32) NULL"},
    "tool_receipts":{"conversation_id":"CHAR(32) NULL"},
}

with connect(autocommit=True) as db, db.cursor() as cur:
    # Maintenance DDL must fail promptly rather than queue behind a held
    # metadata lock. This session setting does not affect application queries.
    cur.execute('SET SESSION lock_wait_timeout=5')
    cur.execute("""CREATE TABLE IF NOT EXISTS sse_connections (
        token CHAR(32) PRIMARY KEY,namespace VARCHAR(160) NOT NULL,
        owner_id CHAR(32) NOT NULL,conversation_id CHAR(32) NOT NULL,expires_at DATETIME(6) NOT NULL,
        KEY ix_sse_expiry(expires_at),KEY ix_sse_scope(namespace,expires_at),
        KEY ix_sse_owner(namespace,owner_id,expires_at),KEY ix_sse_conversation(namespace,conversation_id,expires_at)
    ) ENGINE=InnoDB""")
    cur.execute("""CREATE TABLE IF NOT EXISTS asset_uploads (
        id CHAR(32) PRIMARY KEY, conversation_id CHAR(32) NOT NULL,
        name VARCHAR(180) NOT NULL, media_type VARCHAR(96) NOT NULL, object_ref JSON NOT NULL,
        expires_at DATETIME(6) NOT NULL, KEY ix_asset_upload_scope (conversation_id, expires_at)
    ) ENGINE=InnoDB""")
    cur.execute("""CREATE TABLE IF NOT EXISTS edit_runtime_profiles (
        template VARCHAR(128) NOT NULL, runner CHAR(64) NOT NULL, capabilities JSON NOT NULL,
        checked_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (template, runner), KEY ix_edit_profile_runner (runner, checked_at)
    ) ENGINE=InnoDB""")
    cur.execute("""CREATE TABLE IF NOT EXISTS provider_attempts (
        job_id CHAR(32) NOT NULL, request_key VARCHAR(96) NOT NULL,
        media_kind VARCHAR(12) NOT NULL, item_id VARCHAR(100) NOT NULL,
        project_id VARCHAR(80), task_id VARCHAR(128), state VARCHAR(24) NOT NULL DEFAULT 'submitting',
        error_code VARCHAR(80), updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
            ON UPDATE CURRENT_TIMESTAMP(6),
        PRIMARY KEY (job_id, request_key)
    ) ENGINE=InnoDB""")
    cur.execute("CREATE TABLE IF NOT EXISTS media_admission (resource VARCHAR(24) PRIMARY KEY) ENGINE=InnoDB")
    cur.execute("INSERT IGNORE INTO media_admission(resource) VALUES ('sandbox')")
    cur.execute("CREATE TABLE IF NOT EXISTS owner_dispatch (owner_id CHAR(32) PRIMARY KEY, "
                "last_started DATETIME(6) NOT NULL) ENGINE=InnoDB")
    for table, additions in COLUMNS.items():
        cur.execute(f"SHOW COLUMNS FROM {table}")
        names = {column["Field"] for column in cur.fetchall()}
        for column, spec in additions.items():
            if column not in names:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")

    # Nullable until reconstruction completes: a failed/partial migration must
    # retry instead of treating an uninitialized cursor as a valid zero.
    cur.execute("SHOW COLUMNS FROM conversations LIKE 'latest_media_seq'")
    if cur.fetchone()['Null']=='YES':
        from shared.conversation_results import rebuild
        rebuild(cur)
        cur.execute('ALTER TABLE conversations MODIFY COLUMN latest_media_seq BIGINT NOT NULL DEFAULT 0, ALGORITHM=INPLACE, LOCK=NONE')

    # Pause API, director and media writers before ownership migrations. Never
    # silently assign an orphan or move a task to a different account.
    cur.execute("UPDATE media_jobs j JOIN conversations c ON c.id=j.conversation_id "
                "SET j.owner_id=c.owner_id WHERE j.owner_id IS NULL")
    cur.execute("SELECT COUNT(*) AS n FROM media_jobs j LEFT JOIN conversations c ON c.id=j.conversation_id "
                "WHERE j.owner_id IS NULL OR c.id IS NULL OR j.owner_id<>c.owner_id")
    if cur.fetchone()['n']:
        raise RuntimeError('Media task ownership is missing or inconsistent; inspect before deploying workers')
    cur.execute("SHOW COLUMNS FROM media_jobs LIKE 'owner_id'")
    if cur.fetchone()['Null']=='YES':
        cur.execute('ALTER TABLE media_jobs MODIFY COLUMN owner_id CHAR(32) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE')

    cur.execute("UPDATE turns t JOIN conversations c ON c.id=t.conversation_id "
                "SET t.owner_id=c.owner_id WHERE t.owner_id IS NULL")
    cur.execute("SELECT COUNT(*) AS n FROM turns t LEFT JOIN conversations c ON c.id=t.conversation_id "
                "WHERE t.owner_id IS NULL OR c.id IS NULL OR t.owner_id<>c.owner_id")
    if cur.fetchone()['n']:
        raise RuntimeError('Turn ownership is missing or inconsistent; inspect before deploying writers')
    cur.execute("SHOW COLUMNS FROM turns LIKE 'owner_id'")
    if cur.fetchone()['Null']=='YES':
        cur.execute('ALTER TABLE turns MODIFY COLUMN owner_id CHAR(32) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE')

    # Share one queue index between admission and the director's active scan,
    # rather than maintain a second wide index for every status transition.
    cur.execute("SHOW INDEX FROM turns WHERE Key_name='ix_turn_queue'")
    queue_columns=[row['Column_name'] for row in sorted(cur.fetchall(),key=lambda row:row['Seq_in_index'])]
    if queue_columns!=['status','source','created_at','owner_id','sequence_id']:
        replacement='ADD INDEX ix_turn_queue(status,source,created_at,owner_id,sequence_id)'
        cur.execute('ALTER TABLE turns '+('DROP INDEX ix_turn_queue, ' if queue_columns else '')+replacement+', ALGORITHM=INPLACE, LOCK=NONE')

    from shared.query_state_migration import initialize
    initialize(cur)

    # Active-set lookups must not walk every historical turn/provider attempt.
    for table,name,columns in (
        ('conversation_events','ix_event_turn_kind','conversation_id,turn_id,kind'),
        ('conversation_events','ix_event_kind','conversation_id,kind,seq'),
        ('turns','ix_turn_active','conversation_id,status,sequence_id'),
        ('conversations','ix_conversation_owner_lease','owner_id,lease_until'),
        ('conversations','ix_conversation_lease_owner','lease_until,owner_id'),
        ('provider_attempts','ix_provider_state','state'),
        ('provider_attempts','ix_provider_created','created_at'),
        ('media_jobs','ix_media_cleanup','phase,kind'),
        ('media_jobs','ix_media_owner_status','owner_id,status'),
        ('approvals','ix_approval_status','status'),
        ('tool_receipts','ix_receipt_conversation','conversation_id'),
        ('provider_attempts','ix_provider_conversation','conversation_id'),
        ('sandbox_agent_jobs','ix_agent_conversation','conversation_id'),
        ('sandbox_agent_updates','ix_agent_update_conversation','conversation_id'),
    ):
        cur.execute('SHOW INDEX FROM '+table+' WHERE Key_name=%s',(name,))
        if not cur.fetchone():
            cur.execute('ALTER TABLE '+table+' ADD INDEX '+name+' ('+columns+'), ALGORITHM=INPLACE, LOCK=NONE')
