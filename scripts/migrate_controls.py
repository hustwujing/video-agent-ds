"""Install additive observability and cancellation columns on existing databases."""
from shared.db import connect

COLUMNS = {
    "turns": {"trace_id": "CHAR(32) NULL", "cancel_requested": "DATETIME(6) NULL",
              "created_at": "DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)"},
    "media_jobs": {"trace_id": "CHAR(32) NULL", "cancel_requested": "DATETIME(6) NULL",
                   "collection_retries": "SMALLINT NOT NULL DEFAULT 0",
                   "created_at": "DATETIME(6) NULL DEFAULT NULL",
                   "started_at": "DATETIME(6) NULL",
                   "finished_at": "DATETIME(6) NULL"},
    "provider_attempts": {"receipt": "JSON NULL", "created_at": "DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)"},
    "sandbox_agent_jobs": {"execution_id": "CHAR(32) NULL", "execution_revision": "INT NOT NULL DEFAULT 0"},
}

with connect(autocommit=True) as db, db.cursor() as cur:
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
