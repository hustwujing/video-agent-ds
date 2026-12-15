"""Offline V4 migration. Preserves original authority; never replays user jobs."""
import argparse
import json
from pathlib import Path

from shared import db, maintenance, v4_schema
from shared.settings import ROOT
from scripts.migrate_final_protocol import authority_fingerprints, rebuild_projections


V4_CATEGORY_EXPRESSION = ("CASE WHEN kind='run_generation' THEN 'generation' "
                          "WHEN kind IN ('image_search','reference_discover') THEN 'discovery' ELSE 'editing' END")
V3_CATEGORY_EXPRESSION = "CASE WHEN kind='run_generation' THEN 'generation' ELSE 'editing' END"


def preflight_triggers(cur, definitions: dict[str, str]) -> None:
    cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                "AND TABLE_NAME='runtime_protocol_state' LIMIT 1")
    recovering = False
    if cur.fetchone():
        cur.execute("SELECT state FROM runtime_protocol_state WHERE protocol='v4' AND is_deleted=0 LIMIT 1")
        row = cur.fetchone()
        recovering = bool(row and row['state'] == 'migrating')
    existing = v4_schema.read_media_triggers(cur)
    for name, definition in definitions.items():
        legacy = definition.replace(",'interaction'", "")
        for scope in ('NEW', 'OLD'):
            legacy = legacy.replace(scope + '.admission_category',
                                    "IF(" + scope + ".kind='run_generation','generation','editing')")
        row = existing.get(name)
        if row is None and recovering:
            continue  # Explicit DDL interruption after DROP, before CREATE.
        if not any(v4_schema.trigger_matches(row, name, candidate) for candidate in (definition, legacy)):
            raise RuntimeError('Unknown or missing media trigger; migration refused: ' + name)


def install_discovery_structure(*, runtime_account=None) -> None:
    maintenance.require_offline()
    definitions = v4_schema.trigger_definitions()
    protocol_ddl = next(statement for statement in (ROOT / 'shared/schema.sql').read_text().split(';')
                        if statement.strip().startswith('CREATE TABLE IF NOT EXISTS runtime_protocol_state'))
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        current = v4_schema.normalized_expression(v4_schema.category_expression(cur))
        accepted = {v4_schema.normalized_expression(expression)
                    for expression in (V3_CATEGORY_EXPRESSION, V4_CATEGORY_EXPRESSION, v4_schema.CATEGORY_EXPRESSION)}
        if current not in accepted:
            raise RuntimeError('Unknown media category expression; migration refused')
        preflight_triggers(cur, definitions)
        cur.execute(protocol_ddl)
        cur.execute("INSERT INTO runtime_protocol_state(protocol,state) VALUES('v4','migrating') "
                    "ON DUPLICATE KEY UPDATE state='migrating',is_deleted=0")
        for statement in (ROOT / 'shared/schema.sql').read_text().split(';'):
            if any(statement.strip().startswith('CREATE TABLE IF NOT EXISTS ' + table) for table in
                   ('discovery_model_attempts','interaction_gates','interaction_receipts','creative_plans','generation_plans')):
                cur.execute(statement)
        from scripts.migrate_media_domains import install
        install(cur)
        if current != v4_schema.normalized_expression(v4_schema.CATEGORY_EXPRESSION):
            cur.execute('ALTER TABLE media_jobs MODIFY COLUMN admission_category VARCHAR(16) '
                        'GENERATED ALWAYS AS (' + v4_schema.CATEGORY_EXPRESSION + ') STORED')
        cur.execute("SELECT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() "
                    "AND TABLE_NAME='queue_admission_usage' AND INDEX_NAME='idx_queue_admission_nonzero' LIMIT 1")
        if not cur.fetchone():
            cur.execute('ALTER TABLE queue_admission_usage ADD INDEX idx_queue_admission_nonzero(active_count,category,owner_id)')
        for name, definition in definitions.items():
            maintenance.check_authority()
            cur.execute('DROP TRIGGER IF EXISTS `' + name + '`')
            cur.execute(definition)
        v4_schema.install_trigger_reader(cur, runtime_account=runtime_account)
        cur.execute("INSERT INTO media_queue_usage(category,running_count,is_deleted) VALUES('discovery',0,0) "
                    "ON DUPLICATE KEY UPDATE is_deleted=0")
        v4_schema.verify_offline_v4_stage(cur, definitions)


def rebuild_admission() -> None:
    maintenance.require_offline()
    # Offline scans only: all writers are excluded. Keep historical projection
    # identities and audit fields; only the derived counts/categories change.
    with db.tx() as cur:
        cur.execute("UPDATE queue_admission_usage SET active_count=0 "
                    "WHERE category IN ('image_generation','generation','editing','discovery')")
        for owner in ('owner_id', "''"):
            cur.execute('INSERT INTO queue_admission_usage(category,owner_id,active_count) '
                        'SELECT admission_category,' + owner + ',COUNT(*) FROM media_jobs '
                        "WHERE is_deleted=0 AND status IN ('queued','running') "
                        'GROUP BY admission_category' + (',owner_id' if owner == 'owner_id' else '') +
                        ' ON DUPLICATE KEY UPDATE active_count=VALUES(active_count)')


def original_fingerprints():
    # Domain is additive migration metadata. Exclude it from the original-data
    # digest so recovery after ADD COLUMN but before backfill remains possible.
    original = {table: row for table, row in authority_fingerprints().items() if table not in {'creative_plans','generation_plans'}}
    added={'media_jobs':{'generation_domain'},'approvals':{'consumed_job_id'}}
    columns={table: [name for name in row['columns'] if name not in added.get(table,set())]
             for table,row in original.items()}
    return authority_fingerprints(columns=columns,order_by={table:row['order'] for table,row in original.items()})


def apply(*, store=None, runtime_account=None) -> dict:
    maintenance.require_offline()
    before = original_fingerprints()
    install_discovery_structure(runtime_account=runtime_account)
    # Historical SQL bounds belong to this stage; V6 migrations run outside
    # both original-column fingerprint scopes and cannot be declared ready here.
    from scripts.migrate_sql_bounds import apply as migrate_sql_bounds
    migrate_sql_bounds()
    from scripts.backfill_v4_scripts import backfill
    creative = backfill(store=store)
    rebuild_admission()
    rebuild_projections()
    from shared import admission
    if not admission.audit():
        raise RuntimeError('V4 admission projection differs from authority; keep writers stopped')
    after = authority_fingerprints(columns={table: row['columns'] for table, row in before.items()},
                                   order_by={table: row['order'] for table, row in before.items()})
    if before != after:
        raise RuntimeError('V4 authority digest changed; keep writers stopped and preserve backup')
    with db.tx() as cur:
        cur.execute("UPDATE runtime_protocol_state SET state='ready' WHERE protocol='v4' AND state='migrating' AND is_deleted=0")
        if cur.rowcount != 1:
            raise RuntimeError('V4 migration completion fence was lost')
    with db.tx() as cur:
        v4_schema.verify_offline_v4_stage(cur, v4_schema.trigger_definitions(), completed=True)
    return creative


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    parser.add_argument('--runtime-user', required=True, help='Existing DML account; grants only EXECUTE on the fixed metadata reader')
    parser.add_argument('--runtime-host', default='%')
    args = parser.parse_args()
    with maintenance.offline():
        manifest = maintenance.snapshot(args.backup_dir)
        before = original_fingerprints()
        creative = apply(runtime_account=(args.runtime_user, args.runtime_host))
        after = authority_fingerprints(columns={table: row['columns'] for table, row in before.items()},
                                       order_by={table: row['order'] for table, row in before.items()})
        if before != after:
            raise RuntimeError('V4 authority digest changed; keep writers stopped and preserve backup')
        (args.backup_dir / 'v4-verified.json').write_text(json.dumps({
            'migration_scope': 'historical_v4', 'current_runtime_ready_verified': False,
            'original_data_preserved': True, 'backup_sha256': manifest['file_sha256'],
            'row_counts': manifest['counts'],
            'creative_metadata': creative,
        }, indent=2) + '\n')
    print('Historical V4 stage verified; original authority preserved; current runtime readiness not verified. Backup:', args.backup_dir)


if __name__ == '__main__':
    main()
