"""Offline additive director model request ledger; preserve all pre-existing data."""
import argparse
import json
from pathlib import Path
import re
from shared import db, maintenance
from shared.settings import ROOT

TABLES=('director_model_capacity','director_model_requests')


def apply():
    maintenance.require_offline()
    schema=(ROOT/'shared/schema.sql').read_text().split(';')
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        for table in TABLES:
            statement=next(sql.strip() for sql in schema if sql.strip().startswith('CREATE TABLE IF NOT EXISTS '+table+' ('))
            cur.execute(statement)
            expected='expected_'+table
            cur.execute(statement.replace('CREATE TABLE IF NOT EXISTS '+table,'CREATE TEMPORARY TABLE '+expected,1))
            try:
                cur.execute('SHOW CREATE TABLE '+table);actual=cur.fetchone()['Create Table']
                cur.execute('SHOW CREATE TABLE '+expected);canonical=cur.fetchone()['Create Table']
                def normalize(sql):
                    sql=sql.replace('CREATE TEMPORARY TABLE','CREATE TABLE').replace('`'+expected+'`','`'+table+'`')
                    return re.sub(r' AUTO_INCREMENT=\d+','',sql)
                if normalize(actual)!=normalize(canonical):raise RuntimeError('Director model request schema drift: '+table)
            finally:cur.execute('DROP TEMPORARY TABLE '+expected)
        cur.execute("INSERT IGNORE INTO director_model_capacity(scope_key) VALUES('global')")
        cur.execute("SELECT id FROM director_model_capacity WHERE scope_key='global' AND is_deleted=0 LIMIT 1")
        if not cur.fetchone():raise RuntimeError('Director model admission authority is archived')


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--backup-dir',type=Path,required=True)
    args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir)
        before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
        apply()
        after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                             order_by={name:row['order'] for name,row in before.items()})
        if before!=after:raise RuntimeError('Original data changed; keep services stopped')
        (args.backup_dir/'director-model-requests-verified.json').write_text(json.dumps({
            'original_data_preserved':True,'backup_sha256':manifest['file_sha256']})+'\n')
    print('Director model request ledger installed; original data preserved')


if __name__=='__main__':main()
