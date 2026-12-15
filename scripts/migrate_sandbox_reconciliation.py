"""Offline sandbox cleanup deadlines, preserving every pre-existing column."""
import argparse
import json
from pathlib import Path

from scripts.migrate_external_reconciliation import install_columns
from shared import db, maintenance
from shared.runtime_config import value

COLUMNS = {'sandbox_allocation_attempts': {
    'cleanup_receipt': 'json', 'cleanup_token': 'char(32)', 'unconfirmed_until': 'datetime(6)',
    'review_at': 'datetime(6)', 'review_reason': 'varchar(64)',
}}
INDEXES = {'sandbox_allocation_attempts': {'ix_allocation_review': ('review_at', 'id')}}


def apply():
    install_columns(COLUMNS, INDEXES)
    after = 0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT id FROM sandbox_allocation_attempts WHERE id>%s '
                        "AND state IN ('active','retiring') AND unconfirmed_until IS NULL "
                        'ORDER BY id LIMIT 500', (after,))
            rows = cur.fetchall()
            if not rows: break
            cur.executemany('UPDATE sandbox_allocation_attempts SET '
                            'unconfirmed_until=GREATEST(ctime+INTERVAL %s SECOND,'
                            'FROM_UNIXTIME(expires_at+%s)),mtime=mtime WHERE id=%s AND unconfirmed_until IS NULL',
                            [(value('SANDBOX_UNKNOWN_RELEASE_SECONDS'),
                              value('SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS'), row['id']) for row in rows])
            after = rows[-1]['id']


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--backup-dir',type=Path,required=True)
    args=parser.parse_args()
    with maintenance.offline():
        manifest=maintenance.snapshot(args.backup_dir)
        before=maintenance.data_fingerprints(); before.pop('database_maintenance',None)
        apply()
        after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                             order_by={name:row['order'] for name,row in before.items()})
        if before!=after: raise RuntimeError('Original sandbox data changed; keep services stopped')
        (args.backup_dir/'sandbox-reconciliation-verified.json').write_text(json.dumps(
            {'original_data_preserved':True,'backup_sha256':manifest['file_sha256']},indent=2)+'\n')
    print('Sandbox reconciliation installed; original data preserved')


if __name__=='__main__': main()
