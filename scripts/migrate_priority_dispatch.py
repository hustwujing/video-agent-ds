"""Offline additive priority migration; preserves all original columns and rows."""
import argparse
import json
from pathlib import Path

from shared import db, maintenance
from shared.runtime_config import value


COLUMNS = {
    'accounts': {
        'message_priority': "TINYINT NOT NULL DEFAULT 0 COMMENT '消息优先等级0普通1高优'",
        'priority_version': "BIGINT NOT NULL DEFAULT 0 COMMENT '优先等级版本'",
    },
    'turns': {
        'queue_class': "TINYINT NOT NULL DEFAULT 0 COMMENT '缓存判级0普通1优先'",
        'priority_reason': "VARCHAR(32) NOT NULL DEFAULT 'normal' COMMENT '缓存判级原因'",
    },
    'director_conversation_queue': {
        'is_priority': "TINYINT NOT NULL DEFAULT 0 COMMENT '会话有效类别'",
    },
    'director_owner_queue': {
        'priority_ready_count': "BIGINT NOT NULL DEFAULT 0 COMMENT '优先ready会话数'",
        'priority_eligible': "TINYINT NOT NULL DEFAULT 0 COMMENT '优先可领取'",
        'normal_eligible': "TINYINT NOT NULL DEFAULT 0 COMMENT '普通可领取'",
    },
}
from shared.priority_schema import INDEXES


def apply():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection, connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        for table, definitions in COLUMNS.items():
            cur.execute('SHOW COLUMNS FROM `'+table+'`')
            found = {row['Field'] for row in cur.fetchall()}
            for column, definition in definitions.items():
                if column not in found:
                    cur.execute('ALTER TABLE `'+table+'` ADD COLUMN `'+column+'` '+definition)
        for table, indexes in INDEXES.items():
            cur.execute('SHOW INDEX FROM `'+table+'`')
            found = {}
            for row in cur.fetchall():
                found.setdefault(row['Key_name'], []).append((row['Seq_in_index'], row['Column_name']))
            for name, columns in indexes.items():
                existing = tuple(column for _, column in sorted(found.get(name, [])))
                if existing and existing != columns:
                    raise RuntimeError('Priority index drift: '+table+'.'+name)
                if not existing:
                    cur.execute('ALTER TABLE `'+table+'` ADD KEY `'+name+'` ('+','.join('`'+c+'`' for c in columns)+')')
    # Read bounded IDs from one table, batch-read another, combine in memory.
    # No JOINs, per-user query loops, or changes to pre-existing audit fields.
    after = 0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id FROM director_conversation_queue WHERE id>%s ORDER BY id LIMIT 500', (after,))
            rows = cur.fetchall()
            if not rows:
                break
            ids = [row['conversation_id'] for row in rows]
            marks = ','.join(['%s']*len(ids))
            cur.execute("SELECT DISTINCT conversation_id FROM turns WHERE conversation_id IN ("+marks+
                        ") AND queue_class=1 AND status IN ('queued','running') AND is_deleted=0", ids)
            high = {row['conversation_id'] for row in cur.fetchall()}
            cur.executemany('UPDATE director_conversation_queue SET is_priority=%s,mtime=mtime WHERE id=%s',
                            [(int(row['conversation_id'] in high), row['id']) for row in rows])
            after = rows[-1]['id']
    after = 0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT id,owner_id,ready_count,running_count FROM director_owner_queue WHERE id>%s ORDER BY id LIMIT 500', (after,))
            rows = cur.fetchall()
            if not rows:
                break
            ids = [row['owner_id'] for row in rows]
            marks = ','.join(['%s']*len(ids))
            cur.execute("SELECT owner_id,COUNT(*) AS n FROM director_conversation_queue WHERE owner_id IN ("+marks+
                        ") AND state='ready' AND is_priority=1 AND is_deleted=0 GROUP BY owner_id", ids)
            counts = {row['owner_id']:row['n'] for row in cur.fetchall()}
            updates = []
            for row in rows:
                count = counts.get(row['owner_id'], 0)
                if not 0 <= count <= row['ready_count']:
                    raise RuntimeError('Existing director projection drift; refuse migration')
                available = row['running_count'] < value('DIRECTOR_OWNER_CONCURRENCY')
                updates.append((count, int(available and count>0), int(available and row['ready_count']>count), row['id']))
            cur.executemany('UPDATE director_owner_queue SET priority_ready_count=%s,priority_eligible=%s,normal_eligible=%s,mtime=mtime WHERE id=%s', updates)
            after = rows[-1]['id']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    args = parser.parse_args()
    with maintenance.offline():
        manifest = maintenance.snapshot(args.backup_dir)
        before = maintenance.data_fingerprints()
        apply()
        after = maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                              order_by={name:row['order'] for name,row in before.items()})
        if before != after:
            raise RuntimeError('Original data digest changed; preserve source and backup, do not switch')
        (args.backup_dir/'priority-verified.json').write_text(json.dumps({'original_data_preserved':True,'backup_sha256':manifest['file_sha256']},indent=2)+'\n')
    print('Priority schema installed; original rows and columns preserved')
