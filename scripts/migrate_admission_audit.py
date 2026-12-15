"""Offline additive diagnostic scheduling migration; never repair task counters."""
import argparse
import json
import re
from pathlib import Path

from shared import db, maintenance, admission_audit_schema as schema
from shared.settings import ROOT


def canonical(sql, table):
    sql=sql.replace('CREATE TEMPORARY TABLE','CREATE TABLE').replace('`expected_'+table+'`','`'+table+'`')
    return re.sub(r' AUTO_INCREMENT=\d+','',sql)


def apply():
    maintenance.require_offline()
    definitions={table:next(sql.strip() for sql in (ROOT/'shared/schema.sql').read_text().split(';')
                 if sql.strip().startswith('CREATE TABLE IF NOT EXISTS '+table+' (')) for table in schema.TABLES}
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        column,index=schema.projection(cur,allow_missing=True)
        missing=[]
        # Preflight all existing shapes before the first persistent DDL.
        for table,definition in definitions.items():
            cur.execute('SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s',(table,))
            if not cur.fetchone():
                missing.append(table)
                continue
            cur.execute(definition.replace('CREATE TABLE IF NOT EXISTS '+table,'CREATE TEMPORARY TABLE expected_'+table,1))
            try:
                cur.execute('SHOW CREATE TABLE '+table);actual=cur.fetchone()['Create Table']
                cur.execute('SHOW CREATE TABLE expected_'+table);expected=cur.fetchone()['Create Table']
                if canonical(actual,table)!=canonical(expected,table):
                    raise RuntimeError('Admission audit existing schema drift: '+table)
            finally:
                cur.execute('DROP TEMPORARY TABLE expected_'+table)
        for table in missing:
            maintenance.require_offline()
            cur.execute(definitions[table])
        maintenance.require_offline()
        if not column:
            cur.execute('ALTER TABLE queue_admission_usage ADD COLUMN audit_category VARCHAR(16) GENERATED ALWAYS AS ('+
                        schema.EXPRESSION+") STORED COMMENT '已知类别或非法类别审计分组'")
        if not index:
            cur.execute('ALTER TABLE queue_admission_usage ADD INDEX idx_queue_admission_audit ('+','.join(schema.INDEX)+')')
        maintenance.require_offline()
        cur.execute("INSERT IGNORE INTO admission_audit_control(scope_key) VALUES('global')")
        cur.execute("INSERT IGNORE INTO admission_audit_results(category) VALUES('dialogue'),('generation'),('image_generation'),('editing'),('discovery'),('invalid')")
        schema.verify(cur)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir',type=Path,required=True)
    args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir)
        before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
        apply()
        after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                            order_by={name:row['order'] for name,row in before.items()})
        if before!=after:
            raise RuntimeError('Original data changed; retain backup and keep writers stopped')
        (args.backup_dir/'admission-audit-verified.json').write_text(json.dumps(dict(
            original_data_preserved=True,backup_sha256=manifest['file_sha256']))+'\n')
    print('Admission audit schedule installed; original counters and history preserved')


if __name__=='__main__':main()
