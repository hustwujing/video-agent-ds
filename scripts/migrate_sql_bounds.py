"""Offline additive SQL bounds migration; preserve original fields and identities."""
import argparse
import json
from pathlib import Path
from shared import db,maintenance,sql_bounds_schema


def apply():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        # Reject drift before the first implicitly committed DDL. Missing
        # objects are the only supported migration state; existing shapes must
        # already match, including a partially completed previous attempt.
        cur.execute("SELECT GENERATION_EXPRESSION,COLUMN_TYPE,EXTRA FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
                    "AND TABLE_NAME='conversation_events' AND COLUMN_NAME='progress_item_hash'")
        column=cur.fetchone()
        if column:
            from shared.v4_schema import normalized_expression
            if column['COLUMN_TYPE']!='binary(32)' or 'STORED GENERATED' not in column['EXTRA'] or normalized_expression(column['GENERATION_EXPRESSION'])!=normalized_expression(sql_bounds_schema.PROGRESS_EXPRESSION):
                raise RuntimeError('Existing progress_item_hash differs from required generated column')
        missing=[]
        for table,indexes in sql_bounds_schema.INDEXES.items():
            maintenance.require_offline()
            cur.execute('SHOW INDEX FROM '+table)
            found={}
            for row in cur.fetchall():found.setdefault(row['Key_name'],[]).append((row['Seq_in_index'],row['Column_name']))
            for name,columns in indexes.items():
                if name in found:
                    if tuple(part for _,part in sorted(found[name]))!=columns:
                        raise RuntimeError('Existing index shape differs: '+table+'.'+name)
                else:missing.append((table,name,columns))
        maintenance.require_offline()
        if column is None:
            cur.execute('ALTER TABLE conversation_events ADD COLUMN progress_item_hash BINARY(32) GENERATED ALWAYS AS ('+
                        sql_bounds_schema.PROGRESS_EXPRESSION+") STORED COMMENT '进度素材定位摘要，与事件原子生成；原 item_id 仍需复核'")
        for table,name,columns in missing:
            maintenance.require_offline()
            cur.execute('ALTER TABLE '+table+' ADD INDEX '+name+' ('+','.join(columns)+')')
        sql_bounds_schema.verify(cur)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir',type=Path,required=True);args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir)
        before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
        apply()
        after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                            order_by={name:row['order'] for name,row in before.items()})
        if before!=after:raise RuntimeError('Original data changed; preserve backup and keep writers stopped')
        (args.backup_dir/'sql-bounds-verified.json').write_text(json.dumps({'original_data_preserved':True,
            'backup_sha256':manifest['file_sha256']})+'\n')
    print('Bounded SQL indexes and progress projection installed; original data preserved')


if __name__=='__main__':main()
