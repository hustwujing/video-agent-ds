"""Offline final-schema migration. Preserve business rows; never drop/rename tables."""
import argparse
import json
from pathlib import Path
import time
import re

from shared import db,maintenance
from shared.settings import DATA,ROOT

CORE_TABLES={
 'accounts':(('id',),'pk_id','uk_account_id',('id',),None),
 'conversations':(('id',),'pk_id','uk_conversation_id',('id',),'created_at'),
 'turns':(('id',),'sequence_id','uk_turn_id',('id',),'created_at'),
 'conversation_events':(('conversation_id','seq'),'pk_id','uk_event_sequence',('conversation_id','seq'),None),
 'approvals':(('id',),'pk_id','uk_approval_id',('id',),None),
 'media_jobs':(('id',),'pk_id','uk_media_id',('id',),'created_at'),
 'assets':(('id',),'pk_id','uk_asset_id',('id',),None),
 'asset_uploads':(('id',),'pk_id','uk_asset_upload_id',('id',),None),
 'tool_receipts':(('turn_id','call_key'),'pk_id','uk_tool_receipt',('turn_id','call_key'),None),
 'login_sessions':(('token_hash',),'pk_id','uk_login_token',('token_hash',),None),
 'provider_attempts':(('job_id','request_key'),'pk_id','uk_provider_request',('job_id','request_key'),'created_at'),
 'edit_runtime_profiles':(('template','runner'),'pk_id','uk_runtime_profile',('template','runner'),'checked_at'),
 'sandbox_agent_jobs':(('job_id',),'pk_id','uk_sandbox_agent_job',('job_id',),None),
 'sandbox_agent_updates':(('job_id','revision'),'pk_id','uk_sandbox_agent_update',('job_id','revision'),None),
 'media_admission':(('resource',),'pk_id','uk_media_admission_resource',('resource',),None),
 'owner_dispatch':(('owner_id',),'pk_id','uk_owner_dispatch_owner',('owner_id',),'last_started'),
 'sse_connections':(('token',),'pk_id','uk_sse_token',('token',),None),
}

LEGACY_EXTRA_TABLES={
 'material_examples_archive_v1':(('kind',),'uk_material_examples_archive_business',('kind',),'updated_at','updated_at',None),
 'material_items_archive_v1':(('id',),'uk_material_items_archive_business',('id',),'created_at','updated_at','deleted_at'),
 'material_releases_archive_v1':(('revision',),'uk_material_releases_archive_business',('revision',),'created_at','created_at',None),
 'material_state_archive_v1':(('id',),'uk_material_state_archive_business',('id',),None,None,None),
 'material_sync_status_archive_v1':(('node',),'uk_material_sync_archive_business',('node',),'checked_at','synced_at',None),
 'material_task_refs_archive_v1':(('ref_type','task_id'),'uk_material_refs_archive_business',('ref_type','task_id'),'created_at','created_at',None),
 'material_upload_attempts_archive_v1':(('id',),'uk_material_attempts_archive_business',('id',),'created_at','updated_at',None),
 'material_upload_history_archive_v1':(('id',),'uk_material_history_archive_business',('id',),'created_at','created_at',None),
 'runtime_calls':(('token_hash',),'uk_runtime_calls_token',('token_hash',),None,None,None),
}

INDEX_CONTRACTS=(
 ('accounts','idx_account_active',('is_deleted','id'),()),
 ('conversations','ix_owner_created',('owner_id','is_deleted','created_at','id'),(('owner_id','created_at'),('owner_id','created_at','id'))),
 ('conversations','ix_conversation_owner_lease',('owner_id','is_deleted','lease_until','id'),(('owner_id','lease_until'),('owner_id','lease_until','id'))),
 ('conversations','ix_conversation_lease_owner',('lease_until','is_deleted','owner_id','id'),(('lease_until','owner_id'),('lease_until','owner_id','id'))),
 ('turns','ix_turn_queue',('status','source','is_deleted','created_at','owner_id','sequence_id'),(('status','source','created_at','owner_id','sequence_id'),)),
 ('turns','ix_turn_conversation',('conversation_id','is_deleted','sequence_id'),(('conversation_id','sequence_id'),)),
 ('turns','ix_turn_active',('conversation_id','status','is_deleted','sequence_id'),(('conversation_id','status','sequence_id'),)),
 ('conversation_events','ix_event_live',('conversation_id','is_deleted','seq'),(('conversation_id','seq'),)),
 ('approvals','ix_approval_conv',('conversation_id','is_deleted','status','id'),(('conversation_id','status'),('conversation_id','status','id'))),
 ('approvals','ix_approval_status',('status','is_deleted','id'),(('status',),('status','id'))),
 ('media_jobs','ix_media_claim',('status','is_deleted','next_at','id'),(('status','next_at'),('status','next_at','id'))),
 ('media_jobs','ix_media_conversation',('conversation_id','is_deleted','run_id','status','id'),(('conversation_id','run_id','status'),('conversation_id','run_id','status','id'))),
 ('media_jobs','ix_media_cleanup',('phase','is_deleted','kind','id'),(('phase','kind'),('phase','kind','id'))),
 ('media_jobs','ix_media_admission_age',('admission_category','status','is_deleted','created_at','id'),(('admission_category','status','created_at'),('admission_category','status','created_at','id'))),
 ('media_jobs','ix_media_finished',('finished_at','is_deleted','id'),(('finished_at',),('finished_at','id'))),
 ('media_jobs','ix_media_owner_status',('owner_id','status','is_deleted','id'),(('owner_id','status'),('owner_id','status','id'))),
 ('assets','ix_asset_conversation_id',('conversation_id','is_deleted','id'),(('conversation_id','id'),)),
 ('asset_uploads','ix_asset_upload_scope',('conversation_id','is_deleted','expires_at','id'),(('conversation_id','expires_at'),('conversation_id','expires_at','id'))),
 ('material_release_changes','idx_material_change_snapshot',('item_id','is_deleted','revision','change_seq'),()),
 ('database_maintenance','ix_database_maintenance_expiry',('state','expires_at','id'),()),
)


def columns(cur,table):
    cur.execute('SHOW COLUMNS FROM `'+table+'`');return {row['Field']:row for row in cur.fetchall()}


def index(cur,table,name):
    cur.execute('SHOW INDEX FROM `'+table+'` WHERE Key_name=%s',(name,));rows=sorted(cur.fetchall(),key=lambda row:row['Seq_in_index'])
    if not rows:return None
    return {'columns':tuple(row['Column_name'] for row in rows),'unique':not bool(rows[0]['Non_unique']),
            'sub_parts':tuple(row.get('Sub_part') for row in rows),'collation':tuple(row.get('Collation') for row in rows),
            'visible':tuple(row.get('Visible','YES') for row in rows),'types':tuple(row.get('Index_type','BTREE').upper() for row in rows)}


def require_index(cur,table,name,expected,*,unique):
    actual=index(cur,table,name)
    if actual is None:raise RuntimeError('Missing final index: '+table+'.'+name)
    if actual!=index_shape(expected,unique):
        raise RuntimeError('Existing index differs from final definition: '+table+'.'+name+' '+repr(actual))


def index_shape(columns,unique=False):
    return {'columns':tuple(columns),'unique':unique,'sub_parts':(None,)*len(columns),'collation':('A',)*len(columns),
            'visible':('YES',)*len(columns),'types':('BTREE',)*len(columns)}


def preflight_indexes(cur):
    for table,name,target,legacy in INDEX_CONTRACTS:
        cur.execute('SHOW TABLES LIKE %s',(table,))
        if not cur.fetchone():continue
        actual=index(cur,table,name)
        allowed=[index_shape(target),*(index_shape(value) for value in legacy)]
        if actual is not None and actual not in allowed:raise RuntimeError('Existing index differs from accepted definitions: '+table+'.'+name+' '+repr(actual))


def install_indexes(cur):
    for table,name,target,_ in INDEX_CONTRACTS:
        actual=index(cur,table,name);expected=index_shape(target)
        if actual==expected:continue
        if actual is not None:cur.execute('ALTER TABLE `'+table+'` DROP INDEX `'+name+'`')
        cur.execute('ALTER TABLE `'+table+'` ADD KEY `'+name+'` ('+','.join('`'+column+'`' for column in target)+')')


def primary(cur,table):
    found=index(cur,table,'PRIMARY');return found['columns'] if found else ()


def target_shape(cur,table,spec):
    _,target_pk,unique_name,business_key,_=spec;found=columns(cur,table)
    if target_pk=='sequence_id':
        if primary(cur,table)!=('sequence_id',) or 'auto_increment' not in found['sequence_id']['Extra']:return False
    elif (primary(cur,table)!=(target_pk,) or target_pk not in found or found[target_pk]['Type'].lower()!='bigint'
          or 'auto_increment' not in found[target_pk]['Extra']):return False
    return all(name in found for name in ('is_deleted','ctime','mtime')) and index(cur,table,unique_name) is not None


def verify_core_table(cur,table,spec):
    _,target_pk,unique_name,business_key,_=spec;found=columns(cur,table)
    if not target_shape(cur,table,spec):raise RuntimeError('Core table is not in final shape: '+table)
    deleted=found['is_deleted']
    if deleted['Type'].lower()!='tinyint(1)' or deleted['Null']!='NO' or str(deleted['Default'])!='0':
        raise RuntimeError('Invalid logical-delete column: '+table+'.is_deleted')
    for name in ('ctime','mtime'):
        row=found[name]
        if row['Type'].lower()!='datetime(6)' or row['Null']!='NO' or str(row['Default']).lower()!='current_timestamp(6)':
            raise RuntimeError('Invalid audit timestamp: '+table+'.'+name)
    if 'on update current_timestamp(6)' not in found['mtime']['Extra'].lower():raise RuntimeError('Invalid mtime updater: '+table)
    require_index(cur,table,unique_name,business_key,unique=True)


def verify_auxiliary_tables(cur,*,allow_absent=False):
    contracts={
        'sandbox_allocation_attempts':(
            {'id','job_id','attempt_no','allocation_token','sandbox_id','state','expires_at','next_cleanup_at','is_deleted','ctime','mtime'},
            (('uk_allocation_attempt',('job_id','attempt_no'),True),('uk_allocation_token',('allocation_token',),True),
             ('ix_allocation_cleanup',('state','next_cleanup_at','id'),False))),
        'queue_admission_usage':(
            {'id','category','owner_id','active_count','is_deleted','ctime','mtime'},
            (('uk_queue_admission_scope',('category','owner_id'),True),)),
        'database_maintenance':(
            {'id','scope_key','state','lease_token','expires_at','is_deleted','ctime','mtime'},
            (('uk_database_maintenance_scope',('scope_key',),True),('ix_database_maintenance_expiry',('state','expires_at','id'),False))),
    }
    for table,(names,indexes) in contracts.items():
        cur.execute('SHOW TABLES LIKE %s',(table,));exists=bool(cur.fetchone())
        if not exists:
            if allow_absent:continue
            raise RuntimeError('Missing final table: '+table)
        found=columns(cur,table)
        if set(found)!=names or primary(cur,table)!=('id',) or found['id']['Type'].lower()!='bigint' or 'auto_increment' not in found['id']['Extra']:
            raise RuntimeError('Existing table differs from final definition: '+table)
        for field in ('is_deleted','ctime','mtime'):
            if field not in found:raise RuntimeError('Missing audit column: '+table+'.'+field)
        for name,fields,unique in indexes:require_index(cur,table,name,fields,unique=unique)


def preflight_core(cur):
    for table,spec in CORE_TABLES.items():
        legacy_pk,target_pk,_,_,_=spec;found=columns(cur,table)
        if target_shape(cur,table,spec):
            verify_core_table(cur,table,spec);continue
        if primary(cur,table)!=legacy_pk:raise RuntimeError('Unexpected legacy primary key: '+table+' '+repr(primary(cur,table)))
        unexpected={'pk_id','is_deleted','ctime','mtime'}&set(found)
        if unexpected:raise RuntimeError('Partially migrated core table: '+table+' '+repr(sorted(unexpected)))
        if target_pk=='sequence_id' and ('sequence_id' not in found or 'auto_increment' not in found['sequence_id']['Extra']):
            raise RuntimeError('Turns sequence identity is not auto-increment')


def preflight_legacy_extras(cur):
    for table,(legacy_pk,unique_name,business_key,_,_,_) in LEGACY_EXTRA_TABLES.items():
        cur.execute('SHOW TABLES LIKE %s',(table,))
        if not cur.fetchone():continue
        spec=(legacy_pk,'pk_id',unique_name,business_key,None);found=columns(cur,table)
        if target_shape(cur,table,spec):verify_core_table(cur,table,spec);continue
        if primary(cur,table)!=legacy_pk:raise RuntimeError('Unexpected legacy primary key: '+table+' '+repr(primary(cur,table)))
        unexpected={'pk_id','is_deleted','ctime','mtime'}&set(found)
        if unexpected:raise RuntimeError('Partially migrated legacy table: '+table+' '+repr(sorted(unexpected)))


def normalize_core(cur):
    audit=("ADD COLUMN is_deleted TINYINT(1) NOT NULL DEFAULT 0,"
           "ADD COLUMN ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),"
           "ADD COLUMN mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)")
    for table,spec in CORE_TABLES.items():
        legacy_pk,target_pk,unique_name,business_key,created=spec
        if target_shape(cur,table,spec):continue
        unique='ADD UNIQUE KEY `'+unique_name+'` ('+','.join('`'+name+'`' for name in business_key)+')'
        if target_pk=='sequence_id':
            statement='ALTER TABLE `turns` DROP PRIMARY KEY,DROP INDEX `sequence_id`,'+audit+',ADD PRIMARY KEY(`sequence_id`),'+unique
        else:
            statement=('ALTER TABLE `'+table+'` DROP PRIMARY KEY,ADD COLUMN `pk_id` BIGINT NOT NULL AUTO_INCREMENT FIRST,'
                       +audit+',ADD PRIMARY KEY(`pk_id`),'+unique)
        cur.execute(statement)
        if created:
            modified='updated_at' if table=='provider_attempts' else 'finished_at' if table=='media_jobs' else created
            preserve=',`updated_at`=`updated_at`' if table=='provider_attempts' else ''
            cur.execute('UPDATE `'+table+'` SET ctime=COALESCE(`'+created+'`,ctime),mtime=COALESCE(`'+modified+'`,`'+created+'`,mtime)'+preserve)


def normalize_legacy_extras(cur):
    audit=("ADD COLUMN is_deleted TINYINT(1) NOT NULL DEFAULT 0,"
           "ADD COLUMN ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),"
           "ADD COLUMN mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)")
    for table,(legacy_pk,unique_name,business_key,created,modified,deleted) in LEGACY_EXTRA_TABLES.items():
        cur.execute('SHOW TABLES LIKE %s',(table,))
        if not cur.fetchone():continue
        spec=(legacy_pk,'pk_id',unique_name,business_key,None)
        if target_shape(cur,table,spec):continue
        unique='ADD UNIQUE KEY `'+unique_name+'` ('+','.join('`'+name+'`' for name in business_key)+')'
        cur.execute('ALTER TABLE `'+table+'` DROP PRIMARY KEY,ADD COLUMN pk_id BIGINT NOT NULL AUTO_INCREMENT FIRST,'+audit+',ADD PRIMARY KEY(pk_id),'+unique)
        assignments=[]
        if created:
            assignments.extend(('ctime=COALESCE(`'+created+'`,ctime)',
                                'mtime=COALESCE(`'+(modified or created)+'`,`'+created+'`,mtime)'))
        if deleted:assignments.append('is_deleted=(`'+deleted+'` IS NOT NULL)')
        if modified:
            found=columns(cur,table)
            if 'on update' in found[modified]['Extra'].lower():assignments.append('`'+modified+'`=`'+modified+'`')
        if assignments:cur.execute('UPDATE `'+table+'` SET '+','.join(assignments))


def normalized_sql(value):return re.sub(r'[\s`;()]+','',value.lower().replace('_utf8mb4','').replace("\\'","'"))


def expected_triggers():
    result={}
    for statement in (ROOT/'shared/schema.sql').read_text().split(';'):
        matched=re.match(r'\s*CREATE TRIGGER IF NOT EXISTS (\w+) (BEFORE|AFTER) (INSERT|UPDATE|DELETE) ON (\w+) FOR EACH ROW\s+(.+)',statement,re.I|re.S)
        if matched:result[matched.group(1)]={'timing':matched.group(2).upper(),'event':matched.group(3).upper(),'table':matched.group(4),'body':normalized_sql(matched.group(5))}
    return result


def verify_triggers(cur,*,allow_absent=False,allow_legacy=False):
    expected=expected_triggers();cur.execute('SHOW TRIGGERS');actual={row['Trigger']:row for row in cur.fetchall()}
    if allow_absent and not (set(actual)&set(expected)):return
    for name,contract in expected.items():
        row=actual.get(name)
        if not row:raise RuntimeError('Admission trigger missing: '+name)
        found={'timing':row['Timing'].upper(),'event':row['Event'].upper(),'table':row['Table'],'body':normalized_sql(row['Statement'])}
        if found!=contract:
            legacy={**contract,'body':contract['body'].replace('new.is_deleted=0and','').replace('old.is_deleted=0and','')}
            if not allow_legacy or found!=legacy:raise RuntimeError('Admission trigger differs from final definition: '+name)


def verify_generated_column(cur):
    cur.execute("SELECT COLUMN_TYPE,IS_NULLABLE,EXTRA,GENERATION_EXPRESSION FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='media_jobs' AND COLUMN_NAME='admission_category'")
    row=cur.fetchone()
    if not row:return False
    expression=normalized_sql(row['GENERATION_EXPRESSION'])
    expected=normalized_sql("CASE WHEN kind='run_generation' THEN 'generation' ELSE 'editing' END")
    if row['COLUMN_TYPE'].lower()!='varchar(16)' or row['IS_NULLABLE']!='YES' or 'STORED GENERATED' not in row['EXTRA'] or expression!=expected:
        raise RuntimeError('Existing generated admission column differs from final definition')
    return True


def require_trigger_privileges(cur):
    cur.execute('SELECT @@GLOBAL.log_bin AS log_bin,@@GLOBAL.log_bin_trust_function_creators AS trusted')
    settings=cur.fetchone()
    if not settings['log_bin'] or settings['trusted']:return
    cur.execute('SHOW GRANTS')
    for row in cur.fetchall():
        grant=next(iter(row.values())).upper()
        privileges=re.match(r'^GRANT (.+) ON \*\.\* TO ',grant)
        if privileges and ('ALL PRIVILEGES' in privileges[1] or 'SUPER' in privileges[1].split(', ')):return
    raise RuntimeError('Binary-logged trigger installation requires a privileged migration account; stop before DDL, do not change global safety settings')


def reconcile_admission(cur):
    cur.execute('UPDATE queue_admission_usage SET active_count=0,mtime=NOW(6)')
    for category,table,condition in (
        ('dialogue','turns',"source IN ('user','studio','copy','approval')"),
        ('generation','media_jobs',"kind='run_generation'"),('editing','media_jobs',"kind<>'run_generation'")):
        where=" WHERE is_deleted=0 AND status IN ('queued','running') AND "+condition
        for owner,group in (("''",''),('owner_id',' GROUP BY owner_id')):
            cur.execute('INSERT INTO queue_admission_usage(category,owner_id,active_count) SELECT %s,'+owner+',COUNT(*) FROM '+table+where+group+
                        ' ON DUPLICATE KEY UPDATE active_count=VALUES(active_count),mtime=NOW(6)',(category,))
    for category in ('dialogue','generation','editing'):
        cur.execute('DELETE FROM media_admission WHERE resource=%s',('queue_corrupt:'+category,))


def apply():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        require_trigger_privileges(cur)
        preflight_core(cur)
        preflight_legacy_extras(cur)
        preflight_indexes(cur)
        verify_auxiliary_tables(cur,allow_absent=True)
        legacy=any(not target_shape(cur,table,spec) for table,spec in CORE_TABLES.items())
        verify_triggers(cur,allow_absent=True,allow_legacy=legacy)
        if not verify_generated_column(cur):cur.execute("ALTER TABLE media_jobs ADD COLUMN admission_category VARCHAR(16) GENERATED ALWAYS AS (CASE WHEN kind='run_generation' THEN 'generation' ELSE 'editing' END) STORED")
        normalize_core(cur)
        normalize_legacy_extras(cur)
        for table in ('turns','media_jobs'):
            for event in ('insert','update','delete'):
                cur.execute('DROP TRIGGER IF EXISTS queue_usage_'+table+'_'+event)
        for file in ('shared/schema.sql','shared/material_schema.sql'):
            for statement in (ROOT/file).read_text().split(';'):
                if statement.strip():cur.execute(statement)
        install_indexes(cur)
        for table,spec in CORE_TABLES.items():verify_core_table(cur,table,spec)
        for table,(legacy_pk,unique_name,business_key,_,_,_) in LEGACY_EXTRA_TABLES.items():
            cur.execute('SHOW TABLES LIKE %s',(table,))
            if cur.fetchone():verify_core_table(cur,table,(legacy_pk,'pk_id',unique_name,business_key,None))
        verify_auxiliary_tables(cur)
        verify_generated_column(cur);verify_triggers(cur)
        for table,name,target,_ in INDEX_CONTRACTS:require_index(cur,table,name,target,unique=False)
    with db.tx() as cur:
        reconcile_admission(cur)
        cur.execute("SELECT id,sandbox_retries,sandbox_id,allocation_deadline,execution_deadline FROM media_jobs WHERE kind IN ('agent_edit','edit_script') AND phase NOT IN ('done','queued')")
        for job in cur.fetchall():
            if not job['sandbox_id'] and job['allocation_deadline']:
                raise RuntimeError('Unresolved previous allocation; reconcile the original sandbox before migration')
            if job['sandbox_id']:
                cur.execute('INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,sandbox_id,expires_at) VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE id=id',
                    (job['id'],job['sandbox_retries'],db.ident(),job['sandbox_id'],max(int(time.time()),job['execution_deadline'] or job['allocation_deadline'] or 0)))
        cur.execute('SELECT id,lease FROM conversations WHERE lease IS NOT NULL AND lease_until<=NOW(6) AND NOT EXISTS(SELECT 1 FROM turns WHERE turns.conversation_id=conversations.id AND turns.status IN (\'queued\',\'running\')) FOR UPDATE')
        expired=cur.fetchall()
        for row in expired:
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL,director_turn_id=NULL,director_cancel_requested=NULL WHERE id=%s AND lease=%s AND lease_until<=NOW(6)',(row['id'],row['lease']))
    print('Final schema installed; expired inactive leases cleared:',len(expired))


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--backup-dir',type=Path);args=parser.parse_args()
    with maintenance.offline():
        backup=args.backup_dir or DATA/'maintenance'/('remaining-risks-'+str(time.time_ns()))
        before=maintenance.snapshot(backup)
        from scripts.migrate_materials_v2 import require_quiet
        with db.tx() as cur:require_quiet(cur)
        fingerprints=maintenance.data_fingerprints()
        apply()
        after=maintenance.data_fingerprints(columns={t:r['columns'] for t,r in fingerprints.items()},order_by={t:r['order'] for t,r in fingerprints.items()})
        for table,result in fingerprints.items():
            if table in {'queue_admission_usage','sandbox_allocation_attempts','media_admission','database_maintenance'}:continue
            if after.get(table)!=result:raise RuntimeError('Original business data digest changed: '+table)
        with db.tx() as cur:
            for table,count in before['counts'].items():
                if table in {'queue_admission_usage','sandbox_allocation_attempts','media_admission','database_maintenance'}:continue
                cur.execute('SELECT COUNT(*) AS n FROM `'+table.replace('`','``')+'`')
                if cur.fetchone()['n']!=count:raise RuntimeError('Migration changed existing row count: '+table)
        (backup/'migration-verified.json').write_text(json.dumps({'business_row_counts_preserved':True,'business_data_fingerprints_preserved':True,'backup_sha256':before['file_sha256'],
                                                                 'fingerprints':fingerprints},indent=2))
        print('All pre-existing table row counts preserved. Backup:',backup)


if __name__=='__main__':main()
