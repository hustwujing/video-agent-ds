"""Offline final-schema migration. Preserve business rows; never drop/rename tables."""
import argparse
import json
from pathlib import Path
import time
import re

from shared import db,maintenance
from shared.settings import DATA,ROOT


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


def add_index(cur,table,name,definition):
    allowed={'media_jobs','assets','material_release_changes'}
    if table not in allowed:raise ValueError('Unknown migration table')
    cur.execute('SHOW INDEX FROM '+table+' WHERE Key_name=%s',(name,));existing=cur.fetchall()
    if not existing:cur.execute('ALTER TABLE '+table+' ADD KEY '+name+' '+definition)
    elif [r['Column_name'] for r in sorted(existing,key=lambda r:r['Seq_in_index'])]!=definition.strip('()').split(','):
        raise RuntimeError('Existing index differs from final definition: '+name)


def reconcile_admission(cur):
    cur.execute('UPDATE queue_admission_usage SET active_count=0,mtime=NOW(6)')
    for category,table,condition in (
        ('dialogue','turns',"source IN ('user','studio','copy','approval')"),
        ('generation','media_jobs',"kind='run_generation'"),('editing','media_jobs',"kind<>'run_generation'")):
        where=" WHERE status IN ('queued','running') AND "+condition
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
        cur.execute("SHOW COLUMNS FROM media_jobs LIKE 'admission_category'")
        if not cur.fetchone():cur.execute("ALTER TABLE media_jobs ADD COLUMN admission_category VARCHAR(16) GENERATED ALWAYS AS (CASE WHEN kind='run_generation' THEN 'generation' ELSE 'editing' END) STORED")
        for table,name,definition in (
            ('media_jobs','ix_media_admission_age','(admission_category,status,created_at)'),
            ('media_jobs','ix_media_finished','(finished_at)'),('assets','ix_asset_conversation_id','(conversation_id,id)'),
            ('material_release_changes','idx_material_change_snapshot','(item_id,is_deleted,revision,change_seq)')):
            add_index(cur,table,name,definition)
        for table in ('turns','media_jobs'):
            for event in ('insert','update','delete'):
                cur.execute('DROP TRIGGER IF EXISTS queue_usage_'+table+'_'+event)
        for file in ('shared/schema.sql','shared/material_schema.sql'):
            for statement in (ROOT/file).read_text().split(';'):
                if statement.strip():cur.execute(statement)
        cur.execute('SHOW TRIGGERS');names={r['Trigger'] for r in cur.fetchall()}
        expected={f'queue_usage_{table}_{event}' for table in ('turns','media_jobs') for event in ('insert','update','delete')}
        if not expected.issubset(names):raise RuntimeError('Admission trigger installation incomplete')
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
        after=maintenance.data_fingerprints(columns={t:r['columns'] for t,r in fingerprints.items()})
        for table,result in fingerprints.items():
            if table in {'queue_admission_usage','sandbox_allocation_attempts','media_admission'}:continue
            if after.get(table)!=result:raise RuntimeError('Original business data digest changed: '+table)
        with db.tx() as cur:
            for table,count in before['counts'].items():
                if table in {'queue_admission_usage','sandbox_allocation_attempts','media_admission'}:continue
                cur.execute('SELECT COUNT(*) AS n FROM `'+table.replace('`','``')+'`')
                if cur.fetchone()['n']!=count:raise RuntimeError('Migration changed existing row count: '+table)
        (backup/'migration-verified.json').write_text(json.dumps({'business_row_counts_preserved':True,'business_data_fingerprints_preserved':True,'backup_sha256':before['file_sha256'],
                                                                 'fingerprints':fingerprints},indent=2))
        print('All pre-existing table row counts preserved. Backup:',backup)


if __name__=='__main__':main()
