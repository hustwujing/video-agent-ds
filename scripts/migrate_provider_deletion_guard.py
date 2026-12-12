"""Offline additive index migration; preserves all provider requests and receipts."""
import argparse
import json
from pathlib import Path

from shared import db, maintenance


def apply():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        cur.execute('SHOW INDEX FROM provider_attempts')
        rows=[row for row in cur.fetchall() if row['Key_name']=='ix_provider_conversation_state']
        columns=tuple(row['Column_name'] for row in sorted(rows,key=lambda row:row['Seq_in_index']))
        if rows:
            if (columns!=('conversation_id','state','pk_id') or
                    any(row['Non_unique']!=1 or row['Sub_part'] is not None or
                        row.get('Visible','YES')!='YES' or row['Index_type']!='BTREE' for row in rows)):
                raise RuntimeError('Provider conversation index drift; preserve source and backup')
            return
        cur.execute('ALTER TABLE provider_attempts ADD KEY ix_provider_conversation_state (conversation_id,state,pk_id)')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--backup-dir',type=Path,required=True)
    args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir)
        before=maintenance.data_fingerprints()
        # The maintenance heartbeat changes its own audit mtime while an
        # index builds. It is operational lease state, not business data.
        before.pop('database_maintenance',None)
        apply()
        after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                            order_by={name:row['order'] for name,row in before.items()})
        if before!=after:raise RuntimeError('Original data changed; preserve source and backup, do not switch')
        (args.backup_dir/'provider-deletion-verified.json').write_text(json.dumps(
            {'original_data_preserved':True,'backup_sha256':manifest['file_sha256']},indent=2)+'\n')
    print('Provider deletion index installed; original requests and receipts preserved')


if __name__=='__main__':main()
