"""Offline additive media-domain structure; called by the final V4 migration."""
from shared import db, maintenance


PROVIDER_INDEXES = {
    'ix_provider_domain_state': ('media_kind', 'state', 'pk_id'),
    'ix_provider_domain_created': ('media_kind', 'created_at', 'pk_id'),
}


def install(cur):
    maintenance.require_offline()
    cur.execute("SELECT COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='approvals' AND COLUMN_NAME='consumed_job_id' LIMIT 1")
    column=cur.fetchone()
    if column:
        if column != {'COLUMN_TYPE':'char(32)', 'IS_NULLABLE':'YES', 'COLUMN_DEFAULT':None}:
            raise RuntimeError('Approval consumption column drift; migration refused')
    else:
        cur.execute("ALTER TABLE approvals ADD COLUMN consumed_job_id CHAR(32) COMMENT '一次消费绑定的原媒体任务'")
    cur.execute("SELECT COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='media_jobs' AND COLUMN_NAME='generation_domain' LIMIT 1")
    column=cur.fetchone()
    if column:
        if column != {'COLUMN_TYPE':'varchar(5)', 'IS_NULLABLE':'NO', 'COLUMN_DEFAULT':'video'}:
            raise RuntimeError('Media generation domain column drift; migration refused')
    else:
        cur.execute("ALTER TABLE media_jobs ADD COLUMN generation_domain VARCHAR(5) NOT NULL DEFAULT 'video' "
                    "COMMENT 'Generation domain image/video; ignored for other kinds'")
    # Historical design-only jobs are images. Legacy mixed smoke/batch jobs
    # retain their video identity and original per-item provider receipts.
    # Do not rewrite payload, approval, request identity or audit timestamps.
    cur.execute("UPDATE media_jobs SET generation_domain='image',mtime=mtime "
                    "WHERE kind='run_generation' AND generation_domain='video' AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.phase'))='design'")
    for name, fields in PROVIDER_INDEXES.items():
        cur.execute('SELECT COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() '
                    "AND TABLE_NAME='provider_attempts' AND INDEX_NAME=%s ORDER BY SEQ_IN_INDEX LIMIT 4",(name,))
        found=tuple(row['COLUMN_NAME'] for row in cur.fetchall())
        if found and found != fields:
            raise RuntimeError('Provider domain index drift; migration refused: '+name)
        if not found:
            cur.execute('ALTER TABLE provider_attempts ADD INDEX '+name+'('+','.join(fields)+')')
    cur.execute("INSERT INTO media_queue_usage(category,running_count,is_deleted) VALUES('image_generation',0,0) "
                "ON DUPLICATE KEY UPDATE is_deleted=0")
