CREATE TABLE IF NOT EXISTS material_upload_history (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', history_key CHAR(32) NOT NULL COMMENT '上传历史业务标识',
  item_key CHAR(32) NOT NULL COMMENT '素材业务标识', actor_id CHAR(32) DEFAULT NULL COMMENT '操作账号', actor_name VARCHAR(64) NOT NULL COMMENT '操作人展示名',
  revision BIGINT NOT NULL COMMENT '素材库变更版本', action VARCHAR(16) NOT NULL COMMENT 'import/upload/update/delete', package_ref JSON NOT NULL COMMENT 'BOSS 不可变包引用',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_history_key (history_key), KEY idx_material_history_item (item_key,is_deleted,ctime,id),
  KEY idx_material_history_actor (actor_id,is_deleted,ctime,id), KEY idx_material_history_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材上传与版本变更历史';

CREATE TABLE IF NOT EXISTS material_upload_attempts (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', attempt_key CHAR(32) NOT NULL COMMENT '上传尝试业务标识',
  actor_id CHAR(32) NOT NULL COMMENT '上传账号', actor_name VARCHAR(64) NOT NULL COMMENT '上传人展示名', filename VARCHAR(255) NOT NULL COMMENT '原始文件名',
  size_bytes BIGINT NOT NULL DEFAULT 0 COMMENT '上传字节数', status VARCHAR(24) NOT NULL COMMENT 'validating/completed/failed', item_key CHAR(32) DEFAULT NULL COMMENT '成功写入的素材业务标识',
  error TEXT DEFAULT NULL COMMENT '用户可读校验错误', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_material_upload_attempt (attempt_key), KEY idx_material_upload_actor (actor_id,is_deleted,ctime,id),
  KEY idx_material_upload_actor_file (actor_id,is_deleted,filename,ctime,id), KEY idx_material_upload_filename (is_deleted,filename,ctime,id),
  KEY idx_material_upload_list (is_deleted,ctime,id), KEY idx_material_upload_status (status,is_deleted,ctime,id), KEY idx_material_upload_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材上传校验记录';

CREATE TABLE IF NOT EXISTS material_examples (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', kind VARCHAR(24) NOT NULL COMMENT '示例素材类型', title VARCHAR(120) NOT NULL COMMENT '示例标题',
  description TEXT NOT NULL COMMENT '示例说明', filename VARCHAR(120) NOT NULL COMMENT '下载文件名', object_ref JSON NOT NULL COMMENT 'BOSS 对象引用',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_example_kind (kind), KEY idx_material_example_list (is_deleted,id),KEY idx_material_example_kind_page(is_deleted,kind,id), KEY idx_material_example_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='可下载素材示例';

CREATE TABLE IF NOT EXISTS material_items (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', item_key CHAR(32) NOT NULL COMMENT '素材业务标识', kind VARCHAR(16) NOT NULL COMMENT 'blueprint/character/squad/shared',
  slug VARCHAR(100) NOT NULL COMMENT '素材包路径标识', entity_id VARCHAR(100) NOT NULL COMMENT '导演工具使用的实体标识', title VARCHAR(200) NOT NULL COMMENT '展示标题',
  description TEXT NOT NULL COMMENT '素材说明', tags JSON NOT NULL COMMENT '检索标签', readiness VARCHAR(32) NOT NULL COMMENT '素材就绪状态', metadata JSON NOT NULL COMMENT '当前版本结构化元信息',
  package_ref JSON NOT NULL COMMENT '当前版本 BOSS 不可变包引用', preview_ref JSON DEFAULT NULL COMMENT '小型预览对象引用', file_index JSON NOT NULL COMMENT '包内文件清单',
  file_count INT NOT NULL COMMENT '包内文件数', size_bytes BIGINT NOT NULL COMMENT '包展开字节数', owner_id CHAR(32) DEFAULT NULL COMMENT '首次上传账号',
  created_by_name VARCHAR(64) NOT NULL DEFAULT '系统迁入' COMMENT '首次上传人展示名', last_uploaded_by VARCHAR(64) NOT NULL DEFAULT '系统迁入' COMMENT '最近上传人展示名',
  revision BIGINT NOT NULL COMMENT '最后变更的素材库 revision', current_version INT NOT NULL DEFAULT 1 COMMENT '当前素材版本',
  search_document_count INT NOT NULL DEFAULT 0 COMMENT '当前 Milvus 搜索文档数', search_checksum CHAR(16) NOT NULL DEFAULT '0000000000000000' COMMENT '当前搜索文档异或摘要',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', deleted_at DATETIME(6) DEFAULT NULL COMMENT '首次逻辑删除时间',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_material_item_key (item_key), UNIQUE KEY uk_material_slug (kind,slug), UNIQUE KEY uk_material_entity (kind,entity_id),
  KEY idx_material_list (is_deleted,mtime,id), KEY idx_material_kind_list (is_deleted,kind,mtime,id), KEY idx_material_ready_list (is_deleted,readiness,mtime,id),
  KEY idx_material_kind_ready_list (is_deleted,kind,readiness,mtime,id), KEY idx_material_owner (owner_id,is_deleted,id), KEY idx_material_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材当前版本投影';

CREATE TABLE IF NOT EXISTS material_item_versions (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '素材内单调版本号',
  release_revision BIGINT NOT NULL COMMENT '发布该版本的素材库 revision', descriptor MEDIUMTEXT NOT NULL COMMENT '不可变完整描述 JSON', content_sha256 CHAR(64) DEFAULT NULL COMMENT 'BOSS 包 SHA256',
  size_bytes BIGINT NOT NULL DEFAULT 0 COMMENT '包展开字节数', uploader_id CHAR(32) DEFAULT NULL COMMENT '该版本上传账号', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记；普通素材删除不修改历史版本',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_material_item_version (item_id,item_version), KEY idx_material_version_release (release_revision,id), KEY idx_material_version_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材不可变版本明细';

CREATE TABLE IF NOT EXISTS material_item_files (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '精确素材版本',
  file_seq INT NOT NULL COMMENT '包内稳定顺序', path VARCHAR(4096) NOT NULL COMMENT '包内相对路径', size_bytes BIGINT NOT NULL COMMENT '文件字节数',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_item_file (item_id,item_version,file_seq), KEY idx_material_file_page (item_id,item_version,is_deleted,file_seq,id),
  KEY idx_material_file_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材版本包内文件分页明细';

CREATE TABLE IF NOT EXISTS material_release_state (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', scope_key VARCHAR(64) NOT NULL COMMENT '状态作用域，当前固定 global',
  current_revision BIGINT NOT NULL DEFAULT 0 COMMENT '最新已提交变更 revision', item_count BIGINT NOT NULL DEFAULT 0 COMMENT '当前可发现素材数',
  search_document_count BIGINT NOT NULL DEFAULT 0 COMMENT '当前可发现搜索文档数', search_checksum CHAR(16) NOT NULL DEFAULT '0000000000000000' COMMENT '当前搜索文档异或摘要',
  kind_counts JSON NOT NULL COMMENT '按素材 kind 的当前数量', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_material_release_scope (scope_key,is_deleted), KEY idx_material_release_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材库当前 revision 与校验摘要';
INSERT IGNORE INTO material_release_state(scope_key,kind_counts) VALUES('global',JSON_OBJECT());

CREATE TABLE IF NOT EXISTS material_release_changes (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键及增量游标', revision BIGINT NOT NULL COMMENT '素材库变更 revision', change_seq INT NOT NULL COMMENT '同 revision 内顺序',
  item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '该变更指向的精确素材版本', action VARCHAR(16) NOT NULL COMMENT 'upsert/delete',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_release_change (revision,change_seq), KEY idx_material_change_item (item_id,item_version,is_deleted,id),
  KEY idx_material_change_cursor (is_deleted,id), KEY idx_material_change_revision (revision,id), KEY idx_material_change_mtime (mtime,id),
  KEY idx_material_change_snapshot(item_id,is_deleted,revision,change_seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='Milvus 与本机缓存消费的素材增量日志';

CREATE TABLE IF NOT EXISTS material_search_documents (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', doc_key VARCHAR(255) NOT NULL COMMENT 'entity_type:entity_id，全局稳定搜索键',
  item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '当前搜索文档对应版本', entity_type VARCHAR(32) NOT NULL COMMENT 'blueprint/character/style/editing_preset',
  entity_id VARCHAR(128) NOT NULL COMMENT '导演工具实体标识', doc_hash CHAR(64) NOT NULL COMMENT 'Milvus 文档内容 SHA256',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否从当前检索隐藏', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_search_doc_key (doc_key), KEY idx_material_search_item (item_id,is_deleted,id),
  KEY idx_material_search_active_page (is_deleted,id),
  KEY idx_material_search_entity (entity_type,entity_id,is_deleted), KEY idx_material_search_entity_page(entity_type,is_deleted,id), KEY idx_material_search_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='当前 Milvus 文档关系投影';

CREATE TABLE IF NOT EXISTS material_search_index_state (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', scope_key VARCHAR(32) NOT NULL COMMENT '索引作用域，当前固定 global',
  alias_name VARCHAR(160) NOT NULL COMMENT '业务查询使用的 Milvus alias', active_collection VARCHAR(160) DEFAULT NULL COMMENT 'alias 当前指向 collection',
  schema_version INT NOT NULL DEFAULT 0 COMMENT '索引结构版本', analyzer_version VARCHAR(64) NOT NULL DEFAULT '' COMMENT '中文分词配置版本',
  base_revision BIGINT NOT NULL DEFAULT 0 COMMENT '最近全量基准 revision', applied_revision BIGINT NOT NULL DEFAULT 0 COMMENT '已应用增量 revision',
  applied_change_id BIGINT NOT NULL DEFAULT 0 COMMENT '已消费 material_release_changes.id', base_change_id BIGINT NOT NULL DEFAULT 0 COMMENT '最近基准对应 change id',
  document_count BIGINT NOT NULL DEFAULT 0 COMMENT '已验证 Milvus 文档数', checksum CHAR(16) NOT NULL DEFAULT '0000000000000000' COMMENT '已验证文档异或摘要',
  changes_since_rebuild BIGINT NOT NULL DEFAULT 0 COMMENT '基准后应用变更数', deletes_since_rebuild BIGINT NOT NULL DEFAULT 0 COMMENT '基准后删除变更数',
  state VARCHAR(24) NOT NULL DEFAULT 'empty' COMMENT 'empty/building/ready/error', rebuild_requested TINYINT(1) NOT NULL DEFAULT 0 COMMENT '一致性核对要求重建',
  lease_token CHAR(32) DEFAULT NULL COMMENT '临时租约 token，不是实例编号', lease_until DATETIME(6) DEFAULT NULL COMMENT 'Indexer 领导租约截止时间',
  last_reconcile_at DATETIME(6) DEFAULT NULL COMMENT '最近一致性核对时间', last_usage_reconcile_at DATETIME(6) DEFAULT NULL COMMENT '最近完成整轮引用计数核对时间',
  usage_reconcile_cursor BIGINT NOT NULL DEFAULT 0 COMMENT '引用计数有界核对的material_version_usage.id游标',
  last_full_rebuild_at DATETIME(6) DEFAULT NULL COMMENT '最近全量基准完成时间',
  ready_at DATETIME(6) DEFAULT NULL COMMENT '最近进入 ready 的时间', error VARCHAR(1000) DEFAULT NULL COMMENT '最近索引错误摘要',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_search_scope (scope_key,is_deleted), KEY idx_material_search_lease (lease_until,id), KEY idx_material_search_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='Milvus 当前基准、水位和分布式租约';
INSERT IGNORE INTO material_search_index_state(scope_key,alias_name) VALUES('global','xiaobai_materials_current');

-- Recovery also uses abandoned and unloaded state values, without a DDL migration.
CREATE TABLE IF NOT EXISTS material_search_index_builds (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', collection_name VARCHAR(160) NOT NULL COMMENT 'Milvus 物理 collection',
  schema_version INT NOT NULL COMMENT '索引结构版本', analyzer_version VARCHAR(64) NOT NULL COMMENT '中文分词配置版本', base_revision BIGINT NOT NULL COMMENT '基准 revision',
  encoder_ref JSON DEFAULT NULL COMMENT '随物理索引冻结的不可变共享编码器对象引用',
  applied_revision BIGINT NOT NULL DEFAULT 0 COMMENT '切换前追赶到的 revision', document_count BIGINT NOT NULL DEFAULT 0 COMMENT '验证文档数',
  checksum CHAR(16) NOT NULL DEFAULT '0000000000000000' COMMENT '验证摘要', state VARCHAR(24) NOT NULL COMMENT 'building/ready/retired/error',
  error VARCHAR(1000) DEFAULT NULL COMMENT '构建错误摘要', ready_at DATETIME(6) DEFAULT NULL COMMENT '完成时间', retired_at DATETIME(6) DEFAULT NULL COMMENT '退出 alias 时间',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_search_collection (collection_name), KEY idx_material_search_build_state (state,is_deleted,ready_at,id), KEY idx_material_build_retired (state,is_deleted,retired_at,id), KEY idx_material_search_build_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='Milvus 全量基准构建记录';

CREATE TABLE IF NOT EXISTS material_indexer_process_status (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', node VARCHAR(192) NOT NULL COMMENT '进程启动时生成的随机观察键，不参与业务分片',
  pid INT NOT NULL COMMENT '进程 PID', state VARCHAR(24) NOT NULL COMMENT 'starting/standby/leader/building/error/stopped',
  active_collection VARCHAR(160) DEFAULT NULL COMMENT '进程观察到的当前 collection', applied_revision BIGINT NOT NULL DEFAULT 0 COMMENT '进程观察到的索引 revision',
  lease_until DATETIME(6) DEFAULT NULL COMMENT '领导租约截止时间', error VARCHAR(1000) DEFAULT NULL COMMENT '最近错误摘要',
  heartbeat_at DATETIME(6) NOT NULL COMMENT '最近心跳时间', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_material_indexer_node (node), KEY idx_material_indexer_active (is_deleted,heartbeat_at,id),
  KEY idx_material_indexer_page(is_deleted,node,id),KEY idx_material_indexer_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='各 material-indexer 进程健康和租约状态';

CREATE TABLE IF NOT EXISTS material_field_values (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '精确素材版本',
  field_id VARCHAR(128) NOT NULL COMMENT '扩展字段标识', value_text MEDIUMTEXT DEFAULT NULL COMMENT '文本值', value_num DECIMAL(20,4) DEFAULT NULL COMMENT '数值',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  KEY idx_material_field_item (item_id,item_version,is_deleted,id), KEY idx_material_field_active (item_id,is_deleted,id), KEY idx_material_field_text (field_id,is_deleted,value_text(191),item_id), KEY idx_material_field_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材版本扩展字段明细';

CREATE TABLE IF NOT EXISTS material_version_usage (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '精确素材版本',
  active_count BIGINT NOT NULL DEFAULT 0 COMMENT '运行任务引用数', retained_count BIGINT NOT NULL DEFAULT 0 COMMENT '对话长期保留引用数',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_version_usage (item_id,item_version), KEY idx_material_usage_active (is_deleted,active_count,id,item_id,item_version), KEY idx_material_usage_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材版本引用计数投影';

CREATE TABLE IF NOT EXISTS conversation_material_refs (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL COMMENT '对话业务标识',
  item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '对话固定使用的精确版本', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_conversation_material_ref (conversation_id,item_id,item_version), KEY idx_conversation_material_current (conversation_id,is_deleted,item_id,id),
  KEY idx_conversation_material_item (item_id,item_version,is_deleted,id), KEY idx_conversation_material_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='对话长期固定素材版本';

CREATE TABLE IF NOT EXISTS material_reference_backfill_status (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', conversation_id CHAR(32) NOT NULL COMMENT '对话业务标识', catalog_revision BIGINT DEFAULT NULL COMMENT '旧会话记录的目录 revision',
  state VARCHAR(24) NOT NULL COMMENT 'complete/empty/error', matched_items INT NOT NULL DEFAULT 0 COMMENT '恢复的精确引用数', error VARCHAR(500) DEFAULT NULL COMMENT '恢复错误摘要',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_backfill_conversation (conversation_id,is_deleted), KEY idx_material_backfill_state (state,is_deleted,id), KEY idx_material_backfill_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='旧会话精确素材引用恢复结果';

CREATE TABLE IF NOT EXISTS material_task_refs (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', ref_type VARCHAR(16) NOT NULL COMMENT 'turn/media/approval', task_id CHAR(32) NOT NULL COMMENT '任务业务标识',
  conversation_id CHAR(32) NOT NULL COMMENT '父对话标识，避免清理时查询父表', item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT NOT NULL COMMENT '任务固定使用的精确版本',
  active TINYINT(1) NOT NULL DEFAULT 1 COMMENT '是否仍被运行任务使用', released_at DATETIME(6) DEFAULT NULL COMMENT '释放时间',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_task_ref (ref_type,task_id,item_id,item_version), KEY idx_material_task_active (active,item_id,item_version,is_deleted,id),
  KEY idx_material_task_item (item_id,item_version,active,is_deleted,id), KEY idx_material_task_conversation (conversation_id,active,is_deleted,id), KEY idx_material_task_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='运行任务自包含精确素材引用';

CREATE TABLE IF NOT EXISTS material_task_ref_history (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', legacy_ref_type VARCHAR(16) NOT NULL COMMENT '旧引用类型', legacy_task_id CHAR(32) NOT NULL COMMENT '旧任务标识',
  catalog_revision BIGINT NOT NULL COMMENT '旧整库 revision', legacy_created_at DATETIME(6) DEFAULT NULL COMMENT '旧引用创建时间', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '迁移时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), KEY idx_material_ref_history_task (legacy_ref_type,legacy_task_id,is_deleted,id), KEY idx_material_ref_history_revision (catalog_revision,is_deleted,id),
  KEY idx_material_ref_history_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='旧整库引用审计存档';

CREATE TABLE IF NOT EXISTS material_process_cache_status (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', node VARCHAR(192) NOT NULL COMMENT '服务进程观察键',
  service VARCHAR(24) NOT NULL COMMENT 'api/dsh-worker/media-worker', pid INT NOT NULL COMMENT '进程 PID', item_id BIGINT NOT NULL COMMENT 'material_items.id',
  item_version INT NOT NULL COMMENT '本机包版本', state VARCHAR(24) NOT NULL COMMENT 'absent/downloading/ready/error', last_access_at DATETIME(6) DEFAULT NULL COMMENT '最近读取时间',
  error VARCHAR(500) DEFAULT NULL COMMENT '最近下载错误摘要', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), UNIQUE KEY uk_material_process_cache (node,item_id,item_version), KEY idx_material_process_item (item_id,item_version,is_deleted,id), KEY idx_material_process_active (node,is_deleted,id), KEY idx_material_process_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='各进程按需素材包缓存状态';

CREATE TABLE IF NOT EXISTS material_revocations (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', item_id BIGINT NOT NULL COMMENT 'material_items.id', item_version INT DEFAULT NULL COMMENT '为空时撤销该素材全部版本',
  reason VARCHAR(500) NOT NULL COMMENT '强制下架原因', revoked_by CHAR(32) DEFAULT NULL COMMENT '操作账号', is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间', mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id), KEY idx_material_revoked_item (item_id,item_version,is_deleted,id), KEY idx_material_revocation_mtime (mtime,id),
  KEY idx_material_revocation_active (is_deleted,id), KEY idx_material_revocation_export (item_id,is_deleted,id,item_version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='版权安全隐私强制下架记录';

CREATE TABLE IF NOT EXISTS material_sync_status (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键', node VARCHAR(192) NOT NULL COMMENT '服务进程观察键', revision BIGINT NOT NULL DEFAULT 0 COMMENT '进程确认可用的 Milvus revision',
  service VARCHAR(24) NOT NULL COMMENT 'api/dsh-worker/media-worker', pid INT NOT NULL COMMENT '进程 PID',
  state VARCHAR(24) NOT NULL DEFAULT 'starting' COMMENT 'starting/ready/skipped/error/stopped', error VARCHAR(500) DEFAULT NULL COMMENT '最近检查错误摘要',
  checked_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '最近检查时间', synced_at DATETIME(6) DEFAULT NULL COMMENT '最近确认追平时间',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记', ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间', PRIMARY KEY (id),
  UNIQUE KEY uk_material_sync_node (node), KEY idx_material_sync_active (is_deleted,checked_at,id),KEY idx_material_sync_page(is_deleted,service,node,id), KEY idx_material_sync_mtime (mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='业务进程素材索引可见水位';
CREATE TABLE IF NOT EXISTS material_export_control (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  scope_key VARCHAR(32) NOT NULL COMMENT '固定 global，串行化有界准入和领取',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY(id), UNIQUE KEY uk_export_control(scope_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材导出队列控制锁，不保存可漂移计数';
INSERT IGNORE INTO material_export_control(scope_key) VALUES('global');

CREATE TABLE IF NOT EXISTS material_export_jobs (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键和稳定分页游标',
  job_key CHAR(32) NOT NULL COMMENT '对外导出任务标识',
  owner_id CHAR(32) NOT NULL COMMENT '提交及下载账号',
  request_key VARCHAR(80) NOT NULL COMMENT '账号内幂等请求标识',
  request_hash CHAR(64) NOT NULL COMMENT '规范化范围和素材标识摘要',
  scope VARCHAR(16) NOT NULL COMMENT 'all/selected',
  selection JSON NOT NULL COMMENT '指定导出的有界素材数字ID，全库为空数组',
  revision BIGINT NOT NULL COMMENT '受理时固定素材库版本',
  upper_item_id BIGINT NOT NULL COMMENT '受理时素材主键高水位，限制全库扫描',
  revocation_id BIGINT NOT NULL COMMENT '受理时撤销高水位，新增撤销使下载失效',
  status VARCHAR(16) NOT NULL DEFAULT 'queued' COMMENT 'queued/running/completed/failed/cancelled',
  phase VARCHAR(24) NOT NULL DEFAULT 'queued' COMMENT 'queued/packing/publishing/completed/failed/cancelled',
  active TINYINT GENERATED ALWAYS AS (IF(is_deleted=0 AND status IN ('queued','running'),1,0)) STORED COMMENT '权威活动索引，不独立维护计数',
  active_owner CHAR(32) GENERATED ALWAYS AS (IF(is_deleted=0 AND status IN ('queued','running'),owner_id,NULL)) STORED COMMENT '每账号一个未完成任务',
  cancel_requested TINYINT(1) NOT NULL DEFAULT 0 COMMENT '运行任务取消意图，清理后释放额度',
  total INT NOT NULL COMMENT '冻结素材总数',
  processed INT NOT NULL DEFAULT 0 COMMENT '已校验打包素材数',
  byte_count BIGINT NOT NULL DEFAULT 0 COMMENT '已读取原包字节',
  result_ref JSON DEFAULT NULL COMMENT '完成导出包的不可变对象引用',
  error JSON DEFAULT NULL COMMENT '公开code/message/phase/retryable/side_effect_state',
  lease CHAR(32) DEFAULT NULL COMMENT '执行租约fencing身份',
  lease_until DATETIME(6) DEFAULT NULL COMMENT '执行心跳截止',
  deadline_at DATETIME(6) DEFAULT NULL COMMENT '单次执行固定墙钟期限',
  started_at DATETIME(6) DEFAULT NULL COMMENT '首次领取时间',
  completed_at DATETIME(6) DEFAULT NULL COMMENT '终态时间',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY(id), UNIQUE KEY uk_export_job(job_key),
  UNIQUE KEY uk_export_request(owner_id,request_key), UNIQUE KEY uk_export_active_owner(active_owner),
  KEY idx_export_owner(owner_id,is_deleted,id), KEY idx_export_active(active,id),
  KEY idx_export_queue(status,is_deleted,id), KEY idx_export_lease(status,is_deleted,lease_until,id),
  KEY idx_export_mtime(mtime,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='素材异步导出权威任务及不可变版本范围';

CREATE TABLE IF NOT EXISTS material_export_transfers (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  job_key CHAR(32) NOT NULL COMMENT '唯一导出身份，也是独立对象命名空间',
  state VARCHAR(16) NOT NULL DEFAULT 'packing' COMMENT 'packing/queued/running/retry/failed/done',
  local_ref JSON DEFAULT NULL COMMENT 'BOSS 独立导出暂存副本，清理后仍保留审计引用',
  local_upload_id VARCHAR(1024) DEFAULT NULL COMMENT 'BOSS 暂存分片上传身份，失败只清理原上传',
  local_pending TINYINT(1) NOT NULL DEFAULT 0 COMMENT 'BOSS 暂存写入回执未确认，保留容量待对账',
  boss_ref JSON DEFAULT NULL COMMENT '首次远程副作用前固定的BOSS目标',
  verified TINYINT(1) NOT NULL DEFAULT 0 COMMENT '全量远程大小和SHA256校验已提交',
  discard TINYINT(1) NOT NULL DEFAULT 0 COMMENT '打包失败的独立临时对象，仅允许清理',
  attempts INT NOT NULL DEFAULT 0 COMMENT '当前上传或清理阶段尝试数',
  upload_id VARCHAR(1024) DEFAULT NULL COMMENT '最近一次BOSS multipart身份，重试先对账',
  next_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '持久退避或迟到写安全截止',
  lease CHAR(32) DEFAULT NULL COMMENT '独立传输fencing租约',
  lease_until DATETIME(6) DEFAULT NULL COMMENT '续租截止',
  deadline_at DATETIME(6) DEFAULT NULL COMMENT '当前尝试不可延长的总墙钟截止',
  error JSON DEFAULT NULL COMMENT '后台错误，不污染已完成导出状态',
  ready TINYINT GENERATED ALWAYS AS (IF(is_deleted=0 AND state IN ('queued','retry'),1,0)) STORED COMMENT '有界到期领取索引',
  retained TINYINT GENERATED ALWAYS AS (IF(is_deleted=0 AND state NOT IN ('packing','done'),1,0)) STORED COMMENT '未释放本地副本占位，含失败项',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除标记',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY(id), UNIQUE KEY uk_export_transfer_job(job_key),
  KEY idx_export_transfer_ready(ready,next_at,id),
  KEY idx_export_transfer_retained(retained,id),
  KEY idx_export_transfer_state(state,is_deleted,id),
  KEY idx_export_transfer_lease(state,is_deleted,lease_until,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导出完成后的BOSS交付与本地清理权威账本';

CREATE TABLE IF NOT EXISTS material_embedding_budget (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  scope_key VARCHAR(16) NOT NULL COMMENT '集群全局额度，不按模型重置',
  charged BIGINT NOT NULL DEFAULT 0 COMMENT '已预留的累计输入数，包含未知请求',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除，不得重置额度',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_embedding_budget_scope (scope_key) COMMENT '每集群唯一总账'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='远程向量累计输入额度';

CREATE TABLE IF NOT EXISTS material_embedding_inputs (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  input_hash CHAR(64) NOT NULL COMMENT '供应商模型版本、用途及输入摘要',
  profile_hash CHAR(64) NOT NULL COMMENT '冻结的端点、模型与维度摘要',
  purpose VARCHAR(12) NOT NULL COMMENT 'query 或 document',
  request_id CHAR(32) NOT NULL COMMENT '一次远端 POST 原请求标识',
  item_position INT NOT NULL COMMENT '供应商批次输入位置，从零开始',
  provider_id VARCHAR(160) DEFAULT NULL COMMENT '供应商回执标识，若有',
  state VARCHAR(24) NOT NULL COMMENT 'unknown 或 completed，完成可伴有解析错误',
  http_status INT DEFAULT NULL COMMENT '原始 HTTP 状态',
  error_code VARCHAR(64) DEFAULT NULL COMMENT '传输、响应或结果校验错误阶段',
  vector_bytes VARBINARY(12288) DEFAULT NULL COMMENT '已验证的单位向量，小端 float32',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '逻辑删除，不允许按原身份重发',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '修改时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_embedding_input_hash (input_hash) COMMENT '跨实例和跨基线输入幂等',
  UNIQUE KEY uk_embedding_request_position (request_id,item_position) COMMENT '按原请求批量对账'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='可选向量输入及原请求回执';
