"""Offline only. Accept exact pre-reviewed layouts, preserve all original rows."""
import argparse
import hashlib
import json
from pathlib import Path
import re

from shared import db, maintenance
from shared.settings import ROOT


LAYOUTS = ROOT/'deploy/db-audit/sql_remediation_layouts.json'
RECEIPTS = 'conversation_create_receipts'
SEEDS = {
    'agent_model_policies': ('role', ('script_writer','storyboard','video_analysis','image','video')),
    'media_admission': ('resource', ('sandbox',)),
    'media_resource_usage': ('resource', ('sandbox',)),
    'media_queue_usage': ('category', ('image_generation','generation','editing','discovery')),
    'admission_audit_results': ('category', ('dialogue','generation','image_generation','editing','discovery','invalid')),
    'runtime_protocol_state': ('protocol', ('v4','research_selection_v1','reference_dispatch_v1',
                                             'catalog_selection_v1','design_review_v1')),
    **{table:('scope_key',('global',)) for table in (
        'director_model_capacity','model_gateway_capacity','director_queue_usage','admission_audit_control',
        'database_maintenance','material_release_state','material_search_index_state','material_export_control')}
}


def verify_protocol(cur):
    triggers = {}
    for statement in (ROOT/'shared/schema.sql').read_text().split(';'):
        match = re.fullmatch(r'CREATE TRIGGER IF NOT EXISTS (\w+) AFTER (\w+) ON (\w+) FOR EACH ROW\s+(.+)',
                             statement.strip(), re.S)
        if match:
            triggers[match[1]] = ('AFTER',match[2],match[3],match[4])
    cur.execute('SELECT TRIGGER_NAME,ACTION_TIMING,EVENT_MANIPULATION,EVENT_OBJECT_TABLE,ACTION_STATEMENT '
                'FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE() LIMIT 13')
    actual = {row['TRIGGER_NAME']:(row['ACTION_TIMING'],row['EVENT_MANIPULATION'],row['EVENT_OBJECT_TABLE'],
                                   row['ACTION_STATEMENT'].strip()) for row in cur.fetchall()}
    if len(triggers)!=12 or triggers!=actual:
        raise RuntimeError('Trigger definition drift, keep writers stopped')
    for table,(key,values) in SEEDS.items():
        where = " AND state='ready'" if table=='runtime_protocol_state' else ''
        cur.execute(f'SELECT {key} FROM {table} WHERE is_deleted=0 AND {key} IN %s'+where+' LIMIT %s',
                    (values,len(values)+1))
        if sorted(row[key] for row in cur.fetchall()) != sorted(values):
            raise RuntimeError('Missing or invalid initialization in '+table)


def plan(cur):
    maintenance.require_offline()
    verify_protocol(cur)
    layouts = json.loads(LAYOUTS.read_text())
    cur.execute('SHOW FULL TABLES WHERE Table_type=%s',('BASE TABLE',))
    tables = {next(iter(row.values())) for row in cur.fetchall()}
    commands = {}
    for name, layout in layouts.items():
        if not re.fullmatch('[a-z_0-9]+',name):
            raise RuntimeError('Invalid schema key')
        if name == RECEIPTS and name not in tables:
            commands[name] = next(s.strip() for s in (ROOT/'shared/schema.sql').read_text().split(';')
                                  if s.strip().startswith('CREATE TABLE IF NOT EXISTS '+name+' ('))
            continue
        if name not in tables:
            raise RuntimeError('Missing table '+name)
        cur.execute('SHOW CREATE TABLE `'+name+'`')
        definition = re.sub(r' AUTO_INCREMENT=\d+', '', cur.fetchone()['Create Table'])
        digest = hashlib.sha256(definition.encode()).hexdigest()
        if digest == layout['target']:
            continue
        if digest not in layout['upgrade']:
            raise RuntimeError('Unexpected schema drift in '+name)
        commands[name] = 'ALTER TABLE `'+name+'` '+', '.join(layout['upgrade'][digest])
        if name in {'material_examples','material_field_values','material_search_documents','material_search_index_builds'}:
            commands[name] += ', ALGORITHM=COPY'
    return commands


def apply(directory):
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        commands = plan(cur)
        if not commands:
            return []
        backup = maintenance.snapshot(directory)
        before = maintenance.data_fingerprints()
        before.pop('database_maintenance',None)
        for name, statement in commands.items():
            maintenance.require_offline()
            cur.execute(statement)
        if remaining := plan(cur):
            raise RuntimeError('Incomplete migration, keep writers stopped: '+','.join(remaining))
        after = maintenance.data_fingerprints(columns={t:r['columns'] for t,r in before.items()},
                                              order_by={t:r['order'] for t,r in before.items()})
        if before!=after:
            raise RuntimeError('Data fingerprint changed, keep writers stopped')
        return {'tables':list(commands),'verified':len(before),'backup_sha256':backup['file_sha256']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir',type=Path,required=True)
    args = parser.parse_args()
    with maintenance.offline():
        print(json.dumps(apply(args.backup_dir)))
