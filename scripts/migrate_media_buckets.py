"""Stopped writers only. Preserve media jobs, leases and external identities."""
import argparse
from pathlib import Path

from shared import db, maintenance, quota_buckets as buckets
from shared.runtime_config import value

LAYOUTS = (('media_queue_usage', 'category', 'running_count'),
           ('media_resource_usage', 'resource', 'active_count'))


def layout(cur):
    for table, column in (('media_jobs', 'execution_bucket'), ('media_jobs', 'sandbox_bucket'),
                          *((t, 'bucket') for t, _, _ in LAYOUTS)):
        maintenance.check_authority()
        cur.execute('SELECT COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT FROM information_schema.columns '
                    'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s LIMIT 1', (table, column))
        row = cur.fetchone()
        if not row:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} TINYINT UNSIGNED NOT NULL "
                        "DEFAULT 0 COMMENT '逻辑配额桶 0 至 15', ALGORITHM=INSTANT")
        elif tuple(row.values()) != ('tinyint unsigned', 'NO', '0'):
            raise RuntimeError('Unexpected quota column: ' + table + '.' + column)
    for table, key, _ in LAYOUTS:
        maintenance.check_authority()
        cur.execute('SELECT COLUMN_NAME FROM information_schema.statistics WHERE TABLE_SCHEMA=DATABASE() '
                    'AND TABLE_NAME=%s AND INDEX_NAME=%s AND NON_UNIQUE=0 ORDER BY SEQ_IN_INDEX LIMIT 3',
                    (table, 'uk_' + table))
        cols = [r['COLUMN_NAME'] for r in cur.fetchall()]
        if cols == [key]:
            cur.execute(f'ALTER TABLE {table} DROP INDEX uk_{table}, ADD UNIQUE INDEX uk_{table}({key},bucket)')
        elif cols != [key, 'bucket']:
            raise RuntimeError('Unexpected quota index: ' + table)


def members(cur):
    maintenance.require_offline()
    groups = {}
    for scope in buckets.MEDIA_LIMITS:
        maintenance.check_authority()
        limit = buckets.media_limit(scope) or value('QUEUE_EDITING_LIMIT')
        if scope == 'sandbox':
            branches = [f"(SELECT pk_id,sandbox_bucket AS bucket FROM media_jobs FORCE INDEX({idx}) "
                        f"WHERE is_deleted=0 AND {condition} AND kind IN ('agent_edit','edit_script') LIMIT %s)"
                        for idx, condition in (('ix_media_claim', "status='running'"),
                                               ('ix_media_cleanup', "phase='cleanup' AND status<>'running'"))]
            cur.execute(' UNION ALL '.join(branches), (limit+1, limit+1))
        else:
            cur.execute("SELECT pk_id,execution_bucket AS bucket FROM media_jobs FORCE INDEX(ix_media_admission_age) "
                        "WHERE admission_category=%s AND status='running' AND is_deleted=0 LIMIT %s", (scope, limit+1))
        rows = sorted(cur.fetchall(), key=lambda r: r['pk_id'])
        if len(rows) > limit:
            raise RuntimeError('Active media exceeds configured capacity: ' + scope)
        groups[scope] = rows
    return groups


def audit(cur):
    recorded = buckets.media_counts(cur)
    for scope, rows in members(cur).items():
        expected = dict.fromkeys(buckets.MEDIA_KEYS, 0)
        for row in rows:
            expected[row['bucket']] += 1
        if recorded[scope] != expected:
            raise RuntimeError('Media usage mismatch: ' + scope)


def rebuild(cur, *, balance=False):
    for scope, rows in members(cur).items():
        resource = scope == 'sandbox'
        table, key, count = LAYOUTS[int(resource)]
        column = 'sandbox_bucket' if resource else 'execution_bucket'
        usage = dict.fromkeys(buckets.MEDIA_KEYS, 0)
        for i, row in enumerate(rows):
            bucket = i % buckets.WIDTH if balance else row['bucket']
            if row['bucket'] != bucket:
                maintenance.check_authority()
                cur.execute(f'UPDATE media_jobs SET {column}=%s,mtime=mtime WHERE pk_id=%s AND is_deleted=0',
                            (bucket, row['pk_id']))
                if cur.rowcount != 1:
                    raise RuntimeError('Media authority changed')
            usage[bucket] += 1
        cur.executemany(f'INSERT INTO {table}({key},bucket,{count}) VALUES(%s,%s,%s) '
                        f'ON DUPLICATE KEY UPDATE {count}=VALUES({count}),is_deleted=0',
                        [(scope, k, v) for k, v in usage.items()])
    audit(cur)
    maintenance.check_authority()


def apply():
    maintenance.require_offline()
    with db.connect(autocommit=True) as conn, conn.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        layout(cur)
    with db.tx() as cur:
        rebuild(cur, balance=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    with maintenance.offline():
        maintenance.snapshot(parser.parse_args().backup_dir)
        apply()
