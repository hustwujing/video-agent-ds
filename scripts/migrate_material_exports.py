"""Offline additive material export migration; preserves every existing row."""
import argparse
import json
from pathlib import Path

from shared import db, maintenance

ROOT = Path(__file__).resolve().parents[1]
TABLES = ('material_export_control', 'material_export_jobs', 'material_export_transfers')
INDEXES = {'idx_material_revocation_active': ('is_deleted', 'id'),
           'idx_material_revocation_export': ('item_id', 'is_deleted', 'id', 'item_version')}


def apply():
    maintenance.require_offline()
    sql = (ROOT / 'shared/material_schema.sql').read_text()
    statements = [statement for statement in sql.split(';') if any(
        statement.strip().startswith(prefix+table) for table in TABLES
        for prefix in ('CREATE TABLE IF NOT EXISTS ', 'INSERT IGNORE INTO '))]
    if len(statements) != 4:
        raise RuntimeError('Export migration schema is incomplete')
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        cur.execute('SHOW INDEX FROM material_revocations')
        found = {}
        for row in cur.fetchall():
            found.setdefault(row['Key_name'], []).append((row['Seq_in_index'], row['Column_name']))
        for name, columns in INDEXES.items():
            if name in found and tuple(column for _, column in sorted(found[name])) != columns:
                raise RuntimeError('Material export revocation index drift; preserve source and backup')
        for statement in statements:
            cur.execute(statement)
        for name, columns in INDEXES.items():
            if name not in found:
                cur.execute('ALTER TABLE material_revocations ADD INDEX '+name+' ('+','.join(columns)+')')
    from shared.material_exports import require_ready
    require_ready()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    args = parser.parse_args()
    with maintenance.offline():
        manifest = maintenance.snapshot(args.backup_dir)
        before = maintenance.data_fingerprints()
        # This operational barrier is renewed by maintenance.offline itself;
        # its timestamps are intentionally live while business writers stop.
        before.pop('database_maintenance', None)
        apply()
        after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                                              order_by={name: row['order'] for name, row in before.items()})
        if before != after:
            raise RuntimeError('Original business data changed; keep backup and stop deployment')
        (args.backup_dir / 'export-verified.json').write_text(json.dumps({
            'original_data_preserved': True, 'backup_sha256': manifest['file_sha256']})+'\n')
    print('Material export schema installed; original rows and fields preserved')


if __name__ == '__main__':
    main()
