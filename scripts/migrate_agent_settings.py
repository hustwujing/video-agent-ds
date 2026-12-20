"""Offline settings schema install; requires stopped writers and a verified backup."""
import argparse
import json
from pathlib import Path
import re

from shared import agent_policy, db, maintenance
from shared.settings import ROOT


TABLES = ('agent_model_policies', 'conversation_agent_settings',
          'agent_prompt_profiles', 'agent_settings_receipts')


def matches_layout(table, actual, expected):
    """Accept only canonical or the observed, fully specified pre-TODOs layout."""
    if actual == expected:
        return True
    if table == 'approvals':
        # The original online upgrade appended consumed_job_id after mtime.
        # Construct an alternative expectation. Never strip facts from the live DDL.
        consumed = "  `consumed_job_id` char(32) DEFAULT NULL COMMENT '一次消费绑定的原媒体任务',\n"
        primary = "  PRIMARY KEY (`pk_id`),"
        fields = (
            ("  `pk_id` bigint NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',",
             "  `pk_id` bigint NOT NULL AUTO_INCREMENT,"),
            ("  `dedupe_key` char(64) NOT NULL COMMENT '同一确认请求的幂等业务键',",
             "  `dedupe_key` char(64) NOT NULL,"),
            (consumed, ''), (primary, consumed + primary),
        )
    elif table == 'material_search_index_builds':
        retired = "  KEY `idx_material_build_retired` (`state`,`is_deleted`,`retired_at`,`id`)"
        modified = "  KEY `idx_material_search_build_mtime` (`mtime`,`id`)"
        fields = ((retired + ',\n' + modified, modified + ',\n' + retired),)
    else:
        return False
    for old, new in fields:
        if expected.count(old) != 1:
            return False
        expected = expected.replace(old, new, 1)
    return actual == expected


def install_tables(tables, *, appended_columns=None, appended_indexes=None, modified_columns=None):
    """Validate every supplied definition before persistent DDL; fixed caller allowlist."""
    maintenance.require_offline()
    statements = ((ROOT / 'shared/schema.sql').read_text() + '\n' +
                  (ROOT / 'shared/material_schema.sql').read_text()).split(';')
    definitions = {}
    for table in tables:
        if not re.fullmatch('[a-z_]+', table):
            raise RuntimeError('Invalid migration table allowlist')
        candidates = [sql[match.start():].strip() for sql in statements
                      if (match := re.search(r'^CREATE TABLE IF NOT EXISTS ' + table + r' \(', sql, re.M))]
        if len(candidates) != 1:
            raise RuntimeError('Missing or duplicated canonical schema; no persistent DDL applied: ' + table)
        definitions[table] = candidates[0]
    appended_columns = appended_columns or {}
    appended_indexes = appended_indexes or {}
    modified_columns = modified_columns or {}
    changes = [set(appended_columns),set(appended_indexes),set(modified_columns)]
    if any(changes[i]&changes[j] for i in range(3) for j in range(i)):
        raise RuntimeError('Combined index/column migration needs an explicit legacy schema')
    if set().union(*changes)-set(tables):
        raise RuntimeError('Migration change is outside the table allowlist')
    upgrades = []
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        for table, statement in definitions.items():
            expected = 'expected_' + table
            cur.execute(statement.replace('CREATE TABLE IF NOT EXISTS ' + table,
                'CREATE TEMPORARY TABLE ' + expected, 1))
            try:
                cur.execute('SHOW CREATE TABLE ' + expected)
                canonical = cur.fetchone()['Create Table']
                cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES '
                    'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s', (table,))
                if cur.fetchone():
                    cur.execute('SHOW CREATE TABLE ' + table)
                    actual = cur.fetchone()['Create Table']
                    def normalize(sql):
                        sql = sql.replace('CREATE TEMPORARY TABLE', 'CREATE TABLE')
                        sql = sql.replace('`' + expected + '`', '`' + table + '`')
                        return re.sub(r' AUTO_INCREMENT=\d+', '', sql)
                    if not matches_layout(table, normalize(actual), normalize(canonical)):
                        addition = appended_columns.get(table)
                        index_addition = appended_indexes.get(table)
                        modification = modified_columns.get(table)
                        upgrade = None
                        if addition:
                            column = addition.split()[0]
                            if not re.fullmatch(r'[a-z_]+', column):
                                raise RuntimeError('Invalid migration column')
                            cur.execute('ALTER TABLE ' + expected + ' DROP COLUMN ' + column)
                            cur.execute('SHOW CREATE TABLE ' + expected)
                            legacy = cur.fetchone()['Create Table']
                            upgrade='ALTER TABLE ' + table + ' ADD COLUMN ' + addition
                        elif index_addition:
                            if not re.fullmatch(r"[a-z_]+ \([a-z_,]+\)(?: COMMENT '[一-龥]+')?",index_addition):
                                raise RuntimeError('Invalid migration index')
                            cur.execute('ALTER TABLE ' + expected + ' DROP INDEX ' + index_addition.split()[0])
                            cur.execute('SHOW CREATE TABLE ' + expected)
                            legacy = cur.fetchone()['Create Table']
                            upgrade='ALTER TABLE ' + table + ' ADD INDEX ' + index_addition
                        elif modification:
                            old_column,new_column=modification
                            column=old_column.split()[0]
                            if not re.fullmatch(r'[a-z_]+',column) or new_column.split()[0]!=column:
                                raise RuntimeError('Invalid migration column replacement')
                            # Both definitions come from the caller's fixed migration
                            # contract. The full legacy table must match, not just type.
                            cur.execute('ALTER TABLE '+expected+' MODIFY COLUMN '+old_column)
                            cur.execute('SHOW CREATE TABLE '+expected)
                            legacy=cur.fetchone()['Create Table']
                            cur.execute('ALTER TABLE '+expected+' MODIFY COLUMN '+new_column)
                            cur.execute('SHOW CREATE TABLE '+expected)
                            if normalize(cur.fetchone()['Create Table'])!=normalize(canonical):
                                raise RuntimeError('Column replacement differs from canonical schema')
                            upgrade='ALTER TABLE '+table+' MODIFY COLUMN '+new_column
                        if not upgrade or not matches_layout(table, normalize(actual), normalize(legacy)):
                            raise RuntimeError('Settings schema drift; no persistent DDL applied: ' + table)
                        upgrades.append(upgrade)
            finally:
                cur.execute('DROP TEMPORARY TABLE ' + expected)
        # DDL can commit implicitly. All existing tables passed the preflight
        # above; interruption here leaves writers stopped for an exact rerun.
        for statement in definitions.values():
            cur.execute(statement)
        for statement in upgrades:
            cur.execute(statement)


def initialize_policies():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.executemany('INSERT IGNORE INTO agent_model_policies(role) VALUES(%s)',
                        [(role,) for role in agent_policy.ROLES])
        cur.execute('SELECT role,is_deleted FROM agent_model_policies ORDER BY role LIMIT 6')
        rows = cur.fetchall()
        if len(rows) != len(agent_policy.ROLES) or any(row['is_deleted'] for row in rows):
            raise RuntimeError('Settings policy initialization is inconsistent; keep writers stopped')
        if {row['role'] for row in rows} != set(agent_policy.ROLES):
            raise RuntimeError('Settings policy roles are inconsistent; keep writers stopped')


def apply():
    install_tables(TABLES)
    initialize_policies()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    args = parser.parse_args()
    with maintenance.offline():
        snapshot = maintenance.snapshot(args.backup_dir)
        before = maintenance.data_fingerprints()
        before.pop('database_maintenance', None)
        apply()
        after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
            order_by={name: row['order'] for name, row in before.items()})
        if before != after:
            raise RuntimeError('Original data changed; keep writers stopped and retain the verified backup')
        (args.backup_dir / 'agent-settings-migration.json').write_text(json.dumps({
            'original_data_preserved': True, 'backup_sha256': snapshot['file_sha256']}) + '\n')
    print('Agent settings tables verified; original data preserved; full TODOs migration is still required')


if __name__ == '__main__':
    main()
