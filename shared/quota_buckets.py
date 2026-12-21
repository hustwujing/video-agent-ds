"""Fixed SQL protocol. Persist the chosen bucket, never derive it on release."""
from zlib import crc32

WIDTH = 16
ADMISSION = tuple(f'#{i:02}' for i in range(WIDTH))
DIRECTOR = tuple(f'run:{i:02}' for i in range(WIDTH))


def choose(cur, category, owner, limit):
    """One point lookup, then at most one indexed fallback. Caller owns the transaction."""
    if category is None:
        keys = DIRECTOR
        field, count = 'scope_key', 'running_count'
        table, prefix = 'director_queue_usage', ()
        scope = 'is_deleted=0 AND '
    else:
        keys = ADMISSION
        field, count = 'owner_id', 'active_count'
        table, prefix = 'queue_admission_usage', (category,)
        scope = 'is_deleted=0 AND category=%s AND '
    width = min(limit, WIDTH)
    first = crc32(owner.encode()) % width
    capacity, extra = divmod(limit, WIDTH)
    index = 'uk_director_usage' if category is None else 'uk_queue_admission_scope'
    query = f'SELECT {field} AS bucket,{count} AS used FROM {table} FORCE INDEX ({index}) WHERE {scope}'
    cur.execute(query + f'{field}=%s FOR UPDATE SKIP LOCKED', (*prefix, keys[first]))
    row = cur.fetchone()
    if row and row['used'] < 0:
        raise RuntimeError('Negative quota bucket usage requires offline reconciliation')
    if row and row['used'] < capacity + int(first < extra):
        return row['bucket']
    if width == 1:
        return None
    # Fixed-width ASCII keys sort by bucket number. The first extra rows own
    # one additional slot, so even a limit below WIDTH remains exact.
    candidates = keys[:first] + keys[first+1:width]
    marks = ','.join(['%s'] * len(candidates))
    cur.execute(query + f'{field} IN ({marks}) AND {count}<%s+({field}<%s) '
                'LIMIT 1 FOR UPDATE SKIP LOCKED', (*prefix, *candidates, capacity, keys[extra]))
    row = cur.fetchone()
    if row and row['used'] < 0:
        raise RuntimeError('Negative quota bucket usage requires offline reconciliation')
    return row['bucket'] if row else None


def verify(cur):
    """Reject missing rows or a capacity reduction that strands active work."""
    from .runtime_config import value
    from .media_queue import CATEGORIES
    for category in (None, 'dialogue', *CATEGORIES):
        if category is None:
            limit = value('CLUSTER_DIRECTOR_CONCURRENCY')
            keys = DIRECTOR
            cur.execute('SELECT scope_key AS bucket,running_count AS used FROM director_queue_usage '
                        'WHERE is_deleted=0 LIMIT 17')
        else:
            keys = ADMISSION
            limit = value('QUEUE_' + category.upper() + '_LIMIT')
            cur.execute("SELECT owner_id AS bucket,active_count AS used FROM queue_admission_usage "
                        "WHERE category=%s AND owner_id IN (" + ','.join(['%s']*WIDTH) +
                        ") AND is_deleted=0 LIMIT 16", (category, *keys))
        rows = {r['bucket']: r['used'] for r in cur.fetchall()}
        if set(rows) != set(keys) or any(not 0 <= rows[k] <= (limit + WIDTH - 1 - i)//WIDTH
                                         for i, k in enumerate(keys)):
            raise RuntimeError(f'Quota bucket migration or offline rebalance required: {category or "director"}')
