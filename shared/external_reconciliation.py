"""Original-request reconciliation and explicit, audited local occupancy expiry.

Remote outcome and local occupancy are distinct. Expiry never proves cancellation
or billing settlement and never authorizes another submission of the same work.
"""
import logging
from threading import Lock

from . import db, telemetry as obs
from .error_diagnostics import exception_details, report
from .errors import record
from .runtime_config import value


def release_seconds(kind):
    if kind not in {'image', 'video', 'audio', 'music', 'text'}:
        raise ValueError('Unsupported upstream resource type')
    return value('PROVIDER_' + kind.upper() + '_UNKNOWN_RELEASE_SECONDS')


def expire_discovery():
    """One original model request per transaction; no replay or budget refund."""
    with db.tx() as cur:
        probe = "(SELECT id,job_id,request_key,error,unconfirmed_until FROM discovery_model_attempts FORCE INDEX(idx_discovery_expiry) WHERE state=%s AND unconfirmed_until<=NOW(6) ORDER BY unconfirmed_until,id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        cur.execute(probe+' UNION ALL '+probe, ('started','unknown'))
        row = min(cur.fetchall(), key=lambda row:(row['unconfirmed_until'],row['id']), default=None)
        if row is None:
            return False
        error = record(db.decode(row['error']))
        error['occupancy_expiry'] = {'remote_outcome': 'unknown', 'deadline': str(row['unconfirmed_until']),
                                     'local_occupancy_released': True}
        cur.execute("UPDATE discovery_model_attempts SET state='expired_unknown',error=%s WHERE id=%s",
                    (db.encode(error), row['id']))
    obs.event('discovery.occupancy_expired', job_id=row['job_id'], request_key=row['request_key'],
              side_effect_state='unknown', local_occupancy_released=True)
    return True


class _DirectExpiry:
    """Only a scheduling hint is local. The original SQL row fences every write."""

    def __init__(self):
        self.lock = Lock()
        self.after = None

    def __call__(self):
        from .direct_execution import expire_occupancy
        if not self.lock.acquire(blocking=False):
            return
        try:
            with db.tx() as cur:
                after, rows = expire_occupancy(cur, after=self.after)
            self.after = after
        finally:
            self.lock.release()
        for row in rows:
            report('provider.reconciliation', job_id=row['job_id'], request_key=row['request_key'],
                   media_kind=row['media_kind'], status='expired_unknown', outcome='unconfirmed',
                   reason='direct_unconfirmed_deadline', local_occupancy_released=True)


expire_direct = _DirectExpiry()


def run_once():
    try:
        expire_direct()
    except Exception as error:
        # A failed page retains its cursor. Do not starve other ledgers.
        report('provider.direct_expiry_failed', level=logging.ERROR, error_type=type(error).__name__,
               error_code='direct_expiry_failed', error_phase='reconciliation', retryable=True,
               side_effect_state='unknown', **exception_details(error))
    from .model_requests import expire_one
    expire_one()
    from .director_model_requests import expire_one as expire_director
    expire_director()
    expire_discovery()
