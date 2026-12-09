CREATE TABLE IF NOT EXISTS material_state (
  id TINYINT PRIMARY KEY, revision BIGINT NOT NULL DEFAULT 0
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS material_upload_history (
 id CHAR(32) PRIMARY KEY, item_id CHAR(32) NOT NULL, actor_id CHAR(32), actor_name VARCHAR(64) NOT NULL,
 revision BIGINT NOT NULL, action VARCHAR(16) NOT NULL, package_ref JSON NOT NULL,
 created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), KEY ix_material_history(item_id,created_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS material_upload_attempts (
 id CHAR(32) PRIMARY KEY, actor_id CHAR(32) NOT NULL, actor_name VARCHAR(64) NOT NULL,
 filename VARCHAR(255) NOT NULL, size_bytes BIGINT NOT NULL DEFAULT 0,
 status VARCHAR(24) NOT NULL, item_id CHAR(32), error TEXT,
 created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 KEY ix_upload_actor(actor_id,created_at), KEY ix_upload_status(status,created_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS material_examples (
 kind VARCHAR(24) PRIMARY KEY, title VARCHAR(120) NOT NULL, description TEXT NOT NULL,
 filename VARCHAR(120) NOT NULL, object_ref JSON NOT NULL,
 updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB;
INSERT IGNORE INTO material_state VALUES (1,0);

CREATE TABLE IF NOT EXISTS material_items (
  id CHAR(32) PRIMARY KEY, kind VARCHAR(16) NOT NULL, slug VARCHAR(100) NOT NULL,
  entity_id VARCHAR(100) NOT NULL, title VARCHAR(200) NOT NULL, description TEXT NOT NULL,
  tags JSON NOT NULL, readiness VARCHAR(32) NOT NULL, metadata JSON NOT NULL,
  package_ref JSON NOT NULL, preview_ref JSON, file_index JSON NOT NULL,
  file_count INT NOT NULL, size_bytes BIGINT NOT NULL, owner_id CHAR(32), revision BIGINT NOT NULL,
  deleted_at DATETIME(6), created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  UNIQUE KEY uq_material_slug(kind,slug), UNIQUE KEY uq_material_entity(kind,entity_id),
  KEY ix_material_filter(deleted_at,kind,readiness), KEY ix_material_owner(owner_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS material_releases (
  revision BIGINT PRIMARY KEY, snapshot JSON NOT NULL,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS material_task_refs (
  ref_type VARCHAR(16) NOT NULL, task_id CHAR(32) NOT NULL, revision BIGINT NOT NULL,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY(ref_type,task_id), KEY ix_material_ref_revision(revision)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS material_sync_status (
  node VARCHAR(160) PRIMARY KEY, revision BIGINT NOT NULL DEFAULT 0,
  checked_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  synced_at DATETIME(6), error VARCHAR(500)
) ENGINE=InnoDB;
