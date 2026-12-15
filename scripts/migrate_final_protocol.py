"""Offline direct migration from the deployed schema to the final 100k protocol."""

import argparse
import json
from pathlib import Path
import zlib
import re

from shared import db,maintenance,workspace_projection,v4_schema
from shared.runtime_config import value
from shared.settings import DATA,ROOT


# These tables are rebuildable projections or operational leases. Their row
# values/mtime are expected to change during an idempotent rebuild and are
# verified against authority by ``verify`` instead of compared byte-for-byte.
DERIVED_TABLES={
 'queue_admission_usage','database_maintenance','runtime_protocol_state','owner_dispatch',
 'director_owner_queue','director_conversation_queue','director_queue_usage','conversation_activity_state',
 'media_owner_queue','media_owner_usage','media_job_queue','media_queue_usage','media_resource_usage','media_admission',
 'conversation_workspace_files','sse_quota_usage','material_search_documents','material_version_usage',
 'material_sync_status','material_indexer_process_status','material_process_cache_status',
 'material_search_index_state','material_search_index_builds',
}


def authority_fingerprints(*,columns=None,order_by=None):
    rows=maintenance.data_fingerprints(columns=columns,order_by=order_by)
    return {table:value for table,value in rows.items() if table not in DERIVED_TABLES}


ALTERATIONS={
 'conversations':(
  "ADD COLUMN deletion_state VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active/deleting/deleted' AFTER library_revision",
 ),
 'turns':(
  "ADD COLUMN origin_turn_id CHAR(32) DEFAULT NULL AFTER native_message_id",
  "ADD COLUMN root_turn_id CHAR(32) DEFAULT NULL AFTER origin_turn_id",
  "ADD COLUMN root_queued_at BIGINT DEFAULT NULL AFTER root_turn_id",
 ),
 'conversation_events':(
  "ADD COLUMN ref_type VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL AFTER kind",
  "ADD COLUMN ref_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL AFTER ref_type",
 ),
 'approvals':("ADD COLUMN dedupe_key CHAR(64) DEFAULT NULL AFTER phase",),
 'media_jobs':("ADD COLUMN queue_deadline DATETIME(6) DEFAULT NULL AFTER next_at",),
 'sandbox_agent_jobs':("ADD COLUMN last_issue JSON DEFAULT NULL COMMENT '最近一次沙箱命令失败的有界内部诊断，不向用户接口返回' AFTER event_cursor",),
 'sse_connections':("ADD COLUMN quota_shard INT DEFAULT NULL AFTER conversation_id",),
 'material_search_index_state':("ADD COLUMN usage_reconcile_cursor BIGINT NOT NULL DEFAULT 0 COMMENT '引用计数有界核对游标' AFTER last_usage_reconcile_at",),
}

INDEXES={
 'provider_attempts':{'ix_provider_conversation_state':'(conversation_id,state,pk_id)'},
 'turns':{'ix_turn_root_queue':'(conversation_id,root_turn_id,source,status,is_deleted,sequence_id)'},
 'conversation_events':{
  'ix_event_turn_kind':'(conversation_id,turn_id,is_deleted,kind,seq)',
  'ix_event_kind':'(conversation_id,kind,is_deleted,seq)',
  'ix_event_ref':'(conversation_id,ref_type,ref_id,is_deleted,kind,seq)',
 },
 'approvals':{'uk_approval_dedupe':'(conversation_id,dedupe_key)'},
 'media_jobs':{
  'ix_media_conversation_active':'(conversation_id,is_deleted,status,created_at,id)',
  'ix_media_conversation_phase':'(conversation_id,is_deleted,phase,id)',
  'ix_media_cleanup_due':'(phase,is_deleted,next_at,id)',
  'ix_media_queue_deadline':'(status,is_deleted,admission_category,queue_deadline,id)',
 },
 'assets':{'ix_asset_conversation_name_page':'(conversation_id,is_deleted,name,id)'},
 'sse_connections':{'ix_sse_scope':'(namespace,quota_shard,expires_at)'},
 'material_search_documents':{'idx_material_search_entity_page':'(entity_type,is_deleted,id)'},
 'material_examples':{'idx_material_example_kind_page':'(is_deleted,kind,id)'},
 'material_sync_status':{'idx_material_sync_page':'(is_deleted,service,node,id)'},
 'material_indexer_process_status':{'idx_material_indexer_page':'(is_deleted,node,id)'},
 'media_owner_queue':{'idx_media_owner_lock':'(owner_id,is_deleted,id)'},
}


def columns(cur,table):
    cur.execute('SHOW COLUMNS FROM `'+table+'`');return {row['Field']:row for row in cur.fetchall()}


def indexes(cur,table):
    cur.execute('SHOW INDEX FROM `'+table+'`');result={}
    for row in cur.fetchall():result.setdefault(row['Key_name'],[]).append(row)
    return {name:tuple(row['Column_name'] for row in sorted(rows,key=lambda row:row['Seq_in_index'])) for name,rows in result.items()}


def install_structure(cur):
    for table,definitions in ALTERATIONS.items():
        found=columns(cur,table)
        for definition in definitions:
            name=definition.split()[2]
            if name not in found:cur.execute('ALTER TABLE `'+table+'` '+definition);found=columns(cur,table)
    # New projection tables are created from the committed final schemas.
    for file in ('shared/schema.sql','shared/material_schema.sql'):
        for statement in (ROOT/file).read_text().split(';'):
            sql=statement.strip()
            # Fresh-schema ready seeds are not evidence of an upgrade. V6 has
            # separate migrations with their own exact allowed-change checks.
            if re.match(r'INSERT(?: IGNORE)? INTO runtime_protocol_state\b',sql,re.IGNORECASE):continue
            if any(sql.startswith('CREATE TABLE IF NOT EXISTS '+table+' (') for table in v4_schema.V6_TABLES):continue
            if sql and not sql.upper().startswith('CREATE TRIGGER'):cur.execute(statement)
    for table,definitions in INDEXES.items():
        found=indexes(cur,table)
        for name,definition in definitions.items():
            expected=tuple(part.strip(' `') for part in definition.strip('()').split(','))
            if found.get(name)==expected:continue
            if name in found:cur.execute('ALTER TABLE `'+table+'` DROP INDEX `'+name+'`')
            cur.execute('ALTER TABLE `'+table+'` ADD '+('UNIQUE ' if name.startswith('uk_') else '')+'KEY `'+name+'` '+definition)
            found=indexes(cur,table)
    cur.execute("UPDATE approvals SET dedupe_key=SHA2(CONCAT('legacy:',id),256),mtime=mtime WHERE dedupe_key IS NULL")
    if columns(cur,'approvals')['dedupe_key']['Null']=='YES':cur.execute('ALTER TABLE approvals MODIFY COLUMN dedupe_key CHAR(64) NOT NULL')
    shards=value('SSE_QUOTA_SHARDS')
    cur.execute('UPDATE sse_connections SET quota_shard=MOD(CRC32(token),%s),mtime=mtime WHERE quota_shard IS NULL',(shards,))
    quota=columns(cur,'sse_connections')['quota_shard']
    if quota['Null']=='YES' or quota.get('Comment')!='固定配额分片，不是实例编号':
        cur.execute("ALTER TABLE sse_connections MODIFY COLUMN quota_shard INT NOT NULL COMMENT '固定配额分片，不是实例编号'")
    # Trigger bodies are the committed source of truth.
    cur.execute('SHOW TRIGGERS');names=[row['Trigger'] for row in cur.fetchall() if row['Trigger'].startswith(('queue_usage_','conversation_activity_'))]
    for name in names:cur.execute('DROP TRIGGER `'+name+'`')
    for statement in (ROOT/'shared/schema.sql').read_text().split(';'):
        if statement.lstrip().upper().startswith('CREATE TRIGGER'):cur.execute(statement)


def backfill_authority(cur):
    cur.execute("UPDATE conversation_events SET ref_type='job',ref_id=JSON_UNQUOTE(JSON_EXTRACT(payload,'$.job_id')),mtime=mtime "
                "WHERE kind LIKE 'job.%' AND ref_id IS NULL AND JSON_EXTRACT(payload,'$.job_id') IS NOT NULL")
    cur.execute("UPDATE conversation_events SET ref_type='approval',ref_id=JSON_UNQUOTE(JSON_EXTRACT(payload,'$.id')),mtime=mtime "
                "WHERE kind LIKE 'approval.%' AND ref_id IS NULL AND JSON_EXTRACT(payload,'$.id') IS NOT NULL")
    cur.execute("UPDATE turns t JOIN conversation_events e ON e.conversation_id=t.conversation_id AND e.turn_id=t.id AND e.kind='turn.queued' AND e.is_deleted=0 "
                "SET t.origin_turn_id=COALESCE(t.origin_turn_id,JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.origin_turn_id'))),"
                "t.root_turn_id=COALESCE(t.root_turn_id,NULLIF(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.root_turn_id')),'null'),t.id),"
                "t.root_queued_at=COALESCE(t.root_queued_at,JSON_EXTRACT(e.payload,'$.root_queued_at'),JSON_EXTRACT(e.payload,'$.queued_at'),UNIX_TIMESTAMP(t.created_at)*1000),t.mtime=t.mtime")
    cur.execute("UPDATE turns SET root_turn_id=COALESCE(root_turn_id,id),root_queued_at=COALESCE(root_queued_at,UNIX_TIMESTAMP(created_at)*1000),mtime=mtime")
    cur.execute("UPDATE media_jobs SET queue_deadline=created_at+INTERVAL CASE WHEN admission_category='generation' THEN %s WHEN admission_category='discovery' THEN %s ELSE %s END SECOND,mtime=mtime WHERE queue_deadline IS NULL",
                (value('QUEUE_GENERATION_MAX_WAIT_SECONDS'),value('QUEUE_DISCOVERY_MAX_WAIT_SECONDS'),value('QUEUE_EDITING_MAX_WAIT_SECONDS')))


def rebuild_projections():
    with db.tx() as cur:
        for table in ('conversation_activity_state','media_job_queue','media_owner_queue','media_owner_usage','sse_quota_usage'):
            cur.execute('UPDATE `'+table+'` SET is_deleted=1,mtime=NOW(6) WHERE is_deleted=0')
        cur.execute("INSERT INTO conversation_activity_state(conversation_id,queued_turns,running_turns,queued_media,running_media,is_deleted) "
                    "SELECT id,0,0,0,0,0 FROM conversations WHERE is_deleted=0 ON DUPLICATE KEY UPDATE queued_turns=0,running_turns=0,queued_media=0,running_media=0,is_deleted=0,mtime=NOW(6)")
        cur.execute("INSERT INTO conversation_activity_state(conversation_id,queued_turns,running_turns,is_deleted) "
                    "SELECT conversation_id,SUM(status='queued'),SUM(status='running'),0 FROM turns WHERE is_deleted=0 AND status IN ('queued','running') GROUP BY conversation_id "
                    "ON DUPLICATE KEY UPDATE queued_turns=VALUES(queued_turns),running_turns=VALUES(running_turns),is_deleted=0,mtime=NOW(6)")
        cur.execute("INSERT INTO conversation_activity_state(conversation_id,queued_media,running_media,is_deleted) "
                    "SELECT conversation_id,SUM(status='queued'),SUM(status='running'),0 FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running') GROUP BY conversation_id "
                    "ON DUPLICATE KEY UPDATE queued_media=VALUES(queued_media),running_media=VALUES(running_media),is_deleted=0,mtime=NOW(6)")
        cur.execute("UPDATE media_queue_usage SET running_count=0,is_deleted=0,mtime=NOW(6)")
        cur.execute("UPDATE media_resource_usage SET active_count=0,is_deleted=0,mtime=NOW(6)")
        cur.execute("INSERT INTO media_job_queue(job_id,category,owner_id,state,phase_class,resource,next_at,deadline,lease_token,lease_until,is_deleted) "
                    "SELECT id,admission_category,owner_id,IF(lease IS NOT NULL AND lease_until IS NOT NULL,'leased','ready'),"
                    "IF(status='queued','admission','continuation'),IF(kind IN ('agent_edit','edit_script'),'sandbox',NULL),next_at,queue_deadline,lease,lease_until,0 "
                    "FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running') "
                    "ON DUPLICATE KEY UPDATE category=VALUES(category),owner_id=VALUES(owner_id),state=VALUES(state),phase_class=VALUES(phase_class),resource=VALUES(resource),"
                    "next_at=VALUES(next_at),deadline=VALUES(deadline),lease_token=VALUES(lease_token),lease_until=VALUES(lease_until),is_deleted=0,mtime=NOW(6)")
        cur.execute("INSERT INTO media_owner_usage(owner_id,running_count,is_deleted) SELECT owner_id,SUM(status='running'),0 FROM media_jobs "
                    "WHERE is_deleted=0 AND status IN ('queued','running') GROUP BY owner_id ON DUPLICATE KEY UPDATE running_count=VALUES(running_count),is_deleted=0,mtime=NOW(6)")
        cur.execute("INSERT INTO media_owner_queue(category,owner_id,ready_count,admission_ready_count,continuation_ready_count,running_count,is_deleted) "
                    "SELECT admission_category,owner_id,SUM(NOT(lease IS NOT NULL AND lease_until IS NOT NULL)),"
                    "SUM(status='queued' AND NOT(lease IS NOT NULL AND lease_until IS NOT NULL)),SUM(status='running' AND NOT(lease IS NOT NULL AND lease_until IS NOT NULL)),"
                    "SUM(status='running'),0 FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running') GROUP BY admission_category,owner_id "
                    "ON DUPLICATE KEY UPDATE ready_count=VALUES(ready_count),admission_ready_count=VALUES(admission_ready_count),continuation_ready_count=VALUES(continuation_ready_count),"
                    "running_count=VALUES(running_count),is_deleted=0,mtime=NOW(6)")
        cur.execute("UPDATE media_owner_queue o SET admission_head_job_id=(SELECT q.job_id FROM media_job_queue q FORCE INDEX(idx_media_job_owner) "
                    "WHERE q.owner_id=o.owner_id AND q.category=o.category AND q.phase_class='admission' AND q.state='ready' AND q.is_deleted=0 ORDER BY q.next_at,q.id LIMIT 1),"
                    "admission_head_next_at=(SELECT q.next_at FROM media_job_queue q FORCE INDEX(idx_media_job_owner) WHERE q.owner_id=o.owner_id AND q.category=o.category "
                    "AND q.phase_class='admission' AND q.state='ready' AND q.is_deleted=0 ORDER BY q.next_at,q.id LIMIT 1),"
                    "continuation_head_job_id=(SELECT q.job_id FROM media_job_queue q FORCE INDEX(idx_media_job_owner) WHERE q.owner_id=o.owner_id AND q.category=o.category "
                    "AND q.phase_class='continuation' AND q.state='ready' AND q.is_deleted=0 ORDER BY q.next_at,q.id LIMIT 1),"
                    "continuation_head_next_at=(SELECT q.next_at FROM media_job_queue q FORCE INDEX(idx_media_job_owner) WHERE q.owner_id=o.owner_id AND q.category=o.category "
                    "AND q.phase_class='continuation' AND q.state='ready' AND q.is_deleted=0 ORDER BY q.next_at,q.id LIMIT 1),"
                    "eligible_admission=(o.admission_ready_count>0 AND COALESCE((SELECT u.running_count FROM media_owner_usage u WHERE u.owner_id=o.owner_id AND u.is_deleted=0),0)<%s),"
                    "eligible_continuation=(o.continuation_ready_count>0),mtime=NOW(6) WHERE o.is_deleted=0",(value('MEDIA_OWNER_CONCURRENCY'),))
        for category_ in ('image_generation','generation','editing','discovery'):
            cur.execute("UPDATE media_queue_usage SET running_count=(SELECT COUNT(*) FROM media_jobs WHERE is_deleted=0 AND status='running' AND admission_category=%s),is_deleted=0 WHERE category=%s",(category_,category_))
        cur.execute("UPDATE media_resource_usage SET active_count=(SELECT COUNT(*) FROM media_jobs WHERE is_deleted=0 AND kind IN ('agent_edit','edit_script') AND (status='running' OR phase='cleanup')),is_deleted=0 WHERE resource='sandbox'")
        for scope_type,scope_sql in (('shard','CAST(quota_shard AS CHAR)'),('owner','owner_id'),('conversation','conversation_id')):
            cur.execute("INSERT INTO sse_quota_usage(namespace,scope_type,scope_key,active_count,is_deleted) SELECT namespace,%s,"+scope_sql+",COUNT(*),0 "
                        "FROM sse_connections WHERE is_deleted=0 GROUP BY namespace,"+scope_sql+" ON DUPLICATE KEY UPDATE active_count=VALUES(active_count),is_deleted=0,mtime=NOW(6)",(scope_type,))
    # Workspace projection may contain large JSON; process one conversation per transaction.
    after=0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT pk_id,id,workspace FROM conversations WHERE pk_id>%s AND is_deleted=0 ORDER BY pk_id LIMIT 100',(after,));rows=cur.fetchall()
        if not rows:break
        for row in rows:
            with db.tx() as cur:workspace_projection.replace(cur,row['id'],db.decode(row['workspace']) or {})
        after=rows[-1]['pk_id']


def verify(cur):
    for table,fields in ALTERATIONS.items():
        found=columns(cur,table)
        for definition in fields:
            if definition.split()[2] not in found:raise RuntimeError('Missing final column: '+table+'.'+definition.split()[2])
    for table,definitions in INDEXES.items():
        found=indexes(cur,table)
        for name,definition in definitions.items():
            expected=tuple(part.strip(' `') for part in definition.strip('()').split(','))
            if found.get(name)!=expected:raise RuntimeError('Final index differs: '+table+'.'+name)
    cur.execute('SELECT COUNT(*) n FROM conversation_activity_state WHERE is_deleted=0 AND (queued_turns<0 OR running_turns<0 OR queued_media<0 OR running_media<0)')
    if cur.fetchone()['n']:raise RuntimeError('Conversation activity projection underflow')
    cur.execute("SELECT COUNT(*) n FROM turns WHERE is_deleted=0 AND (root_turn_id IS NULL OR root_queued_at IS NULL)")
    if cur.fetchone()['n']:raise RuntimeError('Turn root timing backfill is incomplete')
    cur.execute('SELECT COUNT(*) n FROM approvals WHERE is_deleted=0 AND dedupe_key IS NULL')
    if cur.fetchone()['n']:raise RuntimeError('Approval idempotency backfill is incomplete')
    cur.execute("SELECT COUNT(*) n FROM conversation_events WHERE is_deleted=0 AND kind LIKE 'job.%' AND JSON_EXTRACT(payload,'$.job_id') IS NOT NULL "
                "AND (ref_type<>'job' OR ref_id IS NULL)")
    if cur.fetchone()['n']:raise RuntimeError('Structured job event references are incomplete')
    cur.execute("SELECT COUNT(*) n FROM conversation_activity_state a WHERE a.is_deleted=0 AND "
                "(a.queued_turns<>(SELECT COUNT(*) FROM turns t WHERE t.conversation_id=a.conversation_id AND t.is_deleted=0 AND t.status='queued') OR "
                "a.running_turns<>(SELECT COUNT(*) FROM turns t WHERE t.conversation_id=a.conversation_id AND t.is_deleted=0 AND t.status='running') OR "
                "a.queued_media<>(SELECT COUNT(*) FROM media_jobs m WHERE m.conversation_id=a.conversation_id AND m.is_deleted=0 AND m.status='queued') OR "
                "a.running_media<>(SELECT COUNT(*) FROM media_jobs m WHERE m.conversation_id=a.conversation_id AND m.is_deleted=0 AND m.status='running'))")
    if cur.fetchone()['n']:raise RuntimeError('Conversation activity projection differs from authority')
    cur.execute("SELECT (SELECT COUNT(*) FROM conversations WHERE is_deleted=0) authority,(SELECT COUNT(*) FROM conversation_activity_state WHERE is_deleted=0) projection")
    counts=cur.fetchone()
    if counts['authority']!=counts['projection']:raise RuntimeError('Conversation activity projection row count differs')
    cur.execute("SELECT (SELECT COUNT(*) FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running')) AS authority,"
                "(SELECT COUNT(*) FROM media_job_queue WHERE is_deleted=0) AS projection")
    counts=cur.fetchone()
    if counts['authority']!=counts['projection']:raise RuntimeError('Media scheduler job projection count differs')
    cur.execute("SELECT COUNT(*) n FROM media_owner_usage u WHERE u.is_deleted=0 AND u.running_count<>(SELECT COUNT(*) FROM media_jobs m "
                "WHERE m.owner_id=u.owner_id AND m.is_deleted=0 AND m.status='running')")
    if cur.fetchone()['n']:raise RuntimeError('Media owner usage projection differs')
    cur.execute("SELECT (SELECT COUNT(DISTINCT owner_id) FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running')) authority,"
                "(SELECT COUNT(*) FROM media_owner_usage WHERE is_deleted=0) projection")
    counts=cur.fetchone()
    if counts['authority']!=counts['projection']:raise RuntimeError('Media owner usage projection row count differs')
    cur.execute("SELECT COUNT(*) n FROM media_owner_queue o WHERE o.is_deleted=0 AND "
                "((o.admission_head_job_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM media_job_queue q WHERE q.job_id=o.admission_head_job_id AND q.owner_id=o.owner_id "
                "AND q.category=o.category AND q.phase_class='admission' AND q.state='ready' AND q.is_deleted=0)) OR "
                "(o.continuation_head_job_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM media_job_queue q WHERE q.job_id=o.continuation_head_job_id AND q.owner_id=o.owner_id "
                "AND q.category=o.category AND q.phase_class='continuation' AND q.state='ready' AND q.is_deleted=0)))")
    if cur.fetchone()['n']:raise RuntimeError('Media owner head projection differs')
    cur.execute("SELECT COALESCE(SUM(JSON_LENGTH(workspace)),0) AS authority FROM conversations WHERE is_deleted=0")
    workspace_count=cur.fetchone()['authority']
    cur.execute('SELECT COUNT(*) AS projection FROM conversation_workspace_files WHERE is_deleted=0')
    if workspace_count!=cur.fetchone()['projection']:raise RuntimeError('Conversation workspace projection count differs')
    cur.execute('SELECT COUNT(*) n FROM sse_quota_usage WHERE is_deleted=0 AND active_count<0')
    if cur.fetchone()['n']:raise RuntimeError('SSE quota projection underflow')


def apply():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5');install_structure(cur);backfill_authority(cur)
    rebuild_projections()
    from scripts.migrate_priority_dispatch import apply as migrate_priority
    migrate_priority()
    with db.tx() as cur:verify(cur)
    from scripts.migrate_v4 import apply as migrate_v4
    migrate_v4()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--backup-dir',type=Path,required=True);args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir);before=authority_fingerprints();apply()
        after=authority_fingerprints(columns={t:r['columns'] for t,r in before.items()},order_by={t:r['order'] for t,r in before.items()})
        for table,result in before.items():
            if after.get(table)!=result:raise RuntimeError('Original business data digest changed: '+table)
        (args.backup_dir/'final-protocol-verified.json').write_text(json.dumps({'migration_scope':'historical_base_v4','current_runtime_ready_verified':False,'row_counts':manifest['counts'],'business_fingerprints_preserved':True,'backup_sha256':manifest['file_sha256']},indent=2))
        print('Historical base/V4 stage installed; original columns preserved; current runtime readiness not verified. Backup:',args.backup_dir)


if __name__=='__main__':main()
