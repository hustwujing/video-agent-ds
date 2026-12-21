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
    # The unique-key upsert already holds the exclusive row lock until commit.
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
    # One snapshot under the mutex. Each scalar has its own indexed bound.
    probes, params, budgets = [], [], []
    for reason, setting, sql, args in checks:
        limit = value(setting)
        budgets.append((reason, limit))
        probes.append(f'(SELECT COUNT(*) FROM ({sql}) AS bounded) AS n{len(probes)}')
        params.extend((*args, limit))
        if not limit:
            break
    cur.execute('SELECT ' + ','.join(probes), tuple(params))
    counts = cur.fetchone()
    for i, (reason, limit) in enumerate(budgets):
        count = counts[f'n{i}']
        if count >= limit:
            return reason, count, limit
    return None
