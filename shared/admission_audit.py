"""Independent, report-only admission reconciliation; never repair or block tasks."""
import logging
import time
from collections import Counter

from . import db, telemetry as obs
from .quota_buckets import ADMISSION, WIDTH
from .errors import safe_reason
from .runtime_config import value

CATEGORIES = ('dialogue', 'generation', 'image_generation', 'editing', 'discovery', 'invalid')
SAMPLE_LIMIT = 10


def empty_result(category):
    return dict(category=category, status='incomplete', reason_code='query_failed',
                reason='核查未完成', task_count=None, recorded_total=None,
                total_delta=None, checked_counter_rows=0, mismatch_count=0,
                differences=[], samples_truncated=False, phase='connect', duration_ms=0)


def read_category(cur, category, result):
    """Caller owns one RR read-only snapshot. No locks/current reads/commits here."""
    from .admission import AUDIT_MAX_ACTIVE
    limit = AUDIT_MAX_ACTIVE
    expected = Counter()
    hint = '/*+ MAX_EXECUTION_TIME(' + str(value('ADMISSION_AUDIT_QUERY_MS')) + ') */ '
    result.update(phase='tasks', active_limit=limit, counter_limit=limit+WIDTH)
    if category != 'invalid':
        if category == 'dialogue':
            # Exact leading-key ranges avoid an optimizer choice to scan the
            # entire covering index for the two IN predicates. UNION ALL streams
            # disjoint ranges into one globally bounded derived table.
            branches = ["SELECT owner_id,admission_bucket FROM turns FORCE INDEX(ix_turn_queue) "
                        "WHERE is_deleted=0 AND status='"+status+"' AND source='"+source+"'"
                        for status in ('queued', 'running')
                        for source in ('user', 'studio', 'copy', 'approval', 'interaction')]
            active = ' UNION ALL '.join(branches)+' LIMIT %s'
            params = (limit+1,)
        else:
            active = "SELECT owner_id,admission_bucket FROM media_jobs FORCE INDEX(ix_media_admission_age) " \
                     "WHERE is_deleted=0 AND status IN ('queued','running') AND admission_category=%s LIMIT %s"
            params = (category, limit+1)
        cur.execute('SELECT '+hint+'owner_id,admission_bucket,COUNT(*) AS n FROM ('+active+
                    ') AS bounded_active GROUP BY owner_id,admission_bucket', params)
        for row in cur.fetchall():
            if row['admission_bucket'] not in ADMISSION:
                raise RuntimeError('Invalid task admission bucket')
            expected[row['owner_id']] += row['n']
            expected[row['admission_bucket']] += row['n']
    result.update(task_count=sum(int(expected[b]) for b in ADMISSION), phase='counters')
    cur.execute('SELECT '+hint+'category,owner_id,active_count FROM queue_admission_usage '
                'FORCE INDEX(idx_queue_admission_audit) '
                'WHERE audit_category=%s AND active_count<>0 LIMIT %s', (category, limit+WIDTH+1))
    rows = cur.fetchall()
    result['checked_counter_rows'] = len(rows)
    recorded = sum(int(row['active_count']) for row in rows if row['owner_id'] in ADMISSION)
    if category != 'invalid':
        result.update(recorded_total=recorded, total_delta=recorded-result['task_count'])
    # A bounded prefix cannot establish totals or missing-owner facts.
    if result['task_count'] > limit or len(rows) > limit+WIDTH or sum(row['owner_id'] not in ADMISSION for row in rows) > limit:
        result.update(reason_code='scan_limit', reason='活动任务或非零计数超过核查上限，数字为已读取下界，未完成核查',
                      totals_complete=False, recorded_total=None, total_delta=None)
        return result
    result['totals_complete'] = True

    def difference(owner, actual, recorded, reason, original_category=category):
        result['mismatch_count'] += 1
        if len(result['differences']) < SAMPLE_LIMIT:
            result['differences'].append(dict(category=original_category, owner_id=owner,
                scope='global' if owner in ADMISSION else 'account', actual=actual, recorded=recorded,
                delta=recorded-actual, reason=reason))

    for row in rows:
        owner, recorded = row['owner_id'], int(row['active_count'])
        if category == 'invalid':
            difference(owner, 0, recorded, 'invalid_category', row['category'])
            continue
        actual = int(expected.pop(owner, 0))
        if actual != recorded:
            reason = 'negative_counter' if recorded < 0 else 'extra_counter' if not actual else 'count_mismatch'
            difference(owner, actual, recorded, reason)
    for owner, actual in expected.items():
        if actual:
            difference(owner, int(actual), 0, 'missing_or_zero_counter')
    result.update(status='drift' if result['mismatch_count'] else 'ok', phase='comparison',
        reason_code='counter_mismatch' if result['mismatch_count'] else 'consistent',
        reason='任务实际数量与准入计数不一致；仅报告，不阻断或修复' if result['mismatch_count'] else '同一快照核查一致',
        samples_truncated=result['mismatch_count'] > SAMPLE_LIMIT)
    return result


def failed(result, error):
    number = error.args[0] if error.args and isinstance(error.args[0], int) else None
    reason = '查询超时，核查未完成' if number in {1205, 1317, 3024} or isinstance(error, TimeoutError) else '数据库查询或连接失败，核查未完成'
    # Query failures must never look like authoritative drift. No SQL/credentials
    # or arbitrary exception body in the diagnostic; safe_reason bounds the text.
    result.update(status='incomplete', reason_code='query_failed', reason=reason,
                  error_type=type(error).__name__, database_errno=number,
                  error_reason=safe_reason(str(error))[:280], totals_complete=False)
    return result


def audit_category(category, connection=None):
    if category not in CATEGORIES:
        raise ValueError('Unknown audit category')
    result = empty_result(category)
    started = time.monotonic()
    owned = connection is None
    try:
        connection = connection or db.connect()
        with connection.cursor() as cur:
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            read_category(cur, category, result)
    except Exception as error:
        failed(result, error)
    finally:
        if connection is not None:
            try:
                connection.rollback()
            except Exception as error:
                failed(result, error)
            if owned:
                connection.close()
        result['duration_ms'] = round((time.monotonic()-started)*1000)
    return result


def emit(result, **fields):
    obs.event('admission.audit.completed' if result['status'] == 'ok' else 'admission.audit.failed',
              level=logging.INFO if result['status'] == 'ok' else logging.ERROR,
              **result, **fields, action='report_only', admission_blocked=False)


def claim(connection):
    """Session lock is already held. Short control -> result transaction."""
    with connection.cursor() as cur:
        cur.execute("SELECT category,lease_token,lease_until,next_at,"
                    "(lease_until>NOW(6)) AS leased,(next_at>NOW(6)) AS audit_delayed "
                    "FROM admission_audit_control WHERE scope_key='global' AND is_deleted=0 FOR UPDATE")
        state = cur.fetchone()
        if not state:
            raise RuntimeError('Admission audit global schedule is missing or archived')
        if state['leased'] or state['audit_delayed']:
            connection.rollback()
            return None
        if state['lease_token']:
            # An abandoned attempt must not publish success or immediately spin.
            cur.execute("UPDATE admission_audit_results SET status='incomplete',failure_count=LEAST(failure_count+1,1000000),"
                        "last_checked_at=NOW(6),next_at=NOW(6)+INTERVAL %s SECOND,report=%s "
                        "WHERE category=%s AND is_deleted=0",
                        (value('ADMISSION_AUDIT_RETRY_SECONDS'), db.encode(dict(empty_result(state['category']),
                         reason_code='executor_lost', reason='上次执行未在租约内提交结果，等待重新核查')),
                         state['category']))
        cur.execute('SELECT category,failure_count FROM admission_audit_results '
                    'FORCE INDEX(idx_admission_audit_due) WHERE is_deleted=0 AND next_at<=NOW(6) '
                    'AND category IN (%s,%s,%s,%s,%s,%s) ORDER BY next_at,id LIMIT 1 FOR UPDATE', CATEGORIES)
        row = cur.fetchone()
        if not row:
            cur.execute("UPDATE admission_audit_control SET category=NULL,lease_token=NULL,lease_until=NULL "
                        "WHERE scope_key='global' AND is_deleted=0")
            connection.commit()
            if state['lease_token']:
                emit(dict(empty_result(state['category']), reason_code='executor_lost',
                          reason='上次执行未在租约内提交结果，已安排退避重查'),
                     retry_after_seconds=value('ADMISSION_AUDIT_RETRY_SECONDS'))
            return None
        token = db.ident()
        cur.execute("UPDATE admission_audit_control SET category=%s,lease_token=%s,"
                    "lease_until=NOW(6)+INTERVAL %s SECOND WHERE scope_key='global' AND is_deleted=0",
                    (row['category'], token, value('ADMISSION_AUDIT_LEASE_SECONDS')))
        cur.execute("UPDATE admission_audit_results SET status='running',last_started_at=NOW(6) "
                    "WHERE category=%s AND is_deleted=0", (row['category'],))
    connection.commit()
    if state['lease_token']:
        emit(dict(empty_result(state['category']), reason_code='executor_lost',
                  reason='上次执行未在租约内提交结果，已安排退避重查'))
    return dict(row, lease_token=token)


def finish(connection, claimed, result):
    with connection.cursor() as cur:
        cur.execute("SELECT lease_token FROM admission_audit_control WHERE scope_key='global' AND is_deleted=0 "
                    "AND category=%s AND lease_token=%s AND lease_until>NOW(6) FOR UPDATE",
                    (claimed['category'], claimed['lease_token']))
        if not cur.fetchone():
            connection.rollback()
            return False
        ok = result['status'] == 'ok'
        failures = 0 if ok else min(claimed['failure_count']+1, 1000000)
        delay = value('ADMISSION_AUDIT_INTERVAL_SECONDS') if ok else min(
            value('ADMISSION_AUDIT_RETRY_MAX_SECONDS'), value('ADMISSION_AUDIT_RETRY_SECONDS') * 2**min(failures-1, 20))
        cur.execute('UPDATE admission_audit_results SET status=%s,last_checked_at=NOW(6),'
                    'last_success_at=IF(%s,NOW(6),last_success_at),failure_count=%s,report=%s,'
                    'next_at=NOW(6)+INTERVAL %s SECOND WHERE category=%s AND is_deleted=0',
                    (result['status'], ok, failures, db.encode(result), delay, claimed['category']))
        if cur.rowcount != 1:
            raise RuntimeError('Admission audit result row disappeared')
        cur.execute("UPDATE admission_audit_control SET category=NULL,lease_token=NULL,lease_until=NULL,"
                    "next_at=NOW(6)+INTERVAL %s SECOND WHERE scope_key='global' AND lease_token=%s AND is_deleted=0",
                    (value('ADMISSION_AUDIT_GAP_SECONDS'), claimed['lease_token']))
    connection.commit()
    emit(result, consecutive_failures=failures, retry_after_seconds=delay)
    return True


def tick():
    """At most one snapshot cluster-wide, including expired/stalled execution.

    Named lock lives on the SAME session as the snapshot. A stale process cannot
    open a second connection to continue work. Closing/death releases the lock;
    persisted token and expiry separately fence result publication.
    """
    with db.connect() as connection:
        with connection.cursor() as cur:
            cur.execute("SELECT GET_LOCK(CONCAT('admission-audit:',LEFT(SHA2(DATABASE(),256),40)),0) AS acquired")
            if not cur.fetchone()['acquired']:
                return False
        try:
            claimed = claim(connection)
            if claimed is None:
                return False
            result = audit_category(claimed['category'], connection)
            try:
                published = finish(connection, claimed, result)
            except Exception as error:
                emit(dict(result, status='incomplete', reason_code='result_persist_failed',
                          reason='核查结果未能确认保存，等待原租约到期后重新核查',
                          observed_status=result['status'], error_type=type(error).__name__,
                          error_reason=safe_reason(str(error))), result_persisted=False)
                raise
            if not published:
                obs.event('admission.audit.discarded', category=claimed['category'], reason_code='lease_lost',
                          duration_ms=result['duration_ms'], action='discard_stale_result')
            return True
        finally:
            connection.rollback()
            with connection.cursor() as cur:
                cur.execute("SELECT RELEASE_LOCK(CONCAT('admission-audit:',LEFT(SHA2(DATABASE(),256),40)))")


def run(stop):
    """One bounded diagnostic thread per identical indexer; no Milvus dependency."""
    failures = 0
    while not stop.is_set():
        try:
            tick()
            failures = 0
            delay = value('ADMISSION_AUDIT_POLL_SECONDS')
        except Exception as error:
            failures = min(failures+1, 1000000)
            delay = min(value('ADMISSION_AUDIT_RETRY_MAX_SECONDS'),
                        value('ADMISSION_AUDIT_RETRY_SECONDS')*2**min(failures-1, 20))
            emit(failed(empty_result('scheduler'), error), consecutive_failures=failures,
                 retry_after_seconds=delay)
        stop.wait(delay)
