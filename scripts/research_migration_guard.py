"""Offline exact-change verifier. MySQL and the original backup remain authority.

The disposable SQLite index contains only digests, identities and counts. It is
never used by a running service or to reconstruct business state. Loss/full disk
aborts verification; the caller must not mark the migration ready.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from shared import db, maintenance
from shared.runtime_config import value
from shared.settings import DATA

BATCH = 100
MAX_ROW_BYTES = 1024 * 1024
MAX_BATCH_BYTES = 8 * 1024 * 1024
MAX_PAGES = 65536  # 256 MiB; SQLite page size is fixed to 4096 below.
CONTROL_TABLES = ('interaction_gates', 'material_task_refs', 'material_version_usage')
DERIVED_TABLES = {'research_selection_groups', 'research_selection_candidates', 'database_maintenance'}
MUTABLE = {'gate': {'state', 'refresh_turn_id', 'refresh_job_id', 'mtime'},
           'reference': {'active', 'released_at', 'mtime'}, 'usage': {'active_count', 'mtime'}}


def legacy_tokens(content):
    if not isinstance(content, dict):raise RuntimeError('Historical interaction content must be an object')
    options = content.get('options', [])
    if not isinstance(options, list) or len(options) > 12:raise RuntimeError('Historical interaction options exceed the bound')
    return {item.get('ref_token') for item in options if isinstance(item, dict)
            and str(item.get('ref_token', '')).startswith(('research_img:', 'research_ref:'))}


def digest(row, omitted=()):
    encoded = json.dumps({key: val for key, val in row.items() if key not in omitted},
                         sort_keys=True, ensure_ascii=True, default=lambda val: val.hex() if isinstance(val, bytes) else str(val),
                         separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def preservation_error(reason, *, changed=False, **data):
    # Call sites pass only fixed labels, numeric SQL identities/counts and hashes.
    # Never include historical content/response or object locations.
    error = RuntimeError('Original business preservation failed: '+reason+' '+
                         json.dumps(data, separators=(',', ':')))
    error.side_effect_state = 'completed' if changed else 'none'
    return error


def rows(table):
    if table not in CONTROL_TABLES:raise ValueError('Unexpected preservation table')
    after = 0
    while True:
        maintenance.check_authority()
        with db.tx() as cur:
            if table == 'interaction_gates':
                # Check lengths only, before fetching historical JSON. Other two
                # tables contain bounded scalars only. Offline exclusion prevents
                # a writer changing the inspected page between these reads.
                cur.execute('SELECT id,OCTET_LENGTH(content)+COALESCE(OCTET_LENGTH(response),0)+'
                            'COALESCE(OCTET_LENGTH(refresh_selection),0)+2048 AS row_bytes '
                            'FROM interaction_gates WHERE id>%s ORDER BY id LIMIT %s', (after, BATCH))
                sizes = cur.fetchall()
                if any(row['row_bytes'] > MAX_ROW_BYTES for row in sizes) or sum(row['row_bytes'] for row in sizes) > MAX_BATCH_BYTES:
                    raise RuntimeError('Research verification resource bound exceeded: '+json.dumps({
                        'table':table,'after_id':after,'rows':len(sizes),'max_row_bytes':max(row['row_bytes'] for row in sizes),
                        'batch_bytes':sum(row['row_bytes'] for row in sizes),'row_limit':MAX_ROW_BYTES,'batch_limit':MAX_BATCH_BYTES},separators=(',',':')))
            cur.execute('SELECT * FROM '+table+' WHERE id>%s ORDER BY id LIMIT %s', (after, BATCH))
            page = cur.fetchall()
        if not page:return
        for row in page:yield row
        after = page[-1]['id']


def ordinary_fingerprints(previous=None):
    if previous is None:
        all_rows = maintenance.data_fingerprints()
        return {table: record for table, record in all_rows.items()
                if table not in DERIVED_TABLES and table not in CONTROL_TABLES}
    return maintenance.data_fingerprints(columns={table: record['columns'] for table, record in previous.items()},
                                         order_by={table: record['order'] for table, record in previous.items()})


class ExactChanges:
    def __init__(self, connection):
        self.index = connection
        with db.tx() as cur:
            cur.execute('SELECT NOW(6) AS observed_at')
            self.started = cur.fetchone()['observed_at']
        self.release_enabled = bool(value('LIBRARY_SYNC_ENABLED'))
        self.counts = {'expired_cards': 0, 'released_references': 0, 'changed_usage_rows': 0}
        self.index.execute('CREATE TABLE proofs(table_name TEXT NOT NULL,row_id INTEGER NOT NULL,full_hash TEXT NOT NULL,'
                           'stable_hash TEXT NOT NULL,mode TEXT NOT NULL,expected INTEGER,PRIMARY KEY(table_name,row_id)) WITHOUT ROWID')
        self.index.execute('CREATE TABLE targets(gate_id TEXT PRIMARY KEY,conversation_id TEXT NOT NULL) WITHOUT ROWID')
        self.index.execute('CREATE TABLE deltas(item_id INTEGER NOT NULL,item_version INTEGER NOT NULL,n INTEGER NOT NULL,'
                           'PRIMARY KEY(item_id,item_version)) WITHOUT ROWID')
        for table in CONTROL_TABLES:self.capture(table)
        decrement = self.index.execute('SELECT COALESCE(SUM(n),0) FROM deltas').fetchone()[0]
        if decrement != self.counts['released_references']:
            raise preservation_error('usage rows missing', expected_references=self.counts['released_references'], actual_decrement=decrement)
        self.index.commit()
        # All control JSON sizes have been checked before the existing streaming
        # authority fingerprint reads those tables. No original column is omitted.
        self.before = ordinary_fingerprints()

    def capture(self, table):
        batch = []
        for row in rows(table):
            mode = '';expected = None
            if table == 'interaction_gates':
                content = db.decode(row['content']) or {}
                tokens = legacy_tokens(content)
                if (not row['is_deleted'] and row['state'] in {'pending', 'refreshing'}
                        and not content.get('research_group_id') and tokens):
                    mode = 'gate';self.counts['expired_cards'] += 1
                    self.index.execute('INSERT INTO targets(gate_id,conversation_id) VALUES(?,?)',
                                       (row['gate_id'], row['conversation_id']))
            elif table == 'material_task_refs' and self.release_enabled:
                target = None
                if not row['is_deleted'] and row['active'] and row['ref_type'] == 'interaction':
                    target = self.index.execute('SELECT conversation_id FROM targets WHERE gate_id=?', (row['task_id'],)).fetchone()
                if target and target[0] == row['conversation_id']:
                    mode = 'reference';self.counts['released_references'] += 1
                    self.index.execute('INSERT INTO deltas(item_id,item_version,n) VALUES(?,?,1) '
                                       'ON CONFLICT(item_id,item_version) DO UPDATE SET n=n+1', (row['item_id'], row['item_version']))
            elif table == 'material_version_usage':
                delta = self.index.execute('SELECT n FROM deltas WHERE item_id=? AND item_version=?',
                                          (row['item_id'], row['item_version'])).fetchone()
                if delta:
                    mode = 'usage';expected = row['active_count'] - delta[0]
                    if expected < 0:raise preservation_error('usage underflow', table=table,row_id=row['id'],
                        item_id=row['item_id'],item_version=row['item_version'],active_count=row['active_count'],decrement=delta[0])
                    self.counts['changed_usage_rows'] += 1
                    # Count only usage versions that actually exist; missing rows fail below.
                    self.index.execute('UPDATE deltas SET n=-n WHERE item_id=? AND item_version=?',
                                       (row['item_id'], row['item_version']))
            batch.append((table, row['id'], digest(row), digest(row, MUTABLE.get(mode, ())), mode, expected))
            if len(batch) == BATCH:
                self.index.executemany('INSERT INTO proofs(table_name,row_id,full_hash,stable_hash,mode,expected) VALUES(?,?,?,?,?,?)', batch)
                batch.clear()
        if batch:self.index.executemany('INSERT INTO proofs(table_name,row_id,full_hash,stable_hash,mode,expected) VALUES(?,?,?,?,?,?)', batch)
        if table == 'material_version_usage':
            missing = self.index.execute('SELECT item_id,item_version,n FROM deltas WHERE n>0 LIMIT 1').fetchone()
            if missing:raise preservation_error('usage rows missing',table=table,item_id=missing[0],item_version=missing[1],decrement=missing[2])
            self.index.execute('UPDATE deltas SET n=-n')

    def verify(self):
        with db.tx() as cur:
            cur.execute('SELECT NOW(6) AS observed_at')
            finished = cur.fetchone()['observed_at']
        for table in CONTROL_TABLES:
            count = 0
            original_ids = iter(self.index.execute('SELECT row_id FROM proofs WHERE table_name=? ORDER BY row_id', (table,)))
            for row in rows(table):
                count += 1
                original_id = next(original_ids, (None,))[0]
                if original_id != row['id']:
                    raise preservation_error('row identity mismatch',changed=True,table=table,
                        expected_row_id=original_id,actual_row_id=row['id'])
                proof = self.index.execute('SELECT full_hash,stable_hash,mode,expected FROM proofs WHERE table_name=? AND row_id=?',
                                           (table, row['id'])).fetchone()
                if not proof:raise preservation_error('unexpected row',changed=True,table=table,row_id=row['id'])
                full, stable, mode, expected = proof
                valid = digest(row) == full if not mode else digest(row, MUTABLE[mode]) == stable
                if mode == 'gate':
                    valid = valid and row['state'] == 'expired' and row['refresh_turn_id'] is None and row['refresh_job_id'] is None
                elif mode == 'reference':
                    valid = valid and row['active'] == 0 and row['released_at'] is not None and self.started.replace(microsecond=0) <= row['released_at'] <= finished
                elif mode == 'usage':valid = valid and row['active_count'] == expected
                if mode:valid = valid and self.started.replace(microsecond=0) <= row['mtime'] <= finished
                if not valid:
                    details={'table':table,'row_id':row['id'],'mode':mode or 'unchanged'}
                    if mode=='usage':details.update(expected_count=expected,actual_count=row['active_count'])
                    if mode=='reference':details.update(expected_active=0,actual_active=row['active'])
                    if mode:details['checked_fields']=sorted(MUTABLE[mode])
                    details.update(expected_hash=stable if mode else full,actual_hash=digest(row,MUTABLE.get(mode,())))
                    raise preservation_error('disallowed '+table+' change',changed=True,**details)
            expected_count = self.index.execute('SELECT COUNT(*) FROM proofs WHERE table_name=?', (table,)).fetchone()[0]
            if count != expected_count:raise preservation_error('missing row',changed=True,table=table,
                row_id=next(original_ids,(None,))[0],expected_count=expected_count,actual_count=count)
        after = ordinary_fingerprints(self.before)
        if after != self.before:
            changed=next(table for table in self.before if after.get(table)!=self.before[table])
            raise preservation_error('original authority changed',changed=True,table=changed,expected_count=self.before[changed]['count'],
                actual_count=after.get(changed,{}).get('count'),expected_hash=self.before[changed]['sha256'],actual_hash=after.get(changed,{}).get('sha256'))
        return {'original_columns_verified': True, **self.counts}


@contextmanager
def exact_changes():
    maintenance.require_offline()
    (DATA/'tmp').mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix='research-verify-', dir=DATA/'tmp') as folder:
            path = Path(folder)/'digests.sqlite'
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600);os.close(fd)
            connection = sqlite3.connect(path, timeout=5)
            try:
                connection.execute('PRAGMA page_size=4096')
                connection.execute('PRAGMA cache_size=-4096')
                connection.execute('PRAGMA journal_mode=OFF')
                connection.execute('PRAGMA synchronous=OFF')
                connection.execute('PRAGMA temp_store=MEMORY')
                connection.execute('PRAGMA max_page_count='+str(MAX_PAGES))
                yield ExactChanges(connection)
            finally:connection.close()
    except (sqlite3.Error, OSError) as error:
        raise RuntimeError('Research verification storage failed; keep writers stopped and preserve the original backup') from error
