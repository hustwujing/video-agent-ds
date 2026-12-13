"""Offline additive inbox index; preserve every message and task identity."""
import argparse
import json
from pathlib import Path

from shared import db, maintenance


def apply():
    maintenance.require_offline()
    expected = ('conversation_id', 'source', 'status', 'is_deleted', 'sequence_id')
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        cur.execute('SHOW INDEX FROM turns')
        rows = [row for row in cur.fetchall() if row['Key_name'] == 'ix_turn_inbox']
        columns = tuple(row['Column_name'] for row in sorted(rows, key=lambda row: row['Seq_in_index']))
        if rows:
            if columns != expected or any(row['Non_unique'] != 1 or row['Sub_part'] is not None
                    or row.get('Visible', 'YES') != 'YES' or row['Index_type'] != 'BTREE' for row in rows):
                raise RuntimeError('Director inbox index drift; preserve source and backup')
            return
        cur.execute("ALTER TABLE turns ADD KEY ix_turn_inbox (conversation_id,source,status,is_deleted,sequence_id) COMMENT '活跃会话追加用户消息'")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    args = parser.parse_args()
    with maintenance.offline():
        manifest = maintenance.snapshot(args.backup_dir)
        before = maintenance.data_fingerprints()
        before.pop('database_maintenance', None)
        apply()
        after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                                             order_by={name: row['order'] for name, row in before.items()})
        if before != after:
            raise RuntimeError('Original data changed; preserve source and backup, do not start services')
        (args.backup_dir / 'director-inbox-verified.json').write_text(json.dumps({
            'original_data_preserved': True, 'backup_sha256': manifest['file_sha256'],
            'index': 'ix_turn_inbox', 'tables_verified': len(before),
        }, indent=2) + '\n')
    print('Director inbox index installed; original messages and task identities preserved')


if __name__ == '__main__': main()
