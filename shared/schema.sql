CREATE TABLE IF NOT EXISTS accounts (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL COMMENT '账号业务标识', username VARCHAR(64) NOT NULL,
  password_hash VARCHAR(200) NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_account_id(id), UNIQUE KEY uk_account_username(username), KEY idx_account_active(is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS conversations (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL, title VARCHAR(100) NOT NULL,
  session_id VARCHAR(80) NOT NULL UNIQUE, checkpoint JSON, workspace JSON,
  active_run VARCHAR(80), project_id VARCHAR(80), library_revision BIGINT NULL,
  next_seq BIGINT NOT NULL DEFAULT 1, latest_media_seq BIGINT NOT NULL DEFAULT 0,
  director_turn_id CHAR(32), director_cancel_requested DATETIME(6),
  lease CHAR(32), lease_until DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_conversation_id(id),
  KEY ix_owner_created (owner_id,is_deleted,created_at,id), KEY ix_conversation_owner_lease (owner_id,is_deleted,lease_until,id),
  KEY ix_conversation_lease_owner (lease_until,is_deleted,owner_id,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS turns (
  id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL,
  dedupe_key VARCHAR(128) NOT NULL, source VARCHAR(24) NOT NULL, payload JSON NOT NULL,
  sequence_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键和全局入队顺序',
  status VARCHAR(20) NOT NULL DEFAULT 'queued', native_message_id VARCHAR(80),
  trace_id CHAR(32), cancel_requested DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(sequence_id), UNIQUE KEY uk_turn_id(id),
  UNIQUE KEY uk_turn_dedupe (conversation_id, dedupe_key),
  KEY ix_turn_queue (status,source,is_deleted,created_at,owner_id,sequence_id),
  KEY ix_turn_conversation (conversation_id,is_deleted,sequence_id), KEY ix_turn_active (conversation_id,status,is_deleted,sequence_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS conversation_events (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL, seq BIGINT NOT NULL, turn_id CHAR(32),
  kind VARCHAR(32) NOT NULL, payload JSON NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_event_sequence(conversation_id,seq), KEY ix_event_live(conversation_id,is_deleted,seq), KEY ix_event_turn_kind(conversation_id,turn_id,kind), KEY ix_event_kind(conversation_id,kind,seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS approvals (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL, run_id VARCHAR(80) NOT NULL,
  phase VARCHAR(20) NOT NULL, status VARCHAR(16) NOT NULL DEFAULT 'pending', summary VARCHAR(500) NOT NULL,
  scope JSON NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6), PRIMARY KEY(pk_id), UNIQUE KEY uk_approval_id(id),
  KEY ix_approval_conv (conversation_id,is_deleted,status,id), KEY ix_approval_status (status,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS media_jobs (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL, turn_id CHAR(32) NOT NULL,
  run_id VARCHAR(80) NOT NULL, kind VARCHAR(24) NOT NULL, dedupe_key CHAR(64) NOT NULL,
  payload JSON NOT NULL, result JSON, status VARCHAR(20) NOT NULL DEFAULT 'queued',
  phase VARCHAR(24) NOT NULL DEFAULT 'queued', sandbox_id VARCHAR(128),
  allocation_deadline BIGINT, execution_deadline BIGINT,
  draft_workspace JSON, lease CHAR(32), lease_until DATETIME(6),
  next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  root_turn_id CHAR(32), root_queued_at BIGINT,
  trace_id CHAR(32), cancel_requested DATETIME(6), collection_retries SMALLINT NOT NULL DEFAULT 0,
  sandbox_retries SMALLINT NOT NULL DEFAULT 0,
  created_at DATETIME(6), started_at DATETIME(6), finished_at DATETIME(6), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_media_id(id),
  UNIQUE KEY uk_media_dedupe (conversation_id, dedupe_key),
  KEY ix_media_claim (status,is_deleted,next_at,id), KEY ix_media_conversation (conversation_id,is_deleted,run_id,status,id), KEY ix_media_cleanup (phase,is_deleted,kind,id),
  admission_category VARCHAR(16) GENERATED ALWAYS AS (CASE WHEN kind='run_generation' THEN 'generation' ELSE 'editing' END) STORED,
  KEY ix_media_admission_age(admission_category,status,is_deleted,created_at,id), KEY ix_media_finished(finished_at,is_deleted,id),
  KEY ix_media_owner_status (owner_id,status,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS assets (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL,
  name VARCHAR(180) NOT NULL, media_type VARCHAR(96) NOT NULL, object_ref JSON NOT NULL,
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_asset_id(id), UNIQUE KEY uk_asset_conversation_name (conversation_id, name),KEY ix_asset_conversation_id(conversation_id,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS asset_uploads (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL,
  conversation_id CHAR(32) NOT NULL,
  name VARCHAR(180) NOT NULL,
  media_type VARCHAR(96) NOT NULL,
  object_ref JSON NOT NULL,
  expires_at DATETIME(6) NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_asset_upload_id(id),
  KEY ix_asset_upload_scope (conversation_id,is_deleted,expires_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS tool_receipts (
  turn_id CHAR(32) NOT NULL, call_key CHAR(64) NOT NULL,
  result JSON NOT NULL, conversation_id CHAR(32), pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_tool_receipt(turn_id,call_key),
  KEY ix_receipt_conversation (conversation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS login_sessions (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', token_hash CHAR(64) NOT NULL, owner_id CHAR(32) NOT NULL,
  expires DATETIME(6) NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6), PRIMARY KEY(pk_id), UNIQUE KEY uk_login_token(token_hash), KEY ix_login_expiry (expires)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS provider_attempts (
        pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', job_id CHAR(32) NOT NULL, request_key VARCHAR(96) NOT NULL,
        media_kind VARCHAR(12) NOT NULL, item_id VARCHAR(100) NOT NULL,
        project_id VARCHAR(80), task_id VARCHAR(128), state VARCHAR(24) NOT NULL DEFAULT 'submitting',
        error_code VARCHAR(80), updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
            ON UPDATE CURRENT_TIMESTAMP(6),
        receipt JSON, conversation_id CHAR(32), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
        PRIMARY KEY(pk_id), UNIQUE KEY uk_provider_request(job_id,request_key), KEY ix_provider_state (state), KEY ix_provider_created (created_at),
        KEY ix_provider_conversation (conversation_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS edit_runtime_profiles (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', template VARCHAR(128) NOT NULL, runner CHAR(64) NOT NULL, capabilities JSON NOT NULL,
  checked_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_runtime_profile(template,runner), KEY ix_edit_profile_runner (runner, checked_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS sandbox_allocation_attempts (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键',job_id CHAR(32) NOT NULL COMMENT '原媒体任务',attempt_no INT NOT NULL COMMENT '不可复用的准备重试代次',
 allocation_token CHAR(32) NOT NULL COMMENT '远端创建身份',sandbox_id VARCHAR(128) COMMENT '原分配返回的实例',state VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active/retiring/retired',
 expires_at BIGINT NOT NULL COMMENT '持续对账截止秒',next_cleanup_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '清理退避时间',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '审计软删除标记，运行期不删除分配身份',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
 PRIMARY KEY(id),UNIQUE KEY uk_allocation_attempt(job_id,attempt_no),UNIQUE KEY uk_allocation_token(allocation_token),
 KEY ix_allocation_cleanup(state,next_cleanup_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='沙箱分配身份和迟到回执清理';

CREATE TABLE IF NOT EXISTS sandbox_agent_jobs (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', job_id CHAR(32) NOT NULL,
  conversation_id CHAR(32), auth_harness VARCHAR(32), auth_model TEXT, auth_expires_at BIGINT,
  revision INT NOT NULL DEFAULT 0, event_cursor BIGINT NOT NULL DEFAULT 0,
  execution_id CHAR(32), execution_revision INT NOT NULL DEFAULT 0,
  capability_hash CHAR(64), requests_left INT NOT NULL DEFAULT 70,
  tokens_left INT NOT NULL DEFAULT 450000, is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6), PRIMARY KEY(pk_id), UNIQUE KEY uk_sandbox_agent_job(job_id), KEY ix_agent_conversation (conversation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS sandbox_agent_updates (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', job_id CHAR(32) NOT NULL, revision INT NOT NULL, turn_id CHAR(32) NOT NULL,
  payload JSON NOT NULL, conversation_id CHAR(32),
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_sandbox_agent_update(job_id,revision), UNIQUE KEY uk_sandbox_update_turn (job_id, turn_id),
  KEY ix_agent_update_conversation (conversation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


CREATE TABLE IF NOT EXISTS media_admission (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', resource VARCHAR(24) NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_media_admission_resource(resource)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
INSERT IGNORE INTO media_admission(resource) VALUES ('sandbox');

CREATE TABLE IF NOT EXISTS owner_dispatch (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', owner_id CHAR(32) NOT NULL, last_started DATETIME(6) NOT NULL,
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_owner_dispatch_owner(owner_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS director_owner_queue (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',owner_id CHAR(32) NOT NULL COMMENT '账号业务标识',ready_count BIGINT NOT NULL DEFAULT 0 COMMENT '可领取对话数',
 running_count BIGINT NOT NULL DEFAULT 0 COMMENT '运行对话数',eligible TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否进入公平领取索引',last_started DATETIME(6) NOT NULL DEFAULT '1970-01-01' COMMENT '最近领取时间',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),
 UNIQUE KEY uk_director_owner(owner_id),KEY idx_director_owner_ready(eligible,last_started,id),KEY idx_director_owner_mtime(mtime)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演调度账号公平投影';

CREATE TABLE IF NOT EXISTS director_conversation_queue (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',conversation_id CHAR(32) NOT NULL COMMENT '对话业务标识',owner_id CHAR(32) NOT NULL COMMENT '账号业务标识',
 head_turn_id CHAR(32) NOT NULL COMMENT '当前队首 turn',head_sequence_id BIGINT NOT NULL COMMENT '队首全局顺序',state VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready/running',
 deadline DATETIME(6) NULL COMMENT '外部消息最大等待截止',lease_token CHAR(32) NULL COMMENT '运行租约 token',lease_until DATETIME(6) NULL COMMENT '运行租约截止',is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),
 UNIQUE KEY uk_director_conversation(conversation_id),
 KEY idx_director_owner_head(owner_id,state,is_deleted,head_sequence_id,id),
 KEY idx_director_ready_deadline(state,is_deleted,deadline,id),KEY idx_director_running_lease(state,is_deleted,lease_until,id),KEY idx_director_queue_mtime(mtime)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演调度每对话队首投影';

CREATE TABLE IF NOT EXISTS director_queue_usage (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',scope_key VARCHAR(32) NOT NULL COMMENT '计数作用域',running_count BIGINT NOT NULL DEFAULT 0 COMMENT '集群运行导演轮次',is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),
 UNIQUE KEY uk_director_usage(scope_key,is_deleted),KEY idx_director_usage_mtime(mtime)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演集群运行配额投影';
INSERT IGNORE INTO director_queue_usage(scope_key) VALUES('global');

CREATE TABLE IF NOT EXISTS sse_connections (
 pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',token CHAR(32) NOT NULL, namespace VARCHAR(160) NOT NULL,
 owner_id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL,
 expires_at DATETIME(6) NOT NULL,is_deleted TINYINT(1) NOT NULL DEFAULT 0,ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(pk_id),UNIQUE KEY uk_sse_token(token),
 KEY ix_sse_expiry(expires_at), KEY ix_sse_scope(namespace,expires_at),
 KEY ix_sse_owner(namespace,owner_id,expires_at), KEY ix_sse_conversation(namespace,conversation_id,expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS queue_admission_usage (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键',
 category VARCHAR(16) NOT NULL COMMENT 'dialogue/generation/editing',owner_id CHAR(32) NOT NULL DEFAULT '' COMMENT '空字符串表示分类全局',active_count BIGINT NOT NULL DEFAULT 0 COMMENT '事务触发器维护的活动任务数',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '审计软删除标记，计数行保留复用',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
 PRIMARY KEY(id),UNIQUE KEY uk_queue_admission_scope(category,owner_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='队列准入计数派生投影';

CREATE TABLE IF NOT EXISTS database_maintenance (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',scope_key VARCHAR(32) NOT NULL COMMENT '维护作用域',state VARCHAR(16) NOT NULL DEFAULT 'open' COMMENT 'open/blocked',
 lease_token CHAR(32) DEFAULT NULL COMMENT '维护租约',expires_at DATETIME(6) DEFAULT NULL COMMENT '维护租约截止',is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_database_maintenance_scope(scope_key),KEY ix_database_maintenance_expiry(state,expires_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='跨主机数据库停写维护屏障';
INSERT IGNORE INTO database_maintenance(scope_key) VALUES('global');

CREATE TRIGGER IF NOT EXISTS queue_usage_turns_insert AFTER INSERT ON turns FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT 'dialogue' category,'' owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval')) delta UNION ALL SELECT 'dialogue',NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_turns_update AFTER UPDATE ON turns FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT 'dialogue' category,'' owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval')) delta UNION ALL SELECT 'dialogue',OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval')) UNION ALL SELECT 'dialogue','',(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval')) UNION ALL SELECT 'dialogue',NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_turns_delete AFTER DELETE ON turns FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT 'dialogue' category,'' owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval')) delta UNION ALL SELECT 'dialogue',OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_media_jobs_insert AFTER INSERT ON media_jobs FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT IF(NEW.kind='run_generation','generation','editing') category,'' owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running')) delta UNION ALL SELECT IF(NEW.kind='run_generation','generation','editing'),NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_media_jobs_update AFTER UPDATE ON media_jobs FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT IF(OLD.kind='run_generation','generation','editing') category,'' owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running')) delta UNION ALL SELECT IF(OLD.kind='run_generation','generation','editing'),OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running')) UNION ALL SELECT IF(NEW.kind='run_generation','generation','editing'),'',(NEW.is_deleted=0 AND NEW.status IN ('queued','running')) UNION ALL SELECT IF(NEW.kind='run_generation','generation','editing'),NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_media_jobs_delete AFTER DELETE ON media_jobs FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT IF(OLD.kind='run_generation','generation','editing') category,'' owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running')) delta UNION ALL SELECT IF(OLD.kind='run_generation','generation','editing'),OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);
