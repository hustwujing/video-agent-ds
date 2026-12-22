import logging
from contextlib import contextmanager
from threading import Event, Thread

from .db import tx, LeaseLost
from .error_diagnostics import exception_details, report
from .runtime_config import lease_settings


def _renew_once(table, resource_id, lease, duration):
    """Authority, queue projection and active member move in one transaction."""
    expired = False
    with tx() as cur:
        if table == 'conversations':
            # The scheduler must observe exactly the same expiry as
            # the authoritative conversation, in the same transaction.
            cur.execute('SELECT NOW(6)+INTERVAL %s SECOND AS until_at',(duration,))
            until_at = cur.fetchone()['until_at']
            renewed = cur.execute('UPDATE conversations SET lease_until=%s '
                'WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0',(until_at,resource_id,lease))
            if renewed:
                cur.execute("UPDATE director_conversation_queue SET lease_until=%s,mtime=NOW(6) "
                    "WHERE conversation_id=%s AND lease_token=%s AND state='running' AND is_deleted=0",
                    (until_at,resource_id,lease))
                if not cur.rowcount:
                    raise LeaseLost()
        else:
            cur.execute('SELECT NOW(6)+INTERVAL %s SECOND AS until_at',(duration,))
            until_at = cur.fetchone()['until_at']
            renewed = cur.execute(
                "UPDATE media_jobs SET lease_until=%s "
                "WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0 "
                "AND NOT (phase='allocating' AND allocation_deadline IS NOT NULL "
                "AND allocation_deadline<=UNIX_TIMESTAMP())",
                (until_at,resource_id,lease),
            )
            if renewed:
                cur.execute("UPDATE media_job_queue SET lease_until=%s,mtime=NOW(6) WHERE job_id=%s AND lease_token=%s "
                            "AND state='leased' AND is_deleted=0",(until_at,resource_id,lease))
                if not cur.rowcount:
                    # Terminal sandbox cleanup retains only the
                    # resource-usage projection; it is not a
                    # schedulable media job anymore.
                    cur.execute("SELECT status,phase FROM media_jobs WHERE id=%s "
                                "AND lease=%s AND is_deleted=0", (resource_id, lease))
                    current = cur.fetchone()
                    if (not current or current['status'] not in {'completed', 'failed', 'cancelled'}
                            or current['phase'] != 'cleanup'):
                        raise LeaseLost()
            if not renewed:
                expired = cur.execute(
                    "UPDATE media_jobs SET lease_until=NOW(6) "
                    "WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND "
                    "phase='allocating' AND allocation_deadline IS NOT NULL "
                    "AND allocation_deadline<=UNIX_TIMESTAMP() AND is_deleted=0",
                    (resource_id, lease),
                )
                if expired:
                    cur.execute("UPDATE media_job_queue SET lease_until=NOW(6),mtime=NOW(6) WHERE job_id=%s AND lease_token=%s "
                                "AND state='leased' AND is_deleted=0",(resource_id,lease))
                    if not cur.rowcount:
                        raise LeaseLost()
        if renewed:
            from .priority_cache import stage_activity
            if table == 'conversations':
                cid = resource_id
            else:
                cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s AND is_deleted=0', (resource_id,))
                cid = cur.fetchone()['conversation_id']
            cur.execute('SELECT owner_id,next_seq,director_turn_id FROM conversations WHERE id=%s AND is_deleted=0', (cid,))
            activity = cur.fetchone()
            if activity and (table != 'conversations' or activity['director_turn_id']):
                member = 'director:' + activity['director_turn_id'] if table == 'conversations' else 'media:' + resource_id
                stage_activity(cur, cid, activity['owner_id'], activity['next_seq']-1, True, member)
                if table == 'conversations':
                    from .director_inbox import renew_activity
                    renew_activity(cur, cid, activity['director_turn_id'], activity['owner_id'], activity['next_seq']-1)
    return renewed, expired


class Renewal:
    """One lease, driven serially by either a blocking or an async timer."""

    def __init__(self, table, resource_id, lease):
        if table not in {"conversations", "media_jobs"}:
            raise ValueError("Invalid lease table")
        self.table = table
        self.resource_id = resource_id
        self.lease = lease
        self.duration, self.interval = lease_settings(table)
        self.stop = Event()
        self.lost = Event()
        self.failures = 0

    def check(self):
        if self.lost.is_set():
            raise LeaseLost()

    def tick(self) -> bool:
        """Run one fenced renewal. False stops the timer permanently."""
        if self.stop.is_set():
            return False
        table, resource_id, lease = self.table, self.resource_id, self.lease
        duration = self.duration
        fields = dict(resource_table=table, resource_id=resource_id)
        try:
            renewed, expired = _renew_once(table, resource_id, lease, duration)
        except LeaseLost:
            reason = 'projection_mismatch'
        except Exception as error:
            self.failures += 1
            if self.failures & (self.failures - 1) == 0:
                report('lease.renew_failed',level=logging.WARNING,**fields,
                       consecutive_failures=self.failures,error_code='lease_renew_failed',
                       error_type=type(error).__name__,**exception_details(error))
            return True
        else:
            if renewed:
                if self.failures:
                    report('lease.renew_recovered',**fields,consecutive_failures=self.failures)
                    self.failures = 0
                return True
            reason = 'allocation_deadline' if expired else 'not_renewed'
        if not self.stop.is_set():
            self.lost.set()
            report('lease.renew_stopped',**fields,reason=reason,consecutive_failures=self.failures,
                   level=logging.WARNING if reason=='projection_mismatch' else logging.INFO)
        return False


@contextmanager
def heartbeat(table, resource_id, lease):
    renewal = Renewal(table, resource_id, lease)

    def renew():
        while not renewal.stop.wait(renewal.interval):
            if not renewal.tick():
                return

    thread = Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield renewal.check
    finally:
        renewal.stop.set()
        thread.join()
