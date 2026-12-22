"""Transactional queue bounds. Internal completion turns retain reserved capacity."""
from .runtime_config import value
from . import telemetry as obs


# Maximum supported queue configuration, independent of a later limit reduction.
# A full audit examines bounded active authority, never historical zero counters.
AUDIT_MAX_ACTIVE = 100000


class Overloaded(Exception):
    def __init__(self, personal=False):
        self.status = 429 if personal else 503
        self.message = "当前账号任务较多，请等待已有任务完成" if personal else "当前任务较多，正在等待空位，内容已保留"
        super().__init__(self.message)


def _resolve_miss(cur, category, oldest, detail):
    # Non-locking diagnostic snapshot only. Never grant capacity from a sum.
    from .quota_buckets import ADMISSION
    marks = ','.join(['%s'] * len(ADMISSION))
    cur.execute('SELECT COUNT(*) AS buckets,SUM(active_count) AS total FROM queue_admission_usage '
                f'FORCE INDEX (uk_queue_admission_scope) WHERE category=%s AND owner_id IN ({marks}) '
                'AND is_deleted=0', (category, *ADMISSION))
    snapshot = cur.fetchone()
    if snapshot['buckets'] != len(ADMISSION):
        raise RuntimeError('Incomplete admission bucket set')
    total = int(snapshot['total'])
    limit = value("QUEUE_" + category.upper() + "_LIMIT")
    fields = {}
    if detail == 'quota_full_or_busy':
        detail = 'quota_full'
        if total < limit:
            # Only on a contradictory miss, inspect up to 16 current rows.
            # A concurrent rollback may already have made a real slot usable.
            cur.execute('SELECT owner_id,active_count FROM queue_admission_usage '
                        f'FORCE INDEX (uk_queue_admission_scope) WHERE category=%s AND owner_id IN ({marks}) '
                        'AND is_deleted=0 FOR UPDATE SKIP LOCKED', (category, *ADMISSION))
            current = {row['owner_id']: row['active_count'] for row in cur.fetchall()}
            locked = 0
            for i, key in enumerate(ADMISSION):
                capacity = (limit + len(ADMISSION) - 1 - i) // len(ADMISSION)
                if key not in current:
                    locked += capacity
                elif current[key] < 0 or current[key] > capacity:
                    raise RuntimeError('Invalid admission bucket count')
                elif current[key] < capacity:
                    return key
            detail = 'quota_busy' if locked else 'quota_full'
            fields = dict(used=sum(current.values()), locked_slots=locked)
        else:
            fields = dict(used=total, locked_slots=0)
        fields['blocked_count'] = fields['used'] + fields['locked_slots']
    obs.event("admission.rejected", category=category, reason="queue_count_or_age",
              detail='quota_full_or_busy' if fields else detail, quota_state=detail, total=total, oldest_wait_seconds=oldest, limit=limit, **fields)
    raise Overloaded()


_PERSONAL = ('SELECT active_count FROM queue_admission_usage '
             'WHERE category=%s AND owner_id=%s FOR UPDATE')
_INITIAL_LOCK = "CONCAT('admission:', LEFT(SHA2(CONCAT_WS(':', DATABASE(), %s, LOWER(RTRIM(%s))), 256), 54))"


def _initial_lock(cur, scope, identity):
    """Only for a missing row. db.tx closes the session before any wake-up."""
    # Multiple waiting upserts can deadlock when an initial insert rolls back.
    # Reuse an existing lock in this transaction without incrementing its count.
    # MySQL rounds GET_LOCK timeouts to whole seconds. Use at most one
    # tick, or fail immediately if that would exhaust the read budget.
    wait = min(1, value('DB_READ_TIMEOUT') // 2)
    cur.execute(f'SELECT IF(IS_USED_LOCK({_INITIAL_LOCK})=CONNECTION_ID(), 1, '
                f'GET_LOCK({_INITIAL_LOCK}, %s)) AS acquired',
                (scope, identity, scope, identity, wait))
    acquired = cur.fetchone()['acquired']
    if acquired not in (0, 1):
        raise RuntimeError('Cannot acquire initial admission lock')
    return acquired == 1


def lock_resource(cur, resource):
    """Serialize provider or discovery capacity probes through the original row."""
    if resource not in ('provider', 'discovery_model'):
        raise ValueError('Invalid admission resource')
    cur.execute('SELECT is_deleted FROM media_admission WHERE resource=%s FOR UPDATE', (resource,))
    row = cur.fetchone()
    if row:
        if row['is_deleted'] and resource == 'provider':
            cur.execute('UPDATE media_admission SET is_deleted=0 WHERE resource=%s', (resource,))
        return True
    if not _initial_lock(cur, 'media_admission', resource):
        return False
    # A different first holder may have committed in the meantime.
    cur.execute('INSERT INTO media_admission(resource) VALUES(%s) '
                "ON DUPLICATE KEY UPDATE is_deleted=IF(resource='provider',0,is_deleted)", (resource,))
    return True


def lock_initial_owner(cur, category, owner, *, across_media=False):
    if not _initial_lock(cur, 'media_owner_usage' if across_media else category, owner):
        obs.event('admission.rejected', category=category, reason='owner_lock_busy')
        raise Overloaded()


def _personal(cur, category, owner):
    cur.execute(_PERSONAL, (category, owner))
    row = cur.fetchone()
    if row:
        return row
    lock_initial_owner(cur, category, owner)

    # A competing task could have committed before the lock was granted.
    # If still absent, only the task trigger will create the counter.
    cur.execute(_PERSONAL, (category, owner))
    return cur.fetchone()


def check(cur, category, owner):
    from .media_queue import CATEGORIES
    if category not in ('dialogue', *CATEGORIES):raise ValueError('Invalid queue category')
    from .quota_buckets import choose
    if not owner or owner.startswith('#'):
        raise ValueError('Invalid admission owner')
    personal = _personal(cur, category, owner)
    if category=='dialogue':
        # Five exact index endpoints in one round trip while the account is
        # locked. Do not replace with a multi-source IN + aggregate/history scan.
        sources=('user','studio','copy','approval','interaction')
        probe="SELECT COALESCE(TIMESTAMPDIFF(SECOND,MIN(created_at),NOW(6)),0) AS oldest FROM turns FORCE INDEX(ix_turn_queue) WHERE is_deleted=0 AND status='queued' AND source=%s"
        cur.execute(' UNION ALL '.join([probe]*len(sources)),sources)
        oldest=max(0,*(row['oldest'] for row in cur.fetchall()))
    else:
        cur.execute("SELECT COALESCE(TIMESTAMPDIFF(SECOND,MIN(created_at),NOW(6)),0) AS oldest FROM media_jobs FORCE INDEX(ix_media_admission_age) WHERE admission_category=%s AND is_deleted=0 AND status='queued'",(category,))
        oldest=cur.fetchone()['oldest']
    counts={'personal':personal['active_count'] if personal else 0,'oldest':oldest}
    if counts['personal']<0:raise RuntimeError('Queue admission counters require offline reconciliation')
    if counts["personal"]>=value("QUEUE_OWNER_LIMIT"):
        obs.event("admission.rejected",category=category,reason="account_limit",personal_tasks=int(counts["personal"]),limit=value("QUEUE_OWNER_LIMIT"))
        raise Overloaded(True)
    max_wait = value("QUEUE_MAX_WAIT_SECONDS" if category == "dialogue" else
                     "QUEUE_" + category.upper() + "_MAX_WAIT_SECONDS")
    if oldest >= max_wait:
        _resolve_miss(cur, category, oldest, "queue_age")
    if category in {"generation", "image_generation"}:
        cur.execute("SELECT COUNT(*) AS n FROM (SELECT pk_id FROM provider_attempts FORCE INDEX (ix_provider_state) "
                    "WHERE state IN ('submitting','accepted','unknown') LIMIT %s) AS bounded",(value('PROVIDER_INFLIGHT_LIMIT'),))
        pending=cur.fetchone()['n']
        if pending>=value("PROVIDER_INFLIGHT_LIMIT"):
            obs.event("admission.rejected",category=category,reason="generation_inflight",current=int(pending),limit=value("PROVIDER_INFLIGHT_LIMIT"))
            raise Overloaded()

    limit = value("QUEUE_" + category.upper() + "_LIMIT")
    bucket = choose(cur, category, owner, limit)
    if bucket is None:
        return _resolve_miss(cur, category, oldest, "quota_full_or_busy")
    return bucket


def audit():
    """Explicit diagnostic entry point; each category uses its own snapshot."""
    from .admission_audit import CATEGORIES, audit_category, emit
    healthy = True
    for category in CATEGORIES:
        result = audit_category(category)
        emit(result)
        healthy = result['status'] == 'ok' and healthy
    return healthy
