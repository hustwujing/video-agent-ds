"""Offline V6 storyboard tables. No old runtime format or online dual protocol."""
import argparse
import json
from pathlib import Path
import re

from shared import db, maintenance
from shared.settings import ROOT

TABLES = ('storyboard_tasks', 'storyboard_operations')
DISCOVERY = 'discovery_model_attempts'
COMMENTS = (('原素材发现任务', '原素材发现、参考分析或视频审片任务'),
            ('原素材发现或参考分析任务', '原素材发现、参考分析或视频审片任务'),
            ('responses/image_filter', 'responses/image_filter/reference_analysis/video_review'),
            ('responses/image_filter/reference_analysis', 'responses/image_filter/reference_analysis/video_review'))


def apply():
    maintenance.require_offline()
    statements = (ROOT / 'shared/schema.sql').read_text().split(';')
    definitions = {table: next(sql.strip() for sql in statements
                              if sql.strip().startswith('CREATE TABLE IF NOT EXISTS ' + table + ' ('))
                   for table in TABLES}
    checks = {**definitions, DISCOVERY: next(sql.strip() for sql in statements
              if sql.strip().startswith('CREATE TABLE IF NOT EXISTS ' + DISCOVERY + ' ('))}
    update_comments = False
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        # Validate all existing structures before any persistent DDL.
        for table, statement in checks.items():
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
                        sql = sql.replace('CREATE TEMPORARY TABLE', 'CREATE TABLE').replace('`' + expected + '`', '`' + table + '`')
                        if table == DISCOVERY:
                            for old, new in COMMENTS:
                                sql = sql.replace("COMMENT '" + old + "'", "COMMENT '" + new + "'")
                        return re.sub(r' AUTO_INCREMENT=\d+', '', sql)
                    if normalize(actual) != normalize(canonical):
                        raise RuntimeError('V6 storyboard schema drift; no persistent DDL applied: ' + table)
                    if table == DISCOVERY:
                        update_comments = any("COMMENT '" + old + "'" in actual for old, _ in COMMENTS)
                elif table == DISCOVERY:
                    raise RuntimeError('Original model ledger is missing; no persistent DDL applied')
            finally:
                cur.execute('DROP TEMPORARY TABLE ' + expected)
        for statement in definitions.values():
            cur.execute(statement)
        if update_comments:
            cur.execute("ALTER TABLE discovery_model_attempts "
                        "MODIFY job_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL "
                        "COMMENT '原素材发现、参考分析或视频审片任务', "
                        "MODIFY kind VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL "
                        "COMMENT 'responses/image_filter/reference_analysis/video_review'")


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
            raise RuntimeError('Original data changed; keep services stopped and restore the verified backup')
        (args.backup_dir / 'storyboard-migration.json').write_text(json.dumps({
            'original_data_preserved': True, 'backup_sha256': snapshot['file_sha256']}) + '\n')
    print('V6 storyboard tables verified; original data preserved')


if __name__ == '__main__':
    main()
