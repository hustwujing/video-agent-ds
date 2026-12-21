"""Offline only. Add task bucket identity and rebuild derived counters without replay."""
import argparse
from pathlib import Path

from shared import admission, db, maintenance, quota_buckets as buckets, v4_schema
from shared.media_queue import CATEGORIES
from shared.runtime_config import value

COLUMNS = (('turns', 'admission_bucket', '#00'), ('media_jobs', 'admission_bucket', '#00'),
           ('director_conversation_queue', 'run_bucket', 'run:00'))


def active(cur, category):
    if category is None:
        sql = "SELECT id FROM director_conversation_queue WHERE is_deleted=0 AND state='running'"
        limit = value('CLUSTER_DIRECTOR_CONCURRENCY')
        args = ()
    else:
        limit = value('QUEUE_' + category.upper() + '_LIMIT')
        if category == 'dialogue':
            sql = ("SELECT id FROM turns WHERE is_deleted=0 AND status IN ('queued','running') "
                   "AND source IN ('user','studio','copy','approval','interaction')")
            args = ()
        else:
            sql = ("SELECT id FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running') "
                   "AND admission_category=%s")
            args = (category,)
    cur.execute(sql + ' ORDER BY id LIMIT %s', (*args, limit+1))
    ids = [r['id'] for r in cur.fetchall()]
    if len(ids) > limit:
        raise RuntimeError('Active count exceeds new quota, keep original settings')
    return ids


def apply():
    maintenance.require_offline()
    definitions = v4_schema.trigger_definitions()
    with db.connect(autocommit=True) as conn, conn.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        groups = {cat: active(cur, cat) for cat in (None, 'dialogue', *CATEGORIES)}
        existing = v4_schema.read_media_triggers(cur)
        for name, row in existing.items():
            definition = definitions[name]
            old = definition.replace('OLD.admission_bucket', "''").replace('NEW.admission_bucket', "''")
            old = old.replace('ORDER BY category,owner_id DESC', 'ORDER BY category,owner_id')
            if not any(v4_schema.trigger_matches(row, name, sql) for sql in (old, definition)):
                raise RuntimeError('Unexpected admission trigger: ' + name)
        for table, column, default in COLUMNS:
            maintenance.check_authority()
            cur.execute("SELECT COLUMN_TYPE,COLUMN_DEFAULT,IS_NULLABLE FROM information_schema.columns "
                        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s LIMIT 1",
                        (table, column))
            row = cur.fetchone()
            if not row:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} VARCHAR(8) NOT NULL "
                            f"DEFAULT '{default}' COMMENT '原始配额桶', ALGORITHM=INSTANT")
            elif tuple(row.values()) != ('varchar(8)', default, 'NO'):
                raise RuntimeError('Unexpected bucket column: ' + table)
        for name in definitions:
            maintenance.check_authority()
            cur.execute('DROP TRIGGER IF EXISTS ' + name)
    # No application writes under the maintenance barrier. An interrupted run
    # can rebuild every bucket directly from the same authoritative active rows.
    with db.tx() as cur:
        for category, ids in groups.items():
            maintenance.check_authority()
            index = 2 if category is None else 0 if category == 'dialogue' else 1
            table, column, _ = COLUMNS[index]
            keys = buckets.DIRECTOR if category is None else buckets.ADMISSION
            for i, key in enumerate(keys):
                members = ids[i::buckets.WIDTH]
                for start in range(0, len(members), 256):
                    batch = members[start:start+256]
                    marks = ','.join(['%s']*len(batch))
                    cur.execute(f'UPDATE {table} SET {column}=%s,mtime=mtime WHERE id IN ({marks})',
                                (key, *batch))
                if category is None:
                    cur.execute("INSERT INTO director_queue_usage(scope_key,running_count) VALUES(%s,%s) "
                                "ON DUPLICATE KEY UPDATE running_count=VALUES(running_count),is_deleted=0",
                                (key, len(members)))
                else:
                    cur.execute("INSERT INTO queue_admission_usage(category,owner_id,active_count) VALUES(%s,%s,%s) "
                                "ON DUPLICATE KEY UPDATE active_count=VALUES(active_count),is_deleted=0",
                                (category, key, len(members)))
        cur.execute("UPDATE director_queue_usage SET is_deleted=1,running_count=0 WHERE scope_key='global' AND is_deleted=0")
        cur.execute("UPDATE queue_admission_usage SET active_count=0,is_deleted=1 WHERE owner_id='' AND is_deleted=0")
        buckets.verify(cur)
    with db.connect(autocommit=True) as conn, conn.cursor() as cur:
        for sql in definitions.values():
            maintenance.check_authority()
            cur.execute(sql)
        v4_schema.verify(cur, definitions)
    if not admission.audit():
        raise RuntimeError('Quota audit failed, keep writers stopped')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', required=True, type=Path)
    args = parser.parse_args()
    with maintenance.offline():
        maintenance.snapshot(args.backup_dir)
        apply()
