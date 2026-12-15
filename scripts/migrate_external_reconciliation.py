"""Offline additive reconciliation deadlines; preserve all original business data."""
import argparse
import json
from pathlib import Path
import re

from shared import db, maintenance
from shared.external_reconciliation import release_seconds
from shared.runtime_config import value
from shared.settings import ROOT

COLUMNS={
    'provider_attempts': {'reconcile_at':'datetime(6)','reconcile_token':'char(32)',
                          'unconfirmed_until':'datetime(6)','review_at':'datetime(6)','review_reason':'varchar(64)'},
    'discovery_model_attempts': {'unconfirmed_until':'datetime(6)'},
}
INDEXES={
    'provider_attempts': {'ix_provider_reconcile':('state','reconcile_at','pk_id'),
                          'ix_provider_review':('review_at','pk_id')},
    'discovery_model_attempts': {'idx_discovery_expiry':('state','unconfirmed_until','id')},
}


def install_columns(columns_by_table, indexes_by_table):
    maintenance.require_offline()
    schema=(ROOT/'shared/schema.sql').read_text()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        for table,columns in columns_by_table.items():
            definition=next(sql for sql in schema.split(';') if 'CREATE TABLE IF NOT EXISTS '+table+' (' in sql)
            missing=[]
            for name,kind in columns.items():
                cur.execute('SELECT COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT,COLLATION_NAME,EXTRA FROM information_schema.COLUMNS '
                            'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s LIMIT 1',(table,name))
                row=cur.fetchone()
                if row is not None:
                    expected={'COLUMN_TYPE':kind,'IS_NULLABLE':'YES','COLUMN_DEFAULT':None,
                              'COLLATION_NAME':'ascii_bin' if 'char' in kind else None,'EXTRA':''}
                    if row!=expected:raise RuntimeError('Reconciliation column drift: '+table+'.'+name)
                else:
                    match=re.search(r'^\s*'+name+r'\s+(.+?),?$',definition,re.M)
                    if not match:raise RuntimeError('Missing committed reconciliation schema')
                    missing.append('ADD COLUMN '+name+' '+match[1].rstrip(','))
            for name,fields in indexes_by_table[table].items():
                cur.execute('SELECT COLUMN_NAME,NON_UNIQUE,SUB_PART,IS_VISIBLE,INDEX_TYPE FROM information_schema.STATISTICS '
                            'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s ORDER BY SEQ_IN_INDEX LIMIT 8',(table,name))
                rows=cur.fetchall()
                if rows:
                    if (tuple(row['COLUMN_NAME'] for row in rows)!=fields or any(
                            row['NON_UNIQUE']!=1 or row['SUB_PART'] is not None or row['IS_VISIBLE']!='YES' or row['INDEX_TYPE']!='BTREE' for row in rows)):
                        raise RuntimeError('Reconciliation index drift: '+name)
                else:missing.append('ADD KEY '+name+' ('+','.join(fields)+')')
            if missing:cur.execute('ALTER TABLE '+table+' '+','.join(missing))


def apply():
    install_columns(COLUMNS, INDEXES)
    # Offline bounded batches; only new fields change, including on re-entry.
    for table,pk,states,clock in (
            ('provider_attempts','pk_id',('submitting','accepted','unknown'),'created_at'),
            ('discovery_model_attempts','id',('started','unknown'),'ctime')):
        after=0
        while True:
            with db.tx() as cur:
                cur.execute('SELECT '+pk+(',media_kind' if table=='provider_attempts' else '')+
                            ' FROM '+table+' WHERE '+pk+'>%s AND state IN %s AND unconfirmed_until IS NULL '
                            'ORDER BY '+pk+' LIMIT 500',(after,states))
                rows=cur.fetchall()
                if not rows:break
                updates=[(release_seconds(row['media_kind']) if table=='provider_attempts' else value('DISCOVERY_MODEL_UNKNOWN_RELEASE_SECONDS'),row[pk]) for row in rows]
                cur.executemany('UPDATE '+table+' SET unconfirmed_until='+clock+'+INTERVAL %s SECOND,mtime=mtime'+
                                (',updated_at=updated_at,reconcile_at=NOW(6)' if table=='provider_attempts' else '')+
                                ' WHERE '+pk+'=%s AND unconfirmed_until IS NULL',updates)
                after=rows[-1][pk]


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--backup-dir',type=Path,required=True);args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir);before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
        apply()
        after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                             order_by={name:row['order'] for name,row in before.items()})
        if before!=after:raise RuntimeError('Original data changed; do not resume services')
        (args.backup_dir/'external-reconciliation-verified.json').write_text(json.dumps(
            {'original_data_preserved':True,'backup_sha256':manifest['file_sha256']},indent=2)+'\n')
    print('External reconciliation deadlines installed; original identities and evidence preserved')


if __name__=='__main__':main()
