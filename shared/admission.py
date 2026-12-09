"""Transactional queue bounds. Internal completion turns retain reserved capacity."""
from .runtime_config import value
from . import telemetry as obs


class Overloaded(Exception):
    def __init__(self, personal=False):
        self.status = 429 if personal else 503
        self.message = "当前账号任务较多，请等待已有任务完成" if personal else "当前任务较多，正在等待空位，内容已保留"
        super().__init__(self.message)


def check(cur, category, owner):
    # All admissions for a category serialize through one InnoDB row. Counts and
    # insertion share the caller's transaction, including rollback on validation.
    cur.execute("INSERT INTO media_admission(resource) VALUES (%s) ON DUPLICATE KEY UPDATE resource=resource",
                ("queue:" + category,))
    cur.execute("SELECT resource FROM media_admission WHERE resource=%s FOR UPDATE", ("queue:" + category,))
    table = "turns" if category == "dialogue" else "media_jobs"
    condition = ("j.source IN ('user','studio','copy','approval')" if category == "dialogue" else
                 "j.kind='run_generation'" if category == "generation" else "j.kind<>'run_generation'")
    # Media tasks keep their server-derived, immutable account ownership. Turns
    # still resolve ownership through their conversation.
    ownership = "c.owner_id" if category == "dialogue" else "j.owner_id"
    scope = " JOIN conversations c ON c.id=j.conversation_id" if category == "dialogue" else ""
    cur.execute(f"SELECT COUNT(*) AS total,COALESCE(SUM({ownership}=%s),0) AS personal,"
                "MAX(IF(j.status='queued',TIMESTAMPDIFF(SECOND,j.created_at,NOW(6)),0)) AS oldest "
                f"FROM {table} j{scope} WHERE j.status IN ('queued','running') AND " + condition,
                (owner,))
    counts = cur.fetchone()
    if counts["personal"]>=value("QUEUE_OWNER_LIMIT"):
        obs.event("admission.rejected",category=category,reason="account_limit",personal_tasks=int(counts["personal"]),limit=value("QUEUE_OWNER_LIMIT"))
        raise Overloaded(True)
    max_wait = value("QUEUE_MAX_WAIT_SECONDS" if category == "dialogue" else
                     "QUEUE_" + category.upper() + "_MAX_WAIT_SECONDS")
    if (counts["total"] >= value("QUEUE_" + category.upper() + "_LIMIT") or
            (counts["oldest"] or 0) >= max_wait):
        obs.event("admission.rejected",category=category,reason="queue_count_or_age",total=int(counts["total"]),oldest_wait_seconds=counts["oldest"],limit=value("QUEUE_"+category.upper()+"_LIMIT"))
        raise Overloaded()
    if category == "generation":
        cur.execute("SELECT COUNT(*) AS n FROM provider_attempts WHERE state IN ('submitting','accepted','unknown')")
        pending=cur.fetchone()["n"]
        if pending>=value("PROVIDER_INFLIGHT_LIMIT"):
            obs.event("admission.rejected",category=category,reason="generation_inflight",current=int(pending),limit=value("PROVIDER_INFLIGHT_LIMIT"))
            raise Overloaded()
