"""Bounded, scheduler-driven repair of overdue direct-media holds. No remote I/O."""
import time

from pymysql.err import IntegrityError, OperationalError

from . import credit_ledger as ledger, db, direct_execution, media
from .credit_settlement import ProviderState, Reason
from .errors import OperationError
from .runtime_config import OPTIONS


def _queued(cur, row, job):
    # Only an untouched direct batch can close through the queue transaction.
    # This read takes no credit locks before the queue/approval locks. The
    # original freeze and every item are checked again by release_unstarted.
    args = db.decode(job['payload'])
    if (job['is_deleted'] or not isinstance(args, dict)
            or args.get('_direct_order') != row['order_key']):
        raise ledger.LedgerError()
    # A deleted conversation cannot emit the mandatory queue result. Do not
    # let a broken queue parent abort processing of other owners.
    cur.execute('SELECT 1 FROM conversations WHERE id=%s AND is_deleted=0', (job['conversation_id'],))
    if not cur.fetchone():
        raise ledger.LedgerError()
    cur.execute("""SELECT id,target,state,deadline_us,is_deleted FROM credit_order_items
                   FORCE INDEX(uk_credit_target) WHERE owner_id=%s AND order_key=%s
                   ORDER BY target LIMIT %s""", (row['owner_id'], row['order_key'], ledger.MAX_ITEMS+1))
    items = list(cur.fetchall())
    if (not 1 <= len(items) <= ledger.MAX_ITEMS
            or not any((i['id'], i['target']) == (row['id'], row['target']) for i in items)
            or any(i['is_deleted'] or i['state'] != 'frozen' or i['deadline_us'] != row['deadline_us']
                   for i in items) or ledger._clock(cur) < row['deadline_us']):
        raise ledger.LedgerError()
    try:
        media.expire_queued(cur, job, hold_expired=True)
    except OperationError:
        raise
    except (RuntimeError, IntegrityError) as exc:
        # Queue projection drift must roll back this whole order, without
        # pinning every subsequent sweep to it. Never catch a lost connection.
        raise ledger.LedgerError('credit_queue_conflict') from exc
    return len(items)


def _check_attempt(cur, row, job):
    # Include archived attempts. In particular an orphaned delivery must not
    # disappear just because it has the wrong job/target or an archived marker.
    request = direct_execution.request_key(job['id'], row['target'])
    cur.execute("""SELECT pk_id,job_id,conversation_id,request_key,item_id,media_kind FROM provider_attempts
                   WHERE job_id=%s AND request_key=%s FOR UPDATE""", (job['id'], request))
    attempt = cur.fetchone()
    cur.execute("""SELECT attempt_id,job_id,target,CHAR_LENGTH(delivery_digest) AS digest_size
                   FROM direct_execution_bindings
                   WHERE credit_item_id=%s FOR UPDATE""", (row['id'],))
    link = cur.fetchone()
    if (bool(attempt) != bool(link) or attempt and (
            (attempt['job_id'], attempt['conversation_id'], attempt['request_key'],
             attempt['item_id'], attempt['media_kind']) != (
                job['id'], job['conversation_id'], request, row['target'], job['generation_domain'])
            or link['digest_size'] not in (None, 64)
            or (link['job_id'], link['target'], link['attempt_id']) != (
                job['id'], row['target'], attempt['pk_id']))):
        raise ledger.LedgerError()


def _process(cur, row, seen_batches):
    batch = 0

    def check_locked_job(cur, job_id):
        nonlocal batch
        # lock_expired already holds the exact conversation and media job.
        # Only queued jobs need their bounded original payload for publication.
        cur.execute("""SELECT id,owner_id,conversation_id,kind,generation_domain,run_id,turn_id,
                              root_turn_id,root_queued_at,trace_id,status,is_deleted,phase,
                              JSON_UNQUOTE(payload->'$._direct_order') AS order_key,
                              JSON_UNQUOTE(payload->'$.approval_id') AS approval_id,
                              IF(status='queued' AND JSON_STORAGE_SIZE(payload)<=%s,payload,NULL) AS payload
                       FROM media_jobs WHERE id=%s FOR UPDATE""",
                    (OPTIONS['GENERATION_INPUT_MAX_BYTES'][2], job_id))
        job = cur.fetchone()
        if ((job['order_key'] is not None or row['order_key'].startswith('direct.'))
                and (job['order_key'] != row['order_key'] or not job['approval_id']
                     or 'direct.' + job['approval_id'] != row['order_key'])):
            raise ledger.LedgerError()
        if job['status'] == 'queued':
            # Also suppress siblings of a damaged batch on this page. This is
            # not a completion marker. The next sweep rediscovers frozen rows.
            seen_batches.add((row['owner_id'], row['order_key']))
            batch = _queued(cur, row, job)
        elif job['status'] in ('running', 'completed', 'failed', 'cancelled'):
            _check_attempt(cur, row, job)
        else:
            raise ledger.LedgerError()
        return True

    # A claim lives only for this transaction. No detached work, token reuse,
    # or execution authority derived from a scan. The original job lock also
    # serializes a new submission, cancel, publication and late observation.
    job_id = direct_execution.lock_expired(cur, row, fence=check_locked_job)
    if batch:
        return batch
    receipt = ledger.resolve(cur, row['owner_id'], f"credit.expiry.{row['id']}",
                             order_key=row['order_key'], job_id=job_id, target=row['target'],
                             provider=ProviderState.UNKNOWN, evidence=f"deadline.{row['deadline_us']}")
    if receipt.posted and receipt.reason != Reason.EXPIRED:
        raise ledger.LedgerError()
    return int(receipt.posted)


def run_once(*, after=None, limit=20, budget_seconds=2):
    """Run a single expiry page. Pass next_cursor back on the next maintenance tick.

    The budget limits starting new transactions. Commit uncertainty and infrastructure
    errors propagate. Resume from the previous cursor, never replay a detached write.
    """
    if type(budget_seconds) not in (int, float) or not 0 < budget_seconds <= 60:
        raise ValueError('invalid expiry time budget')
    end = time.monotonic() + budget_seconds
    with db.tx() as cur:
        rows = ledger.expired(cur, after=after, limit=limit)
    released = skipped = 0
    failures = []
    seen_batches = set()
    cursor = after
    complete = len(rows) < limit
    for row in rows:
        group = (row['owner_id'], row['order_key'])
        if group not in seen_batches:
            if time.monotonic() >= end:
                complete = False
                break
            try:
                with db.tx() as cur:
                    cur.execute('SET SESSION innodb_lock_wait_timeout=1, SESSION lock_wait_timeout=1')
                    posted = _process(cur, row, seen_batches)
            except OperationError as exc:
                failures.append((row['id'], exc.failure.code))
            except ValueError:
                failures.append((row['id'], 'credit_conflict'))
            except OperationalError as exc:
                if exc.args[0] not in (1205, 1213):
                    raise
                failures.append((row['id'], 'credit_lock_conflict'))
            else:
                released += posted
                skipped += int(not posted)
        cursor = ledger.expiry_cursor(row)
    return dict(released=released, skipped=skipped, failures=failures,
                page_items=len(rows), page_units=sum(r['amount_units'] for r in rows),
                page_max_overdue_seconds=(rows[0]['sweep_us']-rows[0]['deadline_us']) // 1_000_000 if rows else 0,
                complete=complete, next_cursor=None if complete else cursor)
