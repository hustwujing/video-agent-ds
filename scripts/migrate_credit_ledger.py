"""Validate the six direct-media tables. Only --apply persists changes, with writers stopped."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from shared import db, maintenance
from shared.settings import ROOT
from shared.v4_schema import TRIGGER_READER


SOURCES = {
    'credit_schema.sql': ('credit_accounts', 'credit_orders', 'credit_order_items', 'credit_transactions'),
    'provider_cost_schema.sql': ('provider_cost_events',),
    'direct_execution_schema.sql': ('direct_execution_bindings',),
}
TABLES = tuple(name for names in SOURCES.values() for name in names)
REQUIRED = ('database_maintenance', 'runtime_protocol_state', 'accounts', 'conversations', 'turns',
            'approvals', 'media_jobs', 'media_admission', 'provider_attempts', 'sandbox_allocation_attempts')
# Conservative existence probes include archived identities and use only leading index parts.
PROBES = {
    'turns': "SELECT 1 FROM turns WHERE status IN ('queued','running') LIMIT 1",
    'media': "SELECT 1 FROM media_jobs WHERE status IN ('queued','running') LIMIT 1",
    'leases': "SELECT 1 FROM conversations WHERE lease_until>NOW(6) LIMIT 1",
    'provider': "SELECT 1 FROM provider_attempts WHERE state IN ('submitting','accepted','unknown') LIMIT 1",
    'sandbox': "SELECT 1 FROM sandbox_allocation_attempts WHERE state IN ('active','retiring') LIMIT 1",
}
SHADOW = r'xiaobai_claim_check_cr_[0-9a-f]{18}'


def definitions():
    result = {}
    for filename, tables in SOURCES.items():
        statements = (ROOT / 'shared' / filename).read_text().split(';')
        for table, sql in zip(tables, (s.strip() for s in statements if s.strip()), strict=True):
            if not sql.startswith('CREATE TABLE ' + table + ' ('):
                raise RuntimeError('Unexpected credit migration source: ' + filename)
            result[table] = sql
    return result


def _authority(cur):
    maintenance.require_offline()
    cur.execute("""SELECT 1 FROM database_maintenance WHERE scope_key='global' AND is_deleted=0
                   AND state='blocked' AND lease_token IS NOT NULL AND expires_at>NOW(6) LIMIT 1""")
    if not cur.fetchone():
        raise RuntimeError('Offline barrier lost')


def _admin(cur):
    # Global metadata visibility is required for a complete dump and client drain.
    cur.execute("""SELECT PRIVILEGE_TYPE FROM information_schema.USER_PRIVILEGES
                   WHERE GRANTEE=CONCAT(QUOTE(SUBSTRING_INDEX(CURRENT_USER(),'@',1)),
                                        '@',QUOTE(SUBSTRING_INDEX(CURRENT_USER(),'@',-1))) LIMIT 128""")
    privileges = {row['PRIVILEGE_TYPE'] for row in cur.fetchall()}
    needed = {'PROCESS', 'SELECT', 'EVENT', 'TRIGGER', 'CREATE TEMPORARY TABLES', 'CREATE',
              'DROP', 'INSERT', 'UPDATE', 'CREATE ROUTINE', 'ALTER'}
    cur.execute('SELECT @@log_bin AND NOT @@log_bin_trust_function_creators AS restricted')
    if cur.fetchone()['restricted']:
        needed.add('SUPER')
    if needed - privileges:
        raise RuntimeError('Maintenance privileges missing: ' + ', '.join(sorted(needed - privileges)))


def _metadata(cur):
    cur.execute("SELECT 1 FROM information_schema.VIEWS WHERE TABLE_SCHEMA=DATABASE() LIMIT 1")
    if cur.fetchone():
        raise RuntimeError('Snapshot does not support views')
    cur.execute("SELECT 1 FROM information_schema.EVENTS WHERE EVENT_SCHEMA=DATABASE() LIMIT 1")
    if cur.fetchone():
        raise RuntimeError('Snapshot does not support scheduled events')
    cur.execute("""SELECT ROUTINE_NAME,ROUTINE_TYPE,ROUTINE_DEFINITION,SECURITY_TYPE,DEFINER
                   FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE() LIMIT 2""")
    routines = cur.fetchall()
    if any(r['ROUTINE_NAME'] != TRIGGER_READER or r['ROUTINE_TYPE'] != 'PROCEDURE'
           or not r['ROUTINE_DEFINITION'] for r in routines):
        raise RuntimeError('Unknown or unreadable routine')
    cur.execute("""SELECT TRIGGER_NAME,EVENT_MANIPULATION,EVENT_OBJECT_TABLE,ACTION_TIMING,
                          ACTION_ORDER,ACTION_STATEMENT,DEFINER
                   FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE()
                   ORDER BY TRIGGER_NAME LIMIT 257""")
    triggers = cur.fetchall()
    if len(triggers) > 256 or any(t['EVENT_OBJECT_TABLE'] in TABLES for t in triggers):
        raise RuntimeError('Unexpected trigger set')
    return db.fingerprint([routines, triggers])


_BINDINGS = 'direct_execution_bindings'


def _policy_columns(sql):
    pieces = tuple(line.strip().rstrip(',') for line in sql.splitlines()
                   if line.strip().startswith(('policy_refusal ', 'KEY ix_direct_policy_refusal(')))
    if len(pieces) != 2:
        raise RuntimeError('Review policy DDL before migrating')
    return pieces


def _check_table(cur, name, sql, present):
    tmp = 'expected_' + name
    cur.execute(sql.replace('CREATE TABLE ' + name, 'CREATE TEMPORARY TABLE ' + tmp, 1))
    try:
        cur.execute('SHOW CREATE TABLE ' + tmp)
        expected = cur.fetchone()['Create Table'].replace('CREATE TEMPORARY TABLE', 'CREATE TABLE', 1)
        expected = expected.replace(tmp, name)  # Also undo generated CHECK names.
        if present:
            cur.execute('SHOW CREATE TABLE ' + name)
            actual = re.sub(r'(?<=\) ENGINE=InnoDB) AUTO_INCREMENT=[0-9]+', '', cur.fetchone()['Create Table'])
            if actual != expected:
                raise RuntimeError('Credit schema drift: ' + name)
        return expected
    finally:
        cur.execute('DROP TEMPORARY TABLE ' + tmp)


def preflight(*, verify=False):
    """Connection-local DDL only. Report outstanding work without publishing identities."""
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        _admin(cur)
        names = REQUIRED + TABLES
        cur.execute("SELECT TABLE_NAME,ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                    "AND TABLE_NAME IN (" + ','.join(['%s'] * len(names)) + ") LIMIT %s", (*names, len(names)+1))
        found = set()
        for row in cur.fetchall():
            if row['ENGINE'] != 'InnoDB' or row['TABLE_NAME'] not in names:
                raise RuntimeError('Unexpected engine, object type or table name')
            found.add(row['TABLE_NAME'])
        if not found.issuperset(REQUIRED):
            raise RuntimeError('Incomplete host schema')
        cur.execute("SELECT 1 FROM database_maintenance WHERE scope_key='global' AND is_deleted=0 LIMIT 1")
        if not cur.fetchone():
            raise RuntimeError('Missing maintenance scope')
        cur.execute("SELECT 1 FROM runtime_protocol_state WHERE protocol='v4' AND state='ready' AND is_deleted=0 LIMIT 1")
        if not cur.fetchone():
            raise RuntimeError('V4 host schema not ready')
        metadata = _metadata(cur)
        statements = definitions()
        canonical = {}
        upgrade_policy = False
        for table, sql in statements.items():
            if table == _BINDINGS and table in found:
                cur.execute("""SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE()
                               AND TABLE_NAME=%s AND COLUMN_NAME='policy_refusal' LIMIT 1""", (table,))
                if not cur.fetchone() and not verify:
                    # Prelaunch only. Never infer historical moderation from editable plans.
                    old = sql
                    for part in _policy_columns(sql):
                        old = old.replace('  ' + part + ',\n', '')
                    _check_table(cur, table, old, True)
                    cur.execute('SELECT 1 FROM direct_execution_bindings LIMIT 1')
                    if cur.fetchone():
                        raise RuntimeError('Cannot upgrade populated prelaunch bindings')
                    upgrade_policy = True
            canonical[table] = _check_table(cur, table, sql, table in found and not (
                table == _BINDINGS and upgrade_policy))
        missing = [t for t in TABLES if t not in found]
        if missing and verify:
            raise RuntimeError('Missing credit tables: ' + ', '.join(missing))
        if missing:
            for table in TABLES:
                if table in found:
                    cur.execute('SELECT 1 FROM ' + table + ' LIMIT 1')
                    if cur.fetchone():
                        raise RuntimeError('Partial credit schema contains data. Investigate before repair.')
        active = {}
        for key, sql in PROBES.items():
            cur.execute(sql)
            active[key] = bool(cur.fetchone())
    return dict(missing=missing, upgrade_policy=upgrade_policy, schema_sha256=db.fingerprint(canonical), ddl_sha256=db.fingerprint(statements),
                objects_sha256=metadata, outstanding=active)


def _proof(*, created=()):
    # Include conversation control fields as well. Only the barrier heartbeat changes.
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute("""SELECT TABLE_NAME,COLUMN_NAME FROM information_schema.COLUMNS
                       WHERE TABLE_SCHEMA=DATABASE() AND EXTRA NOT LIKE '%VIRTUAL GENERATED%'
                       AND EXTRA NOT LIKE '%STORED GENERATED%' ORDER BY TABLE_NAME,ORDINAL_POSITION LIMIT 8193""")
        rows = cur.fetchall()
    if len(rows) > 8192:
        raise RuntimeError('Schema exceeds reviewed fingerprint budget')
    columns = {}
    for row in rows:
        columns.setdefault(row['TABLE_NAME'], []).append(row['COLUMN_NAME'])
    fingerprints = maintenance.data_fingerprints(columns=columns)
    if fingerprints.keys() != columns.keys() or any(not f['order'] for f in fingerprints.values()):
        raise RuntimeError('Incomplete or unordered backup fingerprint')
    counts = {t: f['count'] for t, f in fingerprints.items()}
    fingerprints.pop('database_maintenance')
    # Verified separately against exact source/target DDL. An empty table has
    # the same business contents before and after an additive column change.
    if _BINDINGS in fingerprints and counts[_BINDINGS] == 0:
        fingerprints[_BINDINGS].pop('columns')
    for name in created:
        if fingerprints.pop(name)['count']:
            raise RuntimeError('New credit table already populated')
    return db.fingerprint(fingerprints), counts


def _structure(plan):
    # An active lease can expire between snapshot, restore and verification.
    return {k: v for k, v in plan.items() if k != 'outstanding'}


def _restore(directory, expected_data, expected_schema):
    """Called only in a clean subprocess. The source heartbeat keeps its own environment."""
    database = os.environ['XIAOBAI_DB_NAME']
    if not re.fullmatch(SHADOW, database) or json.loads((directory/'manifest.json').read_text())['database'] == database:
        raise RuntimeError('Invalid rehearsal target')
    with maintenance.offline(test_database=True):
        maintenance.restore_into_empty(directory)
        restored, _ = _proof()
        if restored != expected_data or db.fingerprint(_structure(preflight())) != expected_schema:
            raise RuntimeError('Isolated restore mismatch')
    (directory/'restore.sha256').write_text(restored + '\n')


def _rehearse(directory, data, plan):
    database = 'xiaobai_claim_check_cr_' + db.ident()[:18]
    if not re.fullmatch(SHADOW, database):
        raise RuntimeError('Invalid temporary database identity')
    (directory/'rehearsal-target.txt').write_text(database + '\n')
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        _authority(cur)
        cur.execute('CREATE DATABASE `' + database + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        try:
            subprocess.run([sys.executable, '-c',
                            'import sys; from pathlib import Path; from scripts.migrate_credit_ledger import _restore; '
                            '_restore(Path(sys.argv[1]), *sys.argv[2:])',
                            str(directory.resolve()), data, db.fingerprint(_structure(plan))],
                           cwd=ROOT, env={**os.environ, 'XIAOBAI_DB_NAME': database},
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=3600)
        except subprocess.SubprocessError:
            raise RuntimeError('Isolated restore failed. Preserve backup and inspect maintenance state.') from None
        finally:
            cur.execute('DROP DATABASE `' + database + '`')
    restored = (directory/'restore.sha256').read_text().strip()
    if restored != data:
        raise RuntimeError('Incomplete restore evidence')
    return restored


def apply(directory):
    maintenance.require_offline()
    plan = preflight()
    old_mask = os.umask(0o077)
    try:
        manifest = maintenance.snapshot(directory)
    finally:
        os.umask(old_mask)
    if manifest != json.loads((directory/'manifest.json').read_text()):
        raise RuntimeError('Backup manifest changed')
    with gzip.open(directory/'database.jsonl.gz', 'rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != manifest['logical_sha256']:
            raise RuntimeError('Backup logical digest mismatch')
    before, counts = _proof()
    if counts != manifest['counts']:
        raise RuntimeError('Backup row counts changed')
    restored = _rehearse(directory, before, plan)
    statements = definitions()
    if _structure(preflight()) != _structure(plan) or db.fingerprint(statements) != plan['ddl_sha256']:
        raise RuntimeError('Migration plan changed')
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        if plan['upgrade_policy']:
            _authority(cur)
            column, index = _policy_columns(statements[_BINDINGS])
            cur.execute('ALTER TABLE direct_execution_bindings ADD COLUMN ' + column +
                        ' AFTER result_ref, ADD ' + index)
        for table in plan['missing']:
            _authority(cur)
            cur.execute(statements[table])
    actual = preflight(verify=True)
    after, _ = _proof(created=plan['missing'])
    if after != before or _structure(actual) != {**_structure(plan), 'missing': [], 'upgrade_policy': False}:
        raise RuntimeError('Original data or schema changed. Keep services stopped.')
    maintenance.require_offline()
    report = dict(**actual, outstanding_before=plan['outstanding'], created=plan['missing'],
                  upgraded_policy=plan['upgrade_policy'], backup_sha256=manifest['file_sha256'],
                  before_sha256=before, restored_sha256=restored, after_sha256=after)
    (directory/'credit-migration.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--preflight', action='store_true', help='report missing tables and outstanding work')
    action.add_argument('--verify', action='store_true', help='fail unless all six tables match')
    action.add_argument('--apply', action='store_true', help='offline backup, restore rehearsal and additive DDL')
    parser.add_argument('--backup-dir', type=Path, help='new private directory on a data disk')
    args = parser.parse_args()
    if args.apply != bool(args.backup_dir):
        parser.error('--backup-dir is required exclusively with --apply')
    if not os.environ.get('XIAOBAI_DB_NAME'):
        parser.error('Set XIAOBAI_DB_NAME explicitly for maintenance')
    if args.apply:
        with maintenance.offline():
            report = apply(args.backup_dir)
    else:
        report = preflight(verify=args.verify)
    print(json.dumps(report, sort_keys=True))


if __name__ == '__main__':
    main()
