CREATE TABLE IF NOT EXISTS agent_model_policies (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '模型策略聚簇主键',
  role VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '固定角色业务标识',
  revision INT NOT NULL DEFAULT 0 COMMENT '策略CAS版本，零表示使用可信部署默认',
  default_model VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '已验证允许集合内的全局默认模型',
  allowed_models JSON NULL COMMENT '有界模型名清单，不包含地址或凭证',
  profile_name VARCHAR(80) NOT NULL DEFAULT 'default' COMMENT '内置提示词名称或管理员自定义名称',
  prompt_ref JSON NULL COMMENT '全局提示词不可变正文引用',
  updated_by CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '最后修改的明确管理员账号',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '策略归档标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_agent_policy_role(role) COMMENT '固定角色策略及并发修改锁'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='管理员模型策略，原任务另存冻结快照';
INSERT IGNORE INTO agent_model_policies(role) VALUES('script_writer'),('storyboard'),('video_analysis'),('image'),('video');

CREATE TABLE IF NOT EXISTS conversation_agent_settings (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '会话模型设置聚簇主键',
  conversation_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原会话权限与生命周期边界',
  owner_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原会话所属账号',
  role VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '固定角色',
  revision INT NOT NULL COMMENT '设置CAS版本',
  model VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '显式选择，NULL使用全局默认',
  profile JSON NULL COMMENT '准确个人profile_id与version，NULL使用全局默认',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '随原会话有界归档',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_conversation_agent_role(conversation_id,role) COMMENT '每会话每角色仅一份当前选择',
  KEY idx_conversation_agent_page(conversation_id,is_deleted,id) COMMENT '有界读取和会话归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='用户会话设置，仅对后续新操作生效';

CREATE TABLE IF NOT EXISTS agent_prompt_profiles (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '个人提示词版本聚簇主键',
  profile_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '个人提示词不可变业务标识',
  version INT NOT NULL COMMENT '仅追加的正文版本',
  owner_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '正文访问与修改账号边界',
  role VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '提示词适用的子Agent角色',
  name VARCHAR(80) NOT NULL COMMENT '当前版本展示名称',
  body_ref JSON NOT NULL COMMENT 'BOSS正文引用，含UTF8字节数及摘要',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '仅隐藏新选择，不删除被任务引用的正文',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '版本创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '归档时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_agent_profile_version(profile_id,version) COMMENT '准确不可变版本及原任务恢复',
  KEY idx_agent_profile_owner(owner_id,is_deleted,id) COMMENT '有界个人版本列表',
  KEY idx_agent_profile_quota(owner_id,id) COMMENT '包含归档的保留版本额度',
  KEY idx_agent_profile_latest(owner_id,profile_id,version,id) COMMENT '同一所有者下的最新版本CAS'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='个人提示词不可变版本元信息，正文存BOSS';

CREATE TABLE IF NOT EXISTS agent_settings_receipts (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '设置写入回执聚簇主键',
  owner_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '实际操作账号',
  conversation_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '会话设置所属对话，其他范围NULL',
  request_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '客户端准确幂等身份',
  request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '操作范围及内容摘要，重用身份改内容拒绝',
  result JSON NOT NULL COMMENT '有界原设置版本元信息，不含提示词正文或凭证',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '业务归档标记，原幂等身份继续保留',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '操作受理时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '归档时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_agent_settings_request(owner_id,request_id) COMMENT '同账号重复写入仅受理一次',
  KEY idx_agent_settings_receipt_page(conversation_id,is_deleted,id) COMMENT '会话回执有界归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='设置修改与回执原子提交，无外部调用';

CREATE TABLE IF NOT EXISTS director_model_capacity (
  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  scope_key VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  is_deleted TINYINT NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  UNIQUE KEY uk_director_model_capacity(scope_key)
) ENGINE=InnoDB;
INSERT IGNORE INTO director_model_capacity(scope_key) VALUES('global');
CREATE TABLE IF NOT EXISTS director_model_requests (
  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  request_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  conversation_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  input_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  lease_token CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  state VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  provider_request_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NULL,
  unconfirmed_until DATETIME(6) NOT NULL,
  review_at DATETIME(6) NULL,
  error_code VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  is_deleted TINYINT NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  UNIQUE KEY uk_director_model_request(request_id),
  KEY ix_director_model_input_state(input_id,state,id),
  KEY ix_director_model_input(input_id,id),
  KEY ix_director_model_execution(conversation_id,lease_token,state,id),
  KEY ix_director_model_hash(input_id,request_hash,id),
  KEY ix_director_model_pending(state,id),
  KEY ix_director_model_expiry(state,unconfirmed_until,id),
  KEY ix_director_model_review(review_at,id),
  KEY ix_director_model_delete(conversation_id,is_deleted,id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS accounts (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL COMMENT '账号业务标识', username VARCHAR(64) NOT NULL,
  password_hash VARCHAR(200) NOT NULL, message_priority TINYINT NOT NULL DEFAULT 0 COMMENT '消息优先等级0普通1高优', priority_version BIGINT NOT NULL DEFAULT 0 COMMENT '优先等级版本', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_account_id(id), UNIQUE KEY uk_account_username(username), KEY idx_account_active(is_deleted,id), KEY idx_account_priority_refresh(message_priority,is_deleted,pk_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS conversation_create_receipts (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键',
  owner_id CHAR(32) NOT NULL COMMENT '请求所属账号',
  request_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '客户端创建请求标识',
  request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原始标题和复制来源摘要',
  conversation_id CHAR(32) NOT NULL COMMENT '原请求创建的对话标识，归档后仍保留',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '归档标记，归档不释放幂等键',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '受理时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
  PRIMARY KEY(id), UNIQUE KEY uk_conversation_create(owner_id,request_id) COMMENT '同账号同创建请求仅产生一个对话'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='创建及复制对话的幂等回执';

CREATE TABLE IF NOT EXISTS conversations (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL, title VARCHAR(100) NOT NULL,
  session_id VARCHAR(80) NOT NULL UNIQUE, checkpoint JSON, workspace JSON,
  active_run VARCHAR(80), project_id VARCHAR(80), library_revision BIGINT NULL,
  deletion_state VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active/deleting/deleted',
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
 admission_bucket VARCHAR(8) NOT NULL DEFAULT '#00' COMMENT '原始配额桶',
  id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL,
  dedupe_key VARCHAR(128) NOT NULL, source VARCHAR(24) NOT NULL, payload JSON NOT NULL,
  queue_class TINYINT NOT NULL DEFAULT 0 COMMENT '缓存判级0普通1优先', priority_reason VARCHAR(32) NOT NULL DEFAULT 'normal' COMMENT '缓存判级原因',
  sequence_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键和全局入队顺序',
  status VARCHAR(20) NOT NULL DEFAULT 'queued', native_message_id VARCHAR(80),
  origin_turn_id CHAR(32) DEFAULT NULL COMMENT '直接父轮次', root_turn_id CHAR(32) DEFAULT NULL COMMENT '根用户轮次',
  root_queued_at BIGINT DEFAULT NULL COMMENT '根用户轮次入队毫秒时间',
  trace_id CHAR(32), cancel_requested DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(sequence_id), UNIQUE KEY uk_turn_id(id),
  UNIQUE KEY uk_turn_dedupe (conversation_id, dedupe_key),
  KEY ix_turn_queue (status,source,is_deleted,created_at,owner_id,sequence_id),
  KEY ix_turn_conversation (conversation_id,is_deleted,sequence_id), KEY ix_turn_active (conversation_id,status,is_deleted,sequence_id),
  KEY ix_turn_inbox (conversation_id,source,status,is_deleted,sequence_id) COMMENT '活跃会话追加用户消息',
  KEY ix_turn_root_queue(conversation_id,root_turn_id,source,status,is_deleted,sequence_id),
  KEY ix_turn_priority(conversation_id,is_deleted,queue_class,status,sequence_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS conversation_events (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL, seq BIGINT NOT NULL, turn_id CHAR(32),
  kind VARCHAR(32) NOT NULL, ref_type VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT 'job/approval等结构化引用类型',
  ref_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '结构化业务引用，不再从JSON检索',
  payload JSON NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  progress_item_hash BINARY(32) GENERATED ALWAYS AS (IF(kind='job.progress',UNHEX(SHA2(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.item_id')),256)),NULL)) STORED COMMENT '进度素材定位摘要，与事件原子生成；原 item_id 仍需复核',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_event_sequence(conversation_id,seq), KEY ix_event_live(conversation_id,is_deleted,seq),
  KEY ix_event_turn_kind(conversation_id,turn_id,is_deleted,kind,seq), KEY ix_event_kind(conversation_id,kind,is_deleted,seq),
  KEY ix_event_ref(conversation_id,ref_type,ref_id,is_deleted,kind,seq),
  KEY ix_event_progress_item(conversation_id,ref_type,ref_id,is_deleted,kind,progress_item_hash,seq) COMMENT '按任务素材定位最新进度，避免遍历事件历史',
 KEY ix_archive_conversation_events(conversation_id,is_deleted,pk_id) COMMENT '按对话与聚簇键分批归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS approvals (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL, run_id VARCHAR(80) NOT NULL,
  phase VARCHAR(20) NOT NULL, consumed_job_id CHAR(32) COMMENT '一次消费绑定的原媒体任务', dedupe_key CHAR(64) NOT NULL COMMENT '同一确认请求的幂等业务键', status VARCHAR(16) NOT NULL DEFAULT 'pending', summary VARCHAR(500) NOT NULL,
  scope JSON NOT NULL, is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6), PRIMARY KEY(pk_id), UNIQUE KEY uk_approval_id(id), UNIQUE KEY uk_approval_dedupe(conversation_id,dedupe_key),
  KEY ix_approval_conv (conversation_id,is_deleted,status,id), KEY ix_approval_status (status,is_deleted,id),
 KEY ix_archive_approvals(conversation_id,is_deleted,pk_id) COMMENT '按对话与聚簇键分批归档',
  KEY ix_approval_run_status (conversation_id,run_id,is_deleted,status,pk_id) COMMENT '按对话和项目查询审批状态'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS generation_plans (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL, run_id VARCHAR(80) NOT NULL,
  plan_version BIGINT NOT NULL, targets JSON NOT NULL COMMENT '分媒体域的明确对象内容摘要', creative_hash CHAR(64),
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(id), UNIQUE KEY uk_generation_plan(conversation_id,run_id), KEY idx_generation_plan_page(conversation_id,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='workspace 同事务维护的生成范围权威';

CREATE TABLE IF NOT EXISTS creative_plans (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL, run_id VARCHAR(80) NOT NULL,
  plan_version BIGINT NOT NULL, content_hash CHAR(64) NOT NULL, script_doc JSON NOT NULL,
  confirmed_hash CHAR(64), confirmation_gate_id CHAR(32), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(id), UNIQUE KEY uk_creative_plan(conversation_id,run_id), KEY idx_creative_plan_page(conversation_id,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='版本绑定的创作剧本确认，与付费授权分离';

CREATE TABLE IF NOT EXISTS interaction_gates (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', gate_id CHAR(32) NOT NULL,
  conversation_id CHAR(32) NOT NULL, turn_id CHAR(32) NOT NULL, dedupe_key CHAR(64) NOT NULL,
  revision INT NOT NULL DEFAULT 1, state VARCHAR(16) NOT NULL DEFAULT 'pending',
  content JSON NOT NULL, response JSON COMMENT '已受理的用户选择摘要，不含授权或对象引用', workspace_version CHAR(64) NOT NULL,
  refresh_count INT NOT NULL DEFAULT 0, refresh_turn_id CHAR(32),
  refresh_job_id CHAR(32) COMMENT '当前刷新移交的唯一媒体任务',
  refresh_selection JSON COMMENT '原用户指定的替换选项，空列表表示整批', expires_at DATETIME(6) NOT NULL,
  is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(id), UNIQUE KEY uk_interaction_gate(gate_id), UNIQUE KEY uk_interaction_dedupe(conversation_id,dedupe_key),
  KEY idx_interaction_page(conversation_id,is_deleted,id), KEY idx_interaction_active(conversation_id,state,is_deleted,id),
  KEY idx_interaction_expiry(state,is_deleted,expires_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='用户选择卡片，不作为付费授权';

CREATE TABLE IF NOT EXISTS interaction_receipts (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL,
  gate_id CHAR(32) NOT NULL, request_id CHAR(32) NOT NULL, request_hash CHAR(64) NOT NULL, result JSON NOT NULL,
  is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(id), UNIQUE KEY uk_interaction_receipt(conversation_id,request_id), KEY idx_interaction_receipt_page(conversation_id,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='用户卡片操作的不可变幂等回执';

CREATE TABLE IF NOT EXISTS media_jobs (
 execution_bucket TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '媒体运行桶',
 sandbox_bucket TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '沙箱资源桶',
 admission_bucket VARCHAR(8) NOT NULL DEFAULT '#00' COMMENT '原始配额桶',
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL, owner_id CHAR(32) NOT NULL, turn_id CHAR(32) NOT NULL,
  run_id VARCHAR(80) NOT NULL, kind VARCHAR(24) NOT NULL, dedupe_key CHAR(64) NOT NULL,
  generation_domain VARCHAR(5) NOT NULL DEFAULT 'video' COMMENT 'run_generation 的固定媒体域 image/video，由已消费审批决定',
  payload JSON NOT NULL, result JSON, status VARCHAR(20) NOT NULL DEFAULT 'queued',
  phase VARCHAR(24) NOT NULL DEFAULT 'queued', sandbox_id VARCHAR(128),
  allocation_deadline BIGINT, execution_deadline BIGINT,
  draft_workspace JSON, lease CHAR(32), lease_until DATETIME(6),
  next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  queue_deadline DATETIME(6) DEFAULT NULL COMMENT '排队超时绝对时间，避免运行期函数扫描',
  root_turn_id CHAR(32), root_queued_at BIGINT,
  trace_id CHAR(32), cancel_requested DATETIME(6), collection_retries SMALLINT NOT NULL DEFAULT 0,
  sandbox_retries SMALLINT NOT NULL DEFAULT 0,
  created_at DATETIME(6), started_at DATETIME(6), finished_at DATETIME(6), is_deleted TINYINT(1) NOT NULL DEFAULT 0,
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_media_id(id),
  UNIQUE KEY uk_media_dedupe (conversation_id, dedupe_key),
  KEY ix_media_claim (status,is_deleted,next_at,id), KEY ix_media_conversation (conversation_id,is_deleted,run_id,status,id), KEY ix_media_cleanup (phase,is_deleted,kind,id),
  admission_category VARCHAR(16) GENERATED ALWAYS AS (CASE WHEN kind='run_generation' AND generation_domain='image' THEN 'image_generation' WHEN kind='run_generation' THEN 'generation' WHEN kind IN ('image_search','reference_discover') THEN 'discovery' ELSE 'editing' END) STORED,
  KEY ix_media_admission_age(admission_category,status,is_deleted,created_at,id), KEY ix_media_finished(finished_at,is_deleted,id),
  KEY ix_media_owner_status (owner_id,status,is_deleted,id),
  KEY ix_media_conversation_active(conversation_id,is_deleted,status,created_at,id),
  KEY ix_media_conversation_phase(conversation_id,is_deleted,phase,id),
  KEY ix_media_cleanup_due(phase,is_deleted,next_at,id),
  KEY ix_media_queue_deadline(status,is_deleted,admission_category,queue_deadline,id),
 KEY ix_archive_media_jobs(conversation_id,is_deleted,pk_id) COMMENT '按对话与聚簇键分批归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS discovery_model_attempts (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 conversation_id CHAR(32) NOT NULL COMMENT '原请求会话，用于删除与未决对账',
 job_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原素材发现、参考分析或视频审片任务',
 call_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '操作与规范化输入摘要',
 request_key CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '不可变外部请求编号',
 kind VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'responses/image_filter/reference_analysis/video_review',
 state VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'started/completed/failed/unknown',
 output_budget INT NOT NULL COMMENT '单次模型输出token上限，不是实际账单',
 response JSON DEFAULT NULL COMMENT '有界完整回执供原任务恢复',
 error JSON DEFAULT NULL COMMENT '结构化错误与副作用状态',
 unconfirmed_until DATETIME(6) DEFAULT NULL COMMENT '原请求未获确认时的本地占位强制释放期限',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id), UNIQUE KEY uk_discovery_call(job_id,call_key),
 UNIQUE KEY uk_discovery_request(job_id,request_key),
 KEY idx_discovery_job(job_id,id), KEY idx_discovery_pending(state,id), KEY idx_discovery_rate(ctime,id),
 KEY idx_discovery_conversation(conversation_id,state,id), KEY idx_discovery_delete(conversation_id,is_deleted,id)
 ,KEY idx_discovery_expiry(state,unconfirmed_until,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材发现模型请求账本，未决请求禁止重放';

CREATE TABLE IF NOT EXISTS assets (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL,
  name VARCHAR(180) NOT NULL, media_type VARCHAR(96) NOT NULL, object_ref JSON NOT NULL,
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_asset_id(id), UNIQUE KEY uk_asset_conversation_name (conversation_id, name),KEY ix_asset_conversation_id(conversation_id,is_deleted,id),
  KEY ix_asset_conversation_name_page(conversation_id,is_deleted,name,id)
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
        reconcile_at DATETIME(6) DEFAULT NULL COMMENT '原请求只读对账下次执行时间',
        reconcile_token CHAR(32) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '本次对账 fencing 身份',
        unconfirmed_until DATETIME(6) DEFAULT NULL COMMENT '未取得原请求状态时的本地占位强制释放期限',
        review_at DATETIME(6) DEFAULT NULL COMMENT '异常队列进入时间，保留审计',
        review_reason VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '有界机器可判定异常原因',
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
        PRIMARY KEY(pk_id), UNIQUE KEY uk_provider_request(job_id,request_key), KEY ix_provider_state (state), KEY ix_provider_created (created_at),
        KEY ix_provider_domain_state (media_kind,state,pk_id), KEY ix_provider_domain_created (media_kind,created_at,pk_id),
        KEY ix_provider_conversation (conversation_id), KEY ix_provider_conversation_state (conversation_id,state,pk_id),
        KEY ix_provider_reconcile (state,reconcile_at,pk_id), KEY ix_provider_review (review_at,pk_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS reference_candidates (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话', ref_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '候选业务标识',
  discovery_job_id CHAR(32) NOT NULL COMMENT '发现任务', discovery_turn_id CHAR(32) NOT NULL COMMENT '触发发现的轮次',
  direct_confirmed TINYINT(1) NOT NULL DEFAULT 0 COMMENT '原用户轮次已明确要求直接分析链接',
  state VARCHAR(16) NOT NULL DEFAULT 'available' COMMENT 'available/analyzing/analyzed', analysis_job_id CHAR(32),
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_reference_candidate(conversation_id,ref_id),
  KEY idx_reference_candidate_job(discovery_job_id,is_deleted,pk_id), KEY idx_reference_candidate_state(conversation_id,state,is_deleted,pk_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='联网参考候选确认与分析权威';

CREATE TABLE IF NOT EXISTS catalog_character_selections (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话',
  pack_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '准确库内角色包标识',
  state VARCHAR(16) NOT NULL COMMENT 'pending/handled/confirmed，非生成授权',
  item_id BIGINT DEFAULT NULL COMMENT '实际预览绑定的素材标识',
  item_version INT DEFAULT NULL COMMENT '原会话绑定的准确素材版本',
  confirmed_variants JSON NOT NULL COMMENT '最多64个实际确认造型标识',
  confirmation_gate_id CHAR(32) DEFAULT NULL COMMENT '最近一次实际角色卡片答复',
  confirmation_revision INT DEFAULT NULL COMMENT '实际答复版本',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '软删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '更新时间',
  PRIMARY KEY(id), UNIQUE KEY uk_catalog_selection(conversation_id,pack_id) COMMENT '会话内角色包唯一选择',
  KEY idx_catalog_selection_pending(conversation_id,state,is_deleted,id) COMMENT '按状态查询待处理角色',
  KEY idx_catalog_selection_page(conversation_id,is_deleted,id) COMMENT '按对话分页归档角色选择'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='实际库内角色及造型确认，与绑定和付费授权分离';

CREATE TABLE IF NOT EXISTS reference_analysis_dispatches (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话',
  ref_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '准确原参考标识',
  group_id CHAR(32) DEFAULT NULL COMMENT '原实际选择组',
  confirmation_gate_id CHAR(32) DEFAULT NULL COMMENT '实际用户选择卡片',
  confirmation_revision INT DEFAULT NULL COMMENT '实际选择版本',
  state VARCHAR(16) NOT NULL COMMENT 'pending/attempted/withdrawn，非任务队列',
  first_job_id CHAR(32) DEFAULT NULL COMMENT '首次受理解析身份，取消和失败不清空',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '软删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '更新时间',
  PRIMARY KEY(id), UNIQUE KEY uk_reference_dispatch(conversation_id,ref_id) COMMENT '会话内参考分派去重',
  KEY idx_reference_dispatch_pending(conversation_id,state,is_deleted,id) COMMENT '待分派参考队列',
  KEY idx_reference_dispatch_group(conversation_id,group_id,state,is_deleted,id) COMMENT '按组核对分派状态',
  KEY idx_reference_dispatch_page(conversation_id,is_deleted,id) COMMENT '分页归档参考分派'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='实际选择与首次解析受理投影，不自动重试';

CREATE TABLE IF NOT EXISTS edit_runtime_profiles (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', template VARCHAR(128) NOT NULL, runner CHAR(64) NOT NULL, capabilities JSON NOT NULL,
  checked_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY(pk_id), UNIQUE KEY uk_runtime_profile(template,runner), KEY ix_edit_profile_runner (runner, checked_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS sandbox_allocation_attempts (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键',job_id CHAR(32) NOT NULL COMMENT '原媒体任务',attempt_no INT NOT NULL COMMENT '不可复用的准备重试代次',
 allocation_token CHAR(32) NOT NULL COMMENT '远端创建身份',sandbox_id VARCHAR(128) COMMENT '原分配返回的实例',state VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active/retiring/retired/expired_unknown',
 cleanup_receipt JSON DEFAULT NULL COMMENT '原身份有界清理回执，仅含实例标识与结果',
 cleanup_token CHAR(32) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '独立清理领取围栏',
 unconfirmed_until DATETIME(6) DEFAULT NULL COMMENT '未确认本地占位释放期限',
 review_at DATETIME(6) DEFAULT NULL COMMENT '未知释放异常队列时间',
 review_reason VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '未确认释放原因',
 expires_at BIGINT NOT NULL COMMENT '原远端预期最长存活秒',next_cleanup_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '清理退避时间',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '审计软删除标记，运行期不删除分配身份',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
 PRIMARY KEY(id),UNIQUE KEY uk_allocation_attempt(job_id,attempt_no),UNIQUE KEY uk_allocation_token(allocation_token),
 KEY ix_allocation_review(review_at,id),
 KEY ix_allocation_cleanup(state,next_cleanup_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='沙箱分配身份和迟到回执清理';

CREATE TABLE IF NOT EXISTS sandbox_agent_jobs (
  pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', job_id CHAR(32) NOT NULL,
  conversation_id CHAR(32), auth_harness VARCHAR(32), auth_model TEXT, auth_expires_at BIGINT,
  revision INT NOT NULL DEFAULT 0, event_cursor BIGINT NOT NULL DEFAULT 0,
  last_issue JSON DEFAULT NULL COMMENT '最近一次沙箱命令失败的有界内部诊断，不向用户接口返回',
  execution_id CHAR(32), execution_revision INT NOT NULL DEFAULT 0,
  capability_hash CHAR(64), requests_left INT NOT NULL DEFAULT 70,
  tokens_left INT NOT NULL DEFAULT 450000, is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6), PRIMARY KEY(pk_id), UNIQUE KEY uk_sandbox_agent_job(job_id), KEY ix_agent_conversation (conversation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS model_gateway_capacity (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键', scope_key VARCHAR(32) NOT NULL COMMENT '集群准入锁',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id), UNIQUE KEY uk_gateway_capacity(scope_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='模型集群准入串行化锁';
INSERT IGNORE INTO model_gateway_capacity(scope_key) VALUES ('global');

CREATE TABLE IF NOT EXISTS model_gateway_requests (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键', request_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '提交前持久化原请求身份',
 job_id CHAR(32) NOT NULL, conversation_id CHAR(32), execution_id CHAR(32) NOT NULL,
 harness VARCHAR(16) NOT NULL, request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 state VARCHAR(24) NOT NULL DEFAULT 'started' COMMENT 'started/completed/rejected/unknown/expired_unknown',
 reserved_tokens INT NOT NULL, actual_tokens INT, provider_request_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin,
 unconfirmed_until DATETIME(6) NOT NULL, review_at DATETIME(6), error_code VARCHAR(64),
 is_deleted TINYINT(1) NOT NULL DEFAULT 0, ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id), UNIQUE KEY uk_gateway_request(request_id),
 KEY ix_gateway_job_state(job_id,state,id), KEY ix_gateway_execution_hash(execution_id,request_hash,id),
 KEY ix_gateway_pending(state,id), KEY ix_gateway_expiry(state,unconfirmed_until,id),
 KEY ix_gateway_review(review_at,id), KEY ix_gateway_delete(conversation_id,is_deleted,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='模型原请求、保守预算与未知占位审计';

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
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',owner_id CHAR(32) NOT NULL COMMENT '账号业务标识',priority_ready_count BIGINT NOT NULL DEFAULT 0 COMMENT '优先ready会话数', priority_eligible TINYINT NOT NULL DEFAULT 0 COMMENT '优先可领取', normal_eligible TINYINT NOT NULL DEFAULT 0 COMMENT '普通可领取',
 ready_count BIGINT NOT NULL DEFAULT 0 COMMENT '可领取对话数',
 running_count BIGINT NOT NULL DEFAULT 0 COMMENT '运行对话数',eligible TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否进入公平领取索引',last_started DATETIME(6) NOT NULL DEFAULT '1970-01-01' COMMENT '最近领取时间',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),
 UNIQUE KEY uk_director_owner(owner_id),KEY idx_director_priority_owner(priority_eligible,is_deleted,last_started,id), KEY idx_director_normal_owner(normal_eligible,is_deleted,last_started,id), KEY idx_director_owner_ready(eligible,last_started,id),KEY idx_director_owner_mtime(mtime)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演调度账号公平投影';

CREATE TABLE IF NOT EXISTS director_conversation_queue (
 run_bucket VARCHAR(8) NOT NULL DEFAULT 'run:00' COMMENT '原始配额桶',
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',conversation_id CHAR(32) NOT NULL COMMENT '对话业务标识',owner_id CHAR(32) NOT NULL COMMENT '账号业务标识',
 is_priority TINYINT NOT NULL DEFAULT 0 COMMENT '会话有效类别',
 head_turn_id CHAR(32) NOT NULL COMMENT '当前队首 turn',head_sequence_id BIGINT NOT NULL COMMENT '队首全局顺序',state VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready/running',
 deadline DATETIME(6) NULL COMMENT '外部消息最大等待截止',lease_token CHAR(32) NULL COMMENT '运行租约 token',lease_until DATETIME(6) NULL COMMENT '运行租约截止',is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),
 UNIQUE KEY uk_director_conversation(conversation_id),
 KEY idx_director_owner_head(owner_id,state,is_deleted,head_sequence_id,id), KEY idx_director_priority_head(owner_id,state,is_deleted,is_priority,head_sequence_id,id),
 KEY idx_director_ready_deadline(state,is_deleted,deadline,id),KEY idx_director_running_lease(state,is_deleted,lease_until,id),KEY idx_director_queue_mtime(mtime)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演调度每对话队首投影';

CREATE TABLE IF NOT EXISTS director_queue_usage (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',scope_key VARCHAR(32) NOT NULL COMMENT '计数作用域',running_count BIGINT NOT NULL DEFAULT 0 COMMENT '集群运行导演轮次',is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),
 UNIQUE KEY uk_director_usage(scope_key,is_deleted),KEY idx_director_usage_mtime(mtime)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演集群运行配额投影';
INSERT IGNORE INTO director_queue_usage(scope_key) VALUES ('run:00'),('run:01'),('run:02'),('run:03'),('run:04'),('run:05'),('run:06'),('run:07'),('run:08'),('run:09'),('run:10'),('run:11'),('run:12'),('run:13'),('run:14'),('run:15');

CREATE TABLE IF NOT EXISTS conversation_activity_state (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',conversation_id CHAR(32) NOT NULL COMMENT '对话业务标识',
 queued_turns BIGINT NOT NULL DEFAULT 0 COMMENT '排队轮次数',running_turns BIGINT NOT NULL DEFAULT 0 COMMENT '运行轮次数',
 queued_media BIGINT NOT NULL DEFAULT 0 COMMENT '排队媒体任务数',running_media BIGINT NOT NULL DEFAULT 0 COMMENT '运行媒体任务数',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_conversation_activity(conversation_id),KEY ix_conversation_activity_mtime(mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='对话当前活动任务投影';

CREATE TABLE IF NOT EXISTS media_owner_queue (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',category VARCHAR(16) NOT NULL COMMENT 'generation/editing/discovery',owner_id CHAR(32) NOT NULL,
 ready_count BIGINT NOT NULL DEFAULT 0,admission_ready_count BIGINT NOT NULL DEFAULT 0,continuation_ready_count BIGINT NOT NULL DEFAULT 0,
 running_count BIGINT NOT NULL DEFAULT 0,eligible_admission TINYINT(1) NOT NULL DEFAULT 0,eligible_continuation TINYINT(1) NOT NULL DEFAULT 0,
 admission_head_job_id CHAR(32) DEFAULT NULL COMMENT '最早可准入任务',admission_head_next_at DATETIME(6) DEFAULT NULL COMMENT '最早准入时间',
 continuation_head_job_id CHAR(32) DEFAULT NULL COMMENT '最早可续办任务',continuation_head_next_at DATETIME(6) DEFAULT NULL COMMENT '最早续办时间',
 last_started DATETIME(6) NOT NULL DEFAULT '1970-01-01',is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_media_owner_queue(category,owner_id),
 KEY idx_media_owner_lock(owner_id,is_deleted,id),
 KEY idx_media_owner_admission(category,eligible_admission,admission_head_next_at,last_started,id),
 KEY idx_media_owner_continuation(category,eligible_continuation,continuation_head_next_at,last_started,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='媒体任务账号公平调度投影';

CREATE TABLE IF NOT EXISTS media_owner_usage (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',owner_id CHAR(32) NOT NULL COMMENT '账号业务标识',
 running_count BIGINT NOT NULL DEFAULT 0 COMMENT '该账号跨生成与剪辑的运行任务数',is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
 PRIMARY KEY(id),UNIQUE KEY uk_media_owner_usage(owner_id),KEY idx_media_owner_usage_mtime(mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='媒体账号跨类别运行额度投影';

CREATE TABLE IF NOT EXISTS media_job_queue (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',job_id CHAR(32) NOT NULL,category VARCHAR(16) NOT NULL,owner_id CHAR(32) NOT NULL,
 state VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready/leased/done',phase_class VARCHAR(16) NOT NULL DEFAULT 'admission' COMMENT 'admission/continuation',
 resource VARCHAR(24) DEFAULT NULL COMMENT 'sandbox等全局资源',next_at DATETIME(6) NOT NULL,deadline DATETIME(6) DEFAULT NULL,
 lease_token CHAR(32) DEFAULT NULL,lease_until DATETIME(6) DEFAULT NULL,is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_media_job_queue(job_id),
 KEY idx_media_job_due(category,state,phase_class,is_deleted,next_at,id),KEY idx_media_job_owner(owner_id,category,phase_class,state,is_deleted,next_at,id),
 KEY idx_media_job_deadline(state,is_deleted,deadline,id),KEY idx_media_job_lease(state,is_deleted,lease_until,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='媒体任务可领取投影';

CREATE TABLE IF NOT EXISTS media_queue_usage (
 bucket TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '逻辑配额桶 0 至 15',
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',category VARCHAR(16) NOT NULL,running_count BIGINT NOT NULL DEFAULT 0,
 is_deleted TINYINT(1) NOT NULL DEFAULT 0,ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_media_queue_usage(category,bucket)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='媒体分类运行额度投影';
INSERT IGNORE INTO media_queue_usage(category,bucket) VALUES ('image_generation',0),('image_generation',1),('image_generation',2),('image_generation',3),('image_generation',4),('image_generation',5),('image_generation',6),('image_generation',7),('image_generation',8),('image_generation',9),('image_generation',10),('image_generation',11),('image_generation',12),('image_generation',13),('image_generation',14),('image_generation',15),
('generation',0),('generation',1),('generation',2),('generation',3),('generation',4),('generation',5),('generation',6),('generation',7),('generation',8),('generation',9),('generation',10),('generation',11),('generation',12),('generation',13),('generation',14),('generation',15),
('editing',0),('editing',1),('editing',2),('editing',3),('editing',4),('editing',5),('editing',6),('editing',7),('editing',8),('editing',9),('editing',10),('editing',11),('editing',12),('editing',13),('editing',14),('editing',15),
('discovery',0),('discovery',1),('discovery',2),('discovery',3),('discovery',4),('discovery',5),('discovery',6),('discovery',7),('discovery',8),('discovery',9),('discovery',10),('discovery',11),('discovery',12),('discovery',13),('discovery',14),('discovery',15);

CREATE TABLE IF NOT EXISTS media_resource_usage (
 bucket TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '逻辑配额桶 0 至 15',
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',resource VARCHAR(24) NOT NULL,active_count BIGINT NOT NULL DEFAULT 0,
 is_deleted TINYINT(1) NOT NULL DEFAULT 0,ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_media_resource_usage(resource,bucket)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='媒体全局稀缺资源额度投影';
INSERT IGNORE INTO media_resource_usage(resource,bucket) VALUES ('sandbox',0),('sandbox',1),('sandbox',2),('sandbox',3),('sandbox',4),('sandbox',5),('sandbox',6),('sandbox',7),('sandbox',8),('sandbox',9),('sandbox',10),('sandbox',11),('sandbox',12),('sandbox',13),('sandbox',14),('sandbox',15);

CREATE TABLE IF NOT EXISTS conversation_workspace_files (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',conversation_id CHAR(32) NOT NULL,path VARCHAR(4096) NOT NULL,
 path_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '完整path SHA256，用于唯一约束',object_ref JSON NOT NULL,
 is_deleted TINYINT(1) NOT NULL DEFAULT 0,ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 page_path VARCHAR(512) GENERATED ALWAYS AS (LEFT(path,512)) VIRTUAL COMMENT '工作区排序前缀，超长路径保留完整排序',
 run_path TINYINT GENERATED ALWAYS AS (path REGEXP '^runs/[^/]+/run_state[.]json$') VIRTUAL COMMENT '可浏览的运行状态文件',
 PRIMARY KEY(id),UNIQUE KEY uk_conversation_workspace_file(conversation_id,path_hash),KEY idx_conversation_workspace_page(conversation_id,is_deleted,page_path,id) COMMENT '工作区稳定游标',
 KEY ix_workspace_runs(conversation_id,is_deleted,run_path,page_path,id) COMMENT '按对话分页列出运行状态文件',
 KEY ix_archive_conversation_workspace_files(conversation_id,is_deleted,id) COMMENT '按对话与聚簇键分批归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='对话workspace文件浏览投影';

CREATE TABLE IF NOT EXISTS conversation_deletion_jobs (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',conversation_id CHAR(32) NOT NULL,state VARCHAR(16) NOT NULL DEFAULT 'queued' COMMENT 'queued/running/finalizing/done',
 table_name VARCHAR(64) DEFAULT NULL,last_pk BIGINT NOT NULL DEFAULT 0,error VARCHAR(1000) DEFAULT NULL,next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 lease_token CHAR(32) DEFAULT NULL,lease_until DATETIME(6) DEFAULT NULL,is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_conversation_deletion(conversation_id),KEY idx_conversation_deletion_due(state,is_deleted,next_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='长会话分批软删除任务';

CREATE TABLE IF NOT EXISTS sse_connections (
 pk_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',token CHAR(32) NOT NULL, namespace VARCHAR(160) NOT NULL,
 owner_id CHAR(32) NOT NULL, conversation_id CHAR(32) NOT NULL,
 quota_shard INT NOT NULL COMMENT '固定配额分片，不是实例编号',expires_at DATETIME(6) NOT NULL,is_deleted TINYINT(1) NOT NULL DEFAULT 0,ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(pk_id),UNIQUE KEY uk_sse_token(token),
 KEY ix_sse_expiry(expires_at), KEY ix_sse_scope(namespace,quota_shard,expires_at),
 KEY ix_sse_owner(namespace,owner_id,expires_at), KEY ix_sse_conversation(namespace,conversation_id,expires_at),
 KEY ix_sse_active_scope(namespace,is_deleted,quota_shard,expires_at,pk_id) COMMENT '有界分片过期回收',
 KEY ix_sse_active_owner(namespace,is_deleted,owner_id,expires_at,pk_id) COMMENT '有界账号过期回收',
 KEY ix_sse_active_conversation(namespace,is_deleted,conversation_id,expires_at,pk_id) COMMENT '有界会话过期回收'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS sse_quota_usage (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',namespace VARCHAR(160) NOT NULL,scope_type VARCHAR(16) NOT NULL COMMENT 'shard/owner/conversation',
 scope_key VARCHAR(192) NOT NULL,active_count BIGINT NOT NULL DEFAULT 0,is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_sse_quota_scope(namespace,scope_type,scope_key),KEY idx_sse_quota_mtime(mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='SSE分片及账号/对话连接计数投影';

CREATE TABLE IF NOT EXISTS queue_admission_usage (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义主键',
 category VARCHAR(16) NOT NULL COMMENT 'dialogue/generation/editing/discovery',owner_id CHAR(32) NOT NULL DEFAULT '' COMMENT '账号或#00至#15分类桶',active_count BIGINT NOT NULL DEFAULT 0 COMMENT '事务触发器维护的活动任务数',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '审计软删除标记，计数行保留复用',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
 PRIMARY KEY(id),UNIQUE KEY uk_queue_admission_scope(category,owner_id),
 audit_category VARCHAR(16) GENERATED ALWAYS AS (IF(category IN ('dialogue','generation','image_generation','editing','discovery'),category,'invalid')) STORED COMMENT '已知类别或非法类别审计分组',
 KEY idx_queue_admission_audit(audit_category,active_count,category,owner_id),
 KEY idx_queue_admission_nonzero(active_count,category,owner_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='队列准入计数派生投影';

INSERT IGNORE INTO queue_admission_usage(category,owner_id) VALUES ('dialogue','#00'),('dialogue','#01'),('dialogue','#02'),('dialogue','#03'),('dialogue','#04'),('dialogue','#05'),('dialogue','#06'),('dialogue','#07'),('dialogue','#08'),('dialogue','#09'),('dialogue','#10'),('dialogue','#11'),('dialogue','#12'),('dialogue','#13'),('dialogue','#14'),('dialogue','#15'),
('generation','#00'),('generation','#01'),('generation','#02'),('generation','#03'),('generation','#04'),('generation','#05'),('generation','#06'),('generation','#07'),('generation','#08'),('generation','#09'),('generation','#10'),('generation','#11'),('generation','#12'),('generation','#13'),('generation','#14'),('generation','#15'),
('image_generation','#00'),('image_generation','#01'),('image_generation','#02'),('image_generation','#03'),('image_generation','#04'),('image_generation','#05'),('image_generation','#06'),('image_generation','#07'),('image_generation','#08'),('image_generation','#09'),('image_generation','#10'),('image_generation','#11'),('image_generation','#12'),('image_generation','#13'),('image_generation','#14'),('image_generation','#15'),
('editing','#00'),('editing','#01'),('editing','#02'),('editing','#03'),('editing','#04'),('editing','#05'),('editing','#06'),('editing','#07'),('editing','#08'),('editing','#09'),('editing','#10'),('editing','#11'),('editing','#12'),('editing','#13'),('editing','#14'),('editing','#15'),
('discovery','#00'),('discovery','#01'),('discovery','#02'),('discovery','#03'),('discovery','#04'),('discovery','#05'),('discovery','#06'),('discovery','#07'),('discovery','#08'),('discovery','#09'),('discovery','#10'),('discovery','#11'),('discovery','#12'),('discovery','#13'),('discovery','#14'),('discovery','#15');

CREATE TABLE IF NOT EXISTS admission_audit_control (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 scope_key VARCHAR(16) NOT NULL COMMENT '唯一 global 调度权威',
 category VARCHAR(16) DEFAULT NULL COMMENT '当前核查类别，含 invalid',
 lease_token CHAR(32) DEFAULT NULL COMMENT '每次领取随机身份',
 lease_until DATETIME(6) DEFAULT NULL COMMENT '结果提交截止',
 next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '跨类别最早执行时间',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '调度权威归档标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '更新时间',
 PRIMARY KEY(id), UNIQUE KEY uk_admission_audit_control(scope_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='仅准入诊断调度，不控制业务准入';
INSERT IGNORE INTO admission_audit_control(scope_key) VALUES('global');

CREATE TABLE IF NOT EXISTS admission_audit_results (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 category VARCHAR(16) NOT NULL COMMENT '五类业务和 invalid 诊断分组',
 status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/running/ok/drift/incomplete',
 next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '该类别下次核查时间',
 last_started_at DATETIME(6) DEFAULT NULL COMMENT '最近开始时间',
 last_checked_at DATETIME(6) DEFAULT NULL COMMENT '最近核查结束时间',
 last_success_at DATETIME(6) DEFAULT NULL COMMENT '最近完整一致时间',
 failure_count INT NOT NULL DEFAULT 0 COMMENT '连续失败次数，最多一百万',
 report JSON DEFAULT NULL COMMENT '有界原因和数字，最多十条差异样本',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '诊断行归档标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '更新时间',
 PRIMARY KEY(id), UNIQUE KEY uk_admission_audit_category(category),
 KEY idx_admission_audit_due(is_deleted,next_at,id) COMMENT '固定六类按到期时间领取'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='准入只读核查结果，绝不自动改业务计数';
INSERT IGNORE INTO admission_audit_results(category) VALUES('dialogue'),('generation'),('image_generation'),('editing'),('discovery'),('invalid');

CREATE TABLE IF NOT EXISTS database_maintenance (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',scope_key VARCHAR(32) NOT NULL COMMENT '维护作用域',state VARCHAR(16) NOT NULL DEFAULT 'open' COMMENT 'open/blocked',
 lease_token CHAR(32) DEFAULT NULL COMMENT '维护租约',expires_at DATETIME(6) DEFAULT NULL COMMENT '维护租约截止',is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id),UNIQUE KEY uk_database_maintenance_scope(scope_key),KEY ix_database_maintenance_expiry(state,expires_at,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='跨主机数据库停写维护屏障';
INSERT IGNORE INTO database_maintenance(scope_key) VALUES('global');

CREATE TABLE IF NOT EXISTS runtime_protocol_state (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 protocol VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '部署协议标识',
 state VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'migrating/ready',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0,
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 PRIMARY KEY(id), UNIQUE KEY uk_runtime_protocol(protocol)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='离线迁移完成屏障，阻止不完整协议启动';
INSERT IGNORE INTO runtime_protocol_state(protocol,state) VALUES('v4','ready');

CREATE TRIGGER IF NOT EXISTS queue_usage_turns_insert AFTER INSERT ON turns FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT 'dialogue' category,NEW.admission_bucket owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval','interaction')) delta UNION ALL SELECT 'dialogue',NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval','interaction'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id DESC
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_turns_update AFTER UPDATE ON turns FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT 'dialogue' category,OLD.admission_bucket owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval','interaction')) delta UNION ALL SELECT 'dialogue',OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval','interaction')) UNION ALL SELECT 'dialogue',NEW.admission_bucket,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval','interaction')) UNION ALL SELECT 'dialogue',NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running') AND NEW.source IN ('user','studio','copy','approval','interaction'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id DESC
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_turns_delete AFTER DELETE ON turns FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT 'dialogue' category,OLD.admission_bucket owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval','interaction')) delta UNION ALL SELECT 'dialogue',OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running') AND OLD.source IN ('user','studio','copy','approval','interaction'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id DESC
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_media_jobs_insert AFTER INSERT ON media_jobs FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT NEW.admission_category category,NEW.admission_bucket owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running')) delta UNION ALL SELECT NEW.admission_category,NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id DESC
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_media_jobs_update AFTER UPDATE ON media_jobs FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT OLD.admission_category category,OLD.admission_bucket owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running')) delta UNION ALL SELECT OLD.admission_category,OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running')) UNION ALL SELECT NEW.admission_category,NEW.admission_bucket,(NEW.is_deleted=0 AND NEW.status IN ('queued','running')) UNION ALL SELECT NEW.admission_category,NEW.owner_id,(NEW.is_deleted=0 AND NEW.status IN ('queued','running'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id DESC
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS queue_usage_media_jobs_delete AFTER DELETE ON media_jobs FOR EACH ROW
INSERT INTO queue_admission_usage(category,owner_id,active_count)
SELECT category,owner_id,SUM(delta) FROM (SELECT OLD.admission_category category,OLD.admission_bucket owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running')) delta UNION ALL SELECT OLD.admission_category,OLD.owner_id,-(OLD.is_deleted=0 AND OLD.status IN ('queued','running'))) changeset GROUP BY category,owner_id HAVING SUM(delta)<>0 ORDER BY category,owner_id DESC
ON DUPLICATE KEY UPDATE active_count=active_count+VALUES(active_count);

CREATE TRIGGER IF NOT EXISTS conversation_activity_turns_insert AFTER INSERT ON turns FOR EACH ROW
INSERT INTO conversation_activity_state(conversation_id,queued_turns,running_turns)
VALUES(NEW.conversation_id,(NEW.is_deleted=0 AND NEW.status='queued'),(NEW.is_deleted=0 AND NEW.status='running'))
ON DUPLICATE KEY UPDATE queued_turns=queued_turns+VALUES(queued_turns),running_turns=running_turns+VALUES(running_turns);

CREATE TRIGGER IF NOT EXISTS conversation_activity_turns_update AFTER UPDATE ON turns FOR EACH ROW
INSERT INTO conversation_activity_state(conversation_id,queued_turns,running_turns)
VALUES(NEW.conversation_id,(NEW.is_deleted=0 AND NEW.status='queued')-(OLD.is_deleted=0 AND OLD.status='queued'),(NEW.is_deleted=0 AND NEW.status='running')-(OLD.is_deleted=0 AND OLD.status='running'))
ON DUPLICATE KEY UPDATE queued_turns=queued_turns+VALUES(queued_turns),running_turns=running_turns+VALUES(running_turns);

CREATE TRIGGER IF NOT EXISTS conversation_activity_turns_delete AFTER DELETE ON turns FOR EACH ROW
INSERT INTO conversation_activity_state(conversation_id,queued_turns,running_turns)
VALUES(OLD.conversation_id,-(OLD.is_deleted=0 AND OLD.status='queued'),-(OLD.is_deleted=0 AND OLD.status='running'))
ON DUPLICATE KEY UPDATE queued_turns=queued_turns+VALUES(queued_turns),running_turns=running_turns+VALUES(running_turns);

CREATE TRIGGER IF NOT EXISTS conversation_activity_media_insert AFTER INSERT ON media_jobs FOR EACH ROW
INSERT INTO conversation_activity_state(conversation_id,queued_media,running_media)
VALUES(NEW.conversation_id,(NEW.is_deleted=0 AND NEW.status='queued'),(NEW.is_deleted=0 AND NEW.status='running'))
ON DUPLICATE KEY UPDATE queued_media=queued_media+VALUES(queued_media),running_media=running_media+VALUES(running_media);

CREATE TRIGGER IF NOT EXISTS conversation_activity_media_update AFTER UPDATE ON media_jobs FOR EACH ROW
INSERT INTO conversation_activity_state(conversation_id,queued_media,running_media)
VALUES(NEW.conversation_id,(NEW.is_deleted=0 AND NEW.status='queued')-(OLD.is_deleted=0 AND OLD.status='queued'),(NEW.is_deleted=0 AND NEW.status='running')-(OLD.is_deleted=0 AND OLD.status='running'))
ON DUPLICATE KEY UPDATE queued_media=queued_media+VALUES(queued_media),running_media=running_media+VALUES(running_media);

CREATE TRIGGER IF NOT EXISTS conversation_activity_media_delete AFTER DELETE ON media_jobs FOR EACH ROW
INSERT INTO conversation_activity_state(conversation_id,queued_media,running_media)
VALUES(OLD.conversation_id,-(OLD.is_deleted=0 AND OLD.status='queued'),-(OLD.is_deleted=0 AND OLD.status='running'))
ON DUPLICATE KEY UPDATE queued_media=queued_media+VALUES(queued_media),running_media=running_media+VALUES(running_media);

CREATE TABLE IF NOT EXISTS video_analysis_tasks (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 task_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '稳定解析任务身份',
 conversation_id CHAR(32) NOT NULL COMMENT '原授权会话',
 owner_id CHAR(32) NOT NULL COMMENT '原授权账号',
 revision SMALLINT NOT NULL DEFAULT 0 COMMENT '当前操作修订；状态仍以原媒体任务为准',
 current_job_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '当前原媒体操作',
 source JSON NOT NULL COMMENT '创建时冻结的附件或候选记录引用',
 observed_source JSON DEFAULT NULL COMMENT '首次实际观察的视频对象与准确窗口；精查不能换源',
 effective_settings JSON NOT NULL COMMENT '创建时冻结的模型与提示词版本',
 artifact_revision SMALLINT NOT NULL DEFAULT 0 COMMENT '最后成功解析的操作修订',
 artifact_ref JSON DEFAULT NULL COMMENT '不可变完整解析正文',
 reserved_calls SMALLINT NOT NULL DEFAULT 0 COMMENT '累计预留模型调用；失败不退还',
 model_budget SMALLINT NOT NULL COMMENT '创建时冻结的总模型调用预算',
 revision_limit SMALLINT NOT NULL COMMENT '创建时冻结的修订上限',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后更新时间',
 PRIMARY KEY(id), UNIQUE KEY uk_video_analysis_task(task_id) COMMENT '解析任务业务身份',
 KEY idx_video_analysis_conversation(conversation_id,is_deleted,id) COMMENT '按对话分页归档解析任务',
 KEY idx_video_analysis_quota(conversation_id,id) COMMENT '包含历史任务的对话累计配额'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视频解析身份与准确版本，不替代媒体状态机';

CREATE TABLE IF NOT EXISTS video_analysis_operations (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 task_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原解析任务身份',
 revision SMALLINT NOT NULL COMMENT '准确任务修订',
 conversation_id CHAR(32) NOT NULL COMMENT '授权对话',
 job_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '唯一原媒体任务；租约状态在媒体表',
 action VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'create/query/refine',
 artifact_ref JSON DEFAULT NULL COMMENT '本次操作绑定的完整解析；追问不覆盖原分析',
 result_ref JSON DEFAULT NULL COMMENT '不可变解析或追问结果',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后更新时间',
 PRIMARY KEY(id), UNIQUE KEY uk_video_analysis_operation(task_id,revision) COMMENT '同任务同修订仅一次操作',
 UNIQUE KEY uk_video_analysis_job(job_id) COMMENT '准确媒体任务对应唯一解析操作',
 KEY idx_video_analysis_operation_conversation(conversation_id,is_deleted,id) COMMENT '按对话分页归档解析操作'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='解析修订到原媒体任务及不可变结果的映射';

CREATE TABLE IF NOT EXISTS director_context_state (
 id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
 conversation_id CHAR(32) NOT NULL COMMENT '原对话权限与生命周期边界',
 writer_task_id CHAR(32) DEFAULT NULL COMMENT '显式当前编剧任务；立项后清空，不推测最近任务',
 is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '随对话软删除',
 ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '首次设置时间',
 mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最近切换时间',
 PRIMARY KEY(id), UNIQUE KEY uk_director_context_conversation(conversation_id) COMMENT '每会话至多一条上下文指针'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导演显式任务关注指针，不承载任务状态或授权';

CREATE TABLE IF NOT EXISTS scriptwriter_tasks (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '编剧任务聚簇主键',
  task_id CHAR(32) NOT NULL COMMENT '不可变任务业务标识',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话；权限由原会话围栏验证',
  status VARCHAR(24) NOT NULL COMMENT 'working/input-required/completed/failed/unknown',
  revision INT NOT NULL DEFAULT 0 COMMENT '每个已受理操作递增，回复和修订须比较',
  artifact_version INT NOT NULL DEFAULT 0 COMMENT '已完成剧本版本',
  effective_settings JSON NOT NULL COMMENT '创建时冻结的角色模型与准确Profile版本元信息',
  content_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '最后完成稿件的准确内容摘要',
  confirmed_artifact_version INT NOT NULL DEFAULT 0 COMMENT '实际用户已确认的准确稿件版本',
  confirmed_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '实际确认稿件内容摘要',
  confirmation_gate_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '实际确认卡业务身份',
  session_ref JSON NULL COMMENT '最后成功步骤的不可变上下文对象引用',
  request_count INT NOT NULL DEFAULT 0 COMMENT '累计预留步骤数，不因失败退款',
  reserved_tokens BIGINT NOT NULL DEFAULT 0 COMMENT '累计输入字节加输出token保守预留',
  reserved_seconds INT NOT NULL DEFAULT 0 COMMENT '累计步骤总墙钟预留，等待用户不计入',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '业务归档标记，不删除历史剧本',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '任务创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_scriptwriter_task(task_id) COMMENT '准确任务定位',
  KEY idx_scriptwriter_conversation(conversation_id,is_deleted,id) COMMENT '有界会话任务列表及清理'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='DSH编剧任务权威；不独立调度';

CREATE TABLE IF NOT EXISTS scriptwriter_operations (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '操作聚簇主键',
  task_id CHAR(32) NOT NULL COMMENT '所属任务不可变身份',
  revision INT NOT NULL COMMENT '本次操作占用的任务修订',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话，用于有界归档',
  input_id CHAR(32) NOT NULL COMMENT '实际消费的导演输入身份',
  lease_token CHAR(32) NOT NULL COMMENT '原导演执行围栏',
  call_key CHAR(64) NOT NULL COMMENT '本输入操作参数幂等摘要',
  artifact_version INT NULL COMMENT '本操作产生的新稿版本，无新稿为NULL',
  action VARCHAR(12) NOT NULL COMMENT 'create/reply/revise/edit/to_video',
  state VARCHAR(24) NOT NULL COMMENT 'reserved/started/completed/failed/unknown',
  side_effect_state VARCHAR(16) NOT NULL DEFAULT 'none' COMMENT '模型结果事实none/unknown/completed，与业务处理状态分离',
  model_request_id CHAR(32) NULL COMMENT '共享导演模型账本原身份',
  input_ref JSON NOT NULL COMMENT '有界不可变模型输入引用',
  response_ref JSON NULL COMMENT '原模型可见响应检查点引用，解析恢复禁止重发模型',
  result_ref JSON NULL COMMENT '有界不可变会话结果引用，迟到结果只记原操作',
  error_code VARCHAR(80) NULL COMMENT '有界机器错误码，无用户正文',
  failure JSON NULL COMMENT '有界脱敏错误结构与阶段，重复读取不得丢失原因及副作用事实',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '业务归档标记，原请求保留',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '受理时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后回执时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_scriptwriter_operation(input_id,call_key) COMMENT '重复工具调用仅受理一次',
  UNIQUE KEY uk_scriptwriter_revision(task_id,revision) COMMENT '准确版本读取及CAS定位',
  UNIQUE KEY uk_scriptwriter_artifact(task_id,artifact_version) COMMENT '准确不可变稿件版本，澄清操作不占版本',
  KEY idx_scriptwriter_operation_conversation(conversation_id,is_deleted,id) COMMENT '有界会话归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='编剧操作原身份与结果，禁止未知自动重放';

CREATE TABLE IF NOT EXISTS storyboard_tasks (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '分镜任务聚簇主键',
  task_id CHAR(32) NOT NULL COMMENT '不可变任务业务标识',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话；权限由原会话围栏验证',
  status VARCHAR(24) NOT NULL COMMENT 'working/input-required/completed/failed/unknown',
  revision INT NOT NULL DEFAULT 0 COMMENT '每个已受理操作递增，回复和修订须比较',
  artifact_version INT NOT NULL DEFAULT 0 COMMENT '已完成方案版本',
  session_ref JSON NULL COMMENT '最后成功步骤的不可变上下文对象引用',
  effective_settings JSON NULL COMMENT '创建时冻结的模型与提示词快照；历史无请求证据不得猜测',
  request_count INT NOT NULL DEFAULT 0 COMMENT '累计预留步骤数，不因失败退款',
  reserved_tokens BIGINT NOT NULL DEFAULT 0 COMMENT '累计输入字节加输出token保守预留',
  reserved_seconds INT NOT NULL DEFAULT 0 COMMENT '累计步骤总墙钟预留，等待用户不计入',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '业务归档标记，不删除历史方案',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '任务创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后修改时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_storyboard_task(task_id) COMMENT '准确任务定位',
  KEY idx_storyboard_conversation(conversation_id,is_deleted,id) COMMENT '有界会话任务列表及清理'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='DSH分镜任务权威；不独立调度';

CREATE TABLE IF NOT EXISTS storyboard_operations (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '操作聚簇主键',
  task_id CHAR(32) NOT NULL COMMENT '所属任务不可变身份',
  revision INT NOT NULL COMMENT '本次操作占用的任务修订',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话，用于有界归档',
  input_id CHAR(32) NOT NULL COMMENT '实际消费的导演输入身份',
  lease_token CHAR(32) NOT NULL COMMENT '原导演执行围栏',
  call_key CHAR(64) NOT NULL COMMENT '本输入操作参数幂等摘要',
  action VARCHAR(12) NOT NULL COMMENT 'create/reply/revise',
  state VARCHAR(24) NOT NULL COMMENT 'reserved/started/completed/failed/unknown',
  side_effect_state VARCHAR(16) NOT NULL DEFAULT 'none' COMMENT '模型结果事实none/unknown/completed，与业务处理状态分离',
  model_request_id CHAR(32) NULL COMMENT '共享导演模型账本原身份',
  input_ref JSON NOT NULL COMMENT '有界不可变模型输入引用',
  response_ref JSON NULL COMMENT '原模型可见响应检查点引用，解析恢复禁止重发模型',
  result_ref JSON NULL COMMENT '有界不可变会话结果引用，迟到结果只记原操作',
  error_code VARCHAR(80) NULL COMMENT '有界机器错误码，无用户正文',
  failure JSON NULL COMMENT '有界脱敏错误结构与阶段，重复读取不得丢失原因及副作用事实',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '业务归档标记，原请求保留',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '受理时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '最后回执时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_storyboard_operation(input_id,call_key) COMMENT '重复工具调用仅受理一次',
  UNIQUE KEY uk_storyboard_revision(task_id,revision) COMMENT '准确版本读取及CAS定位',
  KEY idx_storyboard_operation_conversation(conversation_id,is_deleted,id) COMMENT '有界会话归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='分镜操作原身份与结果，禁止未知自动重放';

CREATE TABLE IF NOT EXISTS research_selection_groups (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  group_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原搜索任务与媒体类型确定的组身份',
  conversation_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '所属对话权限边界',
  discovery_job_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '产生候选的原媒体任务',
  discovery_turn_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原任务输入轮次',
  modality VARCHAR(8) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'image或video独立选择组',
  purpose VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' COMMENT '原请求明确图片用途，不从名称推测',
  state VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'pending' COMMENT 'available/pending/selected/skipped/replaced',
  confirmation_gate_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '实际确认或跳过的卡片',
  confirmation_revision INT NULL COMMENT '实际点击卡片版本',
  replaced_by CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL COMMENT '原卡片授权刷新后的新组',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '对话归档软删除',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '首次发现时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '选择状态更新时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_research_group(group_id) COMMENT '不可变原搜索组身份',
  UNIQUE KEY uk_research_job_modality(discovery_job_id,modality) COMMENT '原任务每媒体类型最多一组',
  KEY idx_research_group_page(conversation_id,is_deleted,id) COMMENT '有界累积组预算及软删除',
  KEY idx_research_group_pending(conversation_id,state,is_deleted,id) COMMENT '创建方案待确认探测',
  KEY idx_research_group_purpose(conversation_id,purpose,state,is_deleted,id) COMMENT '准确用途已确认角色探测'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='准确搜索组与实际用户决定，不授权付费生成';

CREATE TABLE IF NOT EXISTS research_selection_candidates (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  conversation_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '所属对话权限边界',
  group_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '准确原搜索组',
  ref_token VARCHAR(160) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '真实research_img或research_ref引用',
  selected TINYINT(1) NOT NULL DEFAULT 0 COMMENT '该组实际点击选中，不等同生成审批',
  usable TINYINT(1) NOT NULL DEFAULT 1 COMMENT '当前待选或准确已选引用，历史不参与在线匹配',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '对话归档软删除',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '候选首次归组时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '选择更新时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_research_candidate(group_id,ref_token) COMMENT '组内真实候选不可重复',
  KEY idx_research_candidate_token(conversation_id,ref_token,usable,is_deleted,id) COMMENT '批量准确引用授权',
  KEY idx_research_candidate_group(conversation_id,group_id,is_deleted,id) COMMENT '有界组内选择更新',
  KEY idx_research_candidate_page(conversation_id,is_deleted,id) COMMENT '对话分批软删除'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='有界搜索候选明细及准确选择事实';

INSERT IGNORE INTO runtime_protocol_state(protocol,state) VALUES('research_selection_v1','ready');
INSERT IGNORE INTO runtime_protocol_state(protocol,state) VALUES('reference_dispatch_v1','ready');
INSERT IGNORE INTO runtime_protocol_state(protocol,state) VALUES('catalog_selection_v1','ready');

CREATE TABLE IF NOT EXISTS design_review_states (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '审看投影自增主键',
  conversation_id CHAR(32) NOT NULL COMMENT '所属对话',
  run_id VARCHAR(80) NOT NULL COMMENT '所属方案',
  target_id VARCHAR(100) COLLATE utf8mb4_bin NOT NULL COMMENT '设计图编号；与方案 JSON 一致区分大小写',
  base_hash CHAR(64) NOT NULL COMMENT '设计输入与产物内容摘要，不含发布任务身份',
  content_hash CHAR(64) NOT NULL COMMENT '准确设计输入与选中产物摘要',
  object_ref JSON NULL COMMENT '已归档不可变图片引用；缺失时不可确认',
  media_type VARCHAR(32) NULL COMMENT '原归档图片媒体类型',
  source_job_id CHAR(32) NULL COMMENT '发布本版图片的原媒体任务；历史转换不猜测',
  state VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/confirmed/skipped',
  confirmation_gate_id CHAR(32) NULL COMMENT '实际用户确认或跳过的卡片',
  confirmation_revision INT NULL COMMENT '准确卡片版本',
  confirmation_turn_id CHAR(32) NULL COMMENT '实际自然语言确认的原用户输入；不能由模型写入',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '移除设计或会话归档',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '首次登记时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '投影更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_design_review (conversation_id,run_id,target_id) COMMENT '当前方案设计图唯一投影',
  KEY idx_design_review_pending (conversation_id,run_id,state,is_deleted,id) COMMENT '待审看有界读取',
  KEY idx_design_review_run (conversation_id,run_id,is_deleted,id) COMMENT '单方案有界同步',
  KEY idx_design_review_page (conversation_id,is_deleted,id) COMMENT '会话有界归档'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='已发布设计图的准确版本用户审看状态';

INSERT IGNORE INTO runtime_protocol_state(protocol,state) VALUES('design_review_v1','ready');
