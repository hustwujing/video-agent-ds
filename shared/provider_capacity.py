"""Global and media-domain provider budgets under one durable admission mutex."""
from .runtime_config import value


def blocked(cur, domain):
    """Return (reason, count, limit), or None with the mutex held until commit.

    The caller must insert its original request ledger row in this transaction,
    before any external call. Archiving never releases unknown/inflight requests
    or the rolling submission budget. Existing receipts bypass new admission.
    """
    if domain not in {'image', 'video'}:
        raise ValueError('Unsupported provider media domain')
    cur.execute("INSERT INTO media_admission(resource) VALUES ('provider') "
                "ON DUPLICATE KEY UPDATE resource=resource,is_deleted=0")
    cur.execute("SELECT resource FROM media_admission WHERE resource='provider' AND is_deleted=0 FOR UPDATE")
    checks = (
        ('inflight', 'PROVIDER_INFLIGHT_LIMIT',
         "SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_state) "
         "WHERE state IN ('submitting','accepted','unknown') LIMIT %s", ()),
        ('domain_inflight', 'PROVIDER_' + domain.upper() + '_INFLIGHT_LIMIT',
         "SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_domain_state) "
         "WHERE media_kind=%s AND state IN ('submitting','accepted','unknown') LIMIT %s", (domain,)),
        ('submission_rate', 'PROVIDER_REQUESTS_PER_MINUTE',
         "SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_created) "
         "WHERE created_at>=NOW(6)-INTERVAL 1 MINUTE LIMIT %s", ()),
        ('domain_submission_rate', 'PROVIDER_' + domain.upper() + '_REQUESTS_PER_MINUTE',
         "SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_domain_created) "
         "WHERE media_kind=%s AND created_at>=NOW(6)-INTERVAL 1 MINUTE LIMIT %s", (domain,)),
    )
    for reason, setting, sql, args in checks:
        limit=value(setting)
        if limit == 0:
            return reason, 0, 0
        # LIMIT is inside the aggregate: retain the original bounded scan and
        # rejection ordering, but do not transfer up to limit IDs to Python.
        cur.execute('SELECT COUNT(*) AS n FROM ('+sql+') AS bounded', (*args, limit))
        count=cur.fetchone()['n']
        if count >= limit:
            return reason, count, limit
    return None
