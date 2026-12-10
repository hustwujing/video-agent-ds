CREATE TABLE IF NOT EXISTS accounts (
  id CHAR(32) PRIMARY KEY, username VARCHAR(64) NOT NULL UNIQUE,
  password_hash VARCHAR(200) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS conversations (
  id CHAR(32) PRIMARY KEY, owner_id CHAR(32) NOT NULL, title VARCHAR(100) NOT NULL,
  session_id VARCHAR(80) NOT NULL UNIQUE, checkpoint JSON, workspace JSON,
  active_run VARCHAR(80), project_id VARCHAR(80),
  next_seq BIGINT NOT NULL DEFAULT 1, latest_media_seq BIGINT NOT NULL DEFAULT 0,
  director_turn_id CHAR(32), director_cancel_requested DATETIME(6),
  lease CHAR(32), lease_until DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  KEY ix_owner_created (owner_id, created_at), KEY ix_conversation_owner_lease (owner_id, lease_until),
  KEY ix_conversation_lease_owner (lease_until, owner_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS turns (
  id CHAR(32) PRIMARY KEY, conversation_id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL,
  dedupe_key VARCHAR(128) NOT NULL, source VARCHAR(24) NOT NULL, payload JSON NOT NULL,
  sequence_id BIGINT NOT NULL AUTO_INCREMENT UNIQUE,
  status VARCHAR(20) NOT NULL DEFAULT 'queued', native_message_id VARCHAR(80),
  trace_id CHAR(32), cancel_requested DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  UNIQUE KEY uk_turn_dedupe (conversation_id, dedupe_key),
  KEY ix_turn_queue (status,source,created_at,owner_id,sequence_id),
  KEY ix_turn_conversation (conversation_id, sequence_id), KEY ix_turn_active (conversation_id,status,sequence_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS conversation_events (
  conversation_id CHAR(32) NOT NULL, seq BIGINT NOT NULL, turn_id CHAR(32),
  kind VARCHAR(32) NOT NULL, payload JSON NOT NULL, PRIMARY KEY (conversation_id, seq), KEY ix_event_turn_kind(conversation_id,turn_id,kind), KEY ix_event_kind(conversation_id,kind,seq)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS approvals (
  id CHAR(32) PRIMARY KEY, conversation_id CHAR(32) NOT NULL, run_id VARCHAR(80) NOT NULL,
  phase VARCHAR(20) NOT NULL, status VARCHAR(16) NOT NULL DEFAULT 'pending', summary VARCHAR(500) NOT NULL,
  scope JSON NOT NULL, KEY ix_approval_conv (conversation_id, status), KEY ix_approval_status (status)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS media_jobs (
  id CHAR(32) PRIMARY KEY, conversation_id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL, turn_id CHAR(32) NOT NULL,
  run_id VARCHAR(80) NOT NULL, kind VARCHAR(24) NOT NULL, dedupe_key CHAR(64) NOT NULL,
  payload JSON NOT NULL, result JSON, status VARCHAR(20) NOT NULL DEFAULT 'queued',
  phase VARCHAR(24) NOT NULL DEFAULT 'queued', sandbox_id VARCHAR(128),
  allocation_deadline BIGINT, execution_deadline BIGINT,
  draft_workspace JSON, lease CHAR(32), lease_until DATETIME(6),
  next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  root_turn_id CHAR(32), root_queued_at BIGINT,
  trace_id CHAR(32), cancel_requested DATETIME(6), collection_retries SMALLINT NOT NULL DEFAULT 0,
  created_at DATETIME(6), started_at DATETIME(6), finished_at DATETIME(6),
  UNIQUE KEY uk_media_dedupe (conversation_id, dedupe_key),
  KEY ix_media_claim (status, next_at), KEY ix_media_conversation (conversation_id, run_id, status), KEY ix_media_cleanup (phase,kind),
  KEY ix_media_owner_status (owner_id,status)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS assets (
  id CHAR(32) PRIMARY KEY, conversation_id CHAR(32) NOT NULL,
  name VARCHAR(180) NOT NULL, media_type VARCHAR(96) NOT NULL, object_ref JSON NOT NULL,
  UNIQUE KEY uk_asset_conversation_name (conversation_id, name)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS asset_uploads (
  id CHAR(32) PRIMARY KEY,
  conversation_id CHAR(32) NOT NULL,
  name VARCHAR(180) NOT NULL,
  media_type VARCHAR(96) NOT NULL,
  object_ref JSON NOT NULL,
  expires_at DATETIME(6) NOT NULL,
  KEY ix_asset_upload_scope (conversation_id, expires_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS tool_receipts (
  turn_id CHAR(32) NOT NULL, call_key CHAR(64) NOT NULL,
  result JSON NOT NULL, conversation_id CHAR(32), PRIMARY KEY (turn_id, call_key),
  KEY ix_receipt_conversation (conversation_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS login_sessions (
  token_hash CHAR(64) PRIMARY KEY, owner_id CHAR(32) NOT NULL,
  expires DATETIME(6) NOT NULL, KEY ix_login_expiry (expires)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS provider_attempts (
        job_id CHAR(32) NOT NULL, request_key VARCHAR(96) NOT NULL,
        media_kind VARCHAR(12) NOT NULL, item_id VARCHAR(100) NOT NULL,
        project_id VARCHAR(80), task_id VARCHAR(128), state VARCHAR(24) NOT NULL DEFAULT 'submitting',
        error_code VARCHAR(80), updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
            ON UPDATE CURRENT_TIMESTAMP(6),
        receipt JSON, conversation_id CHAR(32),
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (job_id, request_key), KEY ix_provider_state (state), KEY ix_provider_created (created_at),
        KEY ix_provider_conversation (conversation_id)
    ) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS edit_runtime_profiles (
  template VARCHAR(128) NOT NULL, runner CHAR(64) NOT NULL, capabilities JSON NOT NULL,
  checked_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (template, runner), KEY ix_edit_profile_runner (runner, checked_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS sandbox_agent_jobs (
  job_id CHAR(32) PRIMARY KEY,
  conversation_id CHAR(32), auth_harness VARCHAR(32), auth_model TEXT, auth_expires_at BIGINT,
  revision INT NOT NULL DEFAULT 0, event_cursor BIGINT NOT NULL DEFAULT 0,
  execution_id CHAR(32), execution_revision INT NOT NULL DEFAULT 0,
  capability_hash CHAR(64), requests_left INT NOT NULL DEFAULT 70,
  tokens_left INT NOT NULL DEFAULT 450000, KEY ix_agent_conversation (conversation_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS sandbox_agent_updates (
  job_id CHAR(32) NOT NULL, revision INT NOT NULL, turn_id CHAR(32) NOT NULL,
  payload JSON NOT NULL, conversation_id CHAR(32),
  PRIMARY KEY (job_id, revision), UNIQUE KEY uk_sandbox_update_turn (job_id, turn_id),
  KEY ix_agent_update_conversation (conversation_id)
) ENGINE=InnoDB;


CREATE TABLE IF NOT EXISTS media_admission (
  resource VARCHAR(24) PRIMARY KEY
) ENGINE=InnoDB;
INSERT IGNORE INTO media_admission(resource) VALUES ('sandbox');

CREATE TABLE IF NOT EXISTS owner_dispatch (
  owner_id CHAR(32) PRIMARY KEY, last_started DATETIME(6) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS sse_connections (
 token CHAR(32) PRIMARY KEY, namespace VARCHAR(160) NOT NULL,
 owner_id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL,
 expires_at DATETIME(6) NOT NULL,
 KEY ix_sse_expiry(expires_at), KEY ix_sse_scope(namespace,expires_at),
 KEY ix_sse_owner(namespace,owner_id,expires_at), KEY ix_sse_conversation(namespace,conversation_id,expires_at)
) ENGINE=InnoDB;
