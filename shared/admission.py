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


def check(cur, category, owner):
    from .media_queue import CATEGORIES
    if category not in ('dialogue', *CATEGORIES):raise ValueError('Invalid queue category')
    # Database triggers maintain both counters in the exact task transaction,
    # including cancel/recovery/raw SQL and rollback. No active-queue scan.
    cur.execute("INSERT INTO queue_admission_usage(category,owner_id) VALUES(%s,'') ON DUPLICATE KEY UPDATE id=id",(category,))
    cur.execute("SELECT active_count FROM queue_admission_usage WHERE category=%s AND owner_id='' FOR UPDATE",(category,))
    total=cur.fetchone()['active_count']
    cur.execute('SELECT active_count FROM queue_admission_usage WHERE category=%s AND owner_id=%s',(category,owner))
    personal=cur.fetchone()
    if category=='dialogue':
        # Five exact index endpoints in one round trip while the category is
        # locked. Do not replace with a multi-source IN + aggregate/history scan.
        sources=('user','studio','copy','approval','interaction')
        probe="SELECT COALESCE(TIMESTAMPDIFF(SECOND,MIN(created_at),NOW(6)),0) AS oldest FROM turns FORCE INDEX(ix_turn_queue) WHERE is_deleted=0 AND status='queued' AND source=%s"
        cur.execute(' UNION ALL '.join([probe]*len(sources)),sources)
        oldest=max(0,*(row['oldest'] for row in cur.fetchall()))
    else:
        cur.execute("SELECT COALESCE(TIMESTAMPDIFF(SECOND,MIN(created_at),NOW(6)),0) AS oldest FROM media_jobs FORCE INDEX(ix_media_admission_age) WHERE admission_category=%s AND is_deleted=0 AND status='queued'",(category,))
        oldest=cur.fetchone()['oldest']
    counts={'total':total,'personal':personal['active_count'] if personal else 0,'oldest':oldest}
    if counts['total']<0 or counts['personal']<0:raise RuntimeError('Queue admission counters require offline reconciliation')
    if counts["personal"]>=value("QUEUE_OWNER_LIMIT"):
        obs.event("admission.rejected",category=category,reason="account_limit",personal_tasks=int(counts["personal"]),limit=value("QUEUE_OWNER_LIMIT"))
        raise Overloaded(True)
    max_wait = value("QUEUE_MAX_WAIT_SECONDS" if category == "dialogue" else
                     "QUEUE_" + category.upper() + "_MAX_WAIT_SECONDS")
    if (counts["total"] >= value("QUEUE_" + category.upper() + "_LIMIT") or
            (counts["oldest"] or 0) >= max_wait):
        obs.event("admission.rejected",category=category,reason="queue_count_or_age",total=int(counts["total"]),oldest_wait_seconds=counts["oldest"],limit=value("QUEUE_"+category.upper()+"_LIMIT"))
        raise Overloaded()
    if category in {"generation", "image_generation"}:
        cur.execute("SELECT COUNT(*) AS n FROM (SELECT pk_id FROM provider_attempts FORCE INDEX (ix_provider_state) "
                    "WHERE state IN ('submitting','accepted','unknown') LIMIT %s) AS bounded",(value('PROVIDER_INFLIGHT_LIMIT'),))
        pending=cur.fetchone()['n']
        if pending>=value("PROVIDER_INFLIGHT_LIMIT"):
            obs.event("admission.rejected",category=category,reason="generation_inflight",current=int(pending),limit=value("PROVIDER_INFLIGHT_LIMIT"))
            raise Overloaded()


def audit():
    """Explicit diagnostic entry point; each category uses its own snapshot."""
    from .admission_audit import CATEGORIES, audit_category, emit
    healthy = True
    for category in CATEGORIES:
        result = audit_category(category)
        emit(result)
        healthy = result['status'] == 'ok' and healthy
    return healthy
