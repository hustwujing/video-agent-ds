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
    cur.execute('SELECT resource FROM media_admission WHERE resource=%s AND is_deleted=0',('queue_corrupt:'+category,))
    if cur.fetchone():raise RuntimeError('Queue admission projection failed reconciliation; offline repair required')
    cur.execute('SELECT active_count FROM queue_admission_usage WHERE category=%s AND owner_id=%s',(category,owner))
    personal=cur.fetchone()
    if category=='dialogue':
        oldest=0
        for source in ('user','studio','copy','approval','interaction'):
            cur.execute("SELECT COALESCE(TIMESTAMPDIFF(SECOND,MIN(created_at),NOW(6)),0) AS oldest FROM turns FORCE INDEX(ix_turn_queue) WHERE is_deleted=0 AND status='queued' AND source=%s",(source,))
            oldest=max(oldest,cur.fetchone()['oldest'])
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
        cur.execute("SELECT state FROM provider_attempts FORCE INDEX (ix_provider_state) WHERE state IN ('submitting','accepted','unknown') LIMIT %s",(value('PROVIDER_INFLIGHT_LIMIT'),))
        pending=len(cur.fetchall())
        if pending>=value("PROVIDER_INFLIGHT_LIMIT"):
            obs.event("admission.rejected",category=category,reason="generation_inflight",current=int(pending),limit=value("PROVIDER_INFLIGHT_LIMIT"))
            raise Overloaded()


def audit():
    """Low-frequency consistent-snapshot comparison; mark drift, never repair online."""
    from . import db
    from collections import Counter
    expected=Counter();bad=set()
    with db.connect() as connection,connection.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        from .media_queue import CATEGORIES
        categories = ('dialogue', *CATEGORIES)
        for category,table,index,condition in (
            ('dialogue','turns','ix_turn_queue',"source IN ('user','studio','copy','approval','interaction')"),
            ('generation','media_jobs','ix_media_admission_age',"admission_category='generation'"),
            ('image_generation','media_jobs','ix_media_admission_age',"admission_category='image_generation'"),
            ('editing','media_jobs','ix_media_admission_age',"admission_category='editing'"),
            ('discovery','media_jobs','ix_media_admission_age',"admission_category='discovery'")):
            cur.execute('SELECT /*+ MAX_EXECUTION_TIME(2000) */ owner_id,COUNT(*) AS n FROM '
                        '(SELECT owner_id FROM ' + table + ' FORCE INDEX(' + index + ') '
                        "WHERE is_deleted=0 AND status IN ('queued','running') AND " + condition +
                        ' LIMIT %s) AS bounded_active GROUP BY owner_id', (AUDIT_MAX_ACTIVE + 1,))
            for row in cur.fetchall():
                expected[(category,row['owner_id'])] = row['n']
                expected[(category,'')] += row['n']
            if expected[(category,'')] > AUDIT_MAX_ACTIVE:
                bad.add(category)
        maximum = len(categories) * (AUDIT_MAX_ACTIVE + 1)
        cur.execute('SELECT /*+ MAX_EXECUTION_TIME(2000) */ category,owner_id,active_count '
                    'FROM queue_admission_usage FORCE INDEX(idx_queue_admission_nonzero) '
                    'WHERE active_count<>0 LIMIT %s', (maximum + 1,))
        rows = cur.fetchall()
        if len(rows) > maximum:
            bad.update(categories)
        for row in rows:
            key=(row['category'],row['owner_id'])
            if row['active_count'] != expected.pop(key,0):
                bad.update((row['category'],) if row['category'] in categories else categories)
        bad.update(category for (category,_),count in expected.items() if count)
        connection.rollback()
    if bad:
        with db.tx() as cur:
            for category in sorted(bad):cur.execute('INSERT IGNORE INTO media_admission(resource) VALUES(%s)',('queue_corrupt:'+category,))
        obs.event('admission.reconciliation_failed',categories=sorted(bad))
    return not bad
