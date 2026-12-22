"""Authenticated, single-item credit and cost reads in a short caller transaction.

Parent shared locks prevent a first intent from appearing between reads.
A shared attempt lock fences cost writes. The credit item lock fences
settlement and refunds. All are acquired in the writer's order.
"""
from . import credit_ledger, provider_costs
from .direct_execution import _TERMINAL, request_key


def _progress(row, explanation, has_result):
    """Only committed item facts, never batch cancellation or transient worker activity."""
    provider = row['provider_state']
    if row['state'] == 'settled':
        return 'completed', '生成结果已交付'
    released = row['state'] == 'released'
    posting = '积分已解冻' if released else '积分待解冻'
    if explanation in ('expiry_pending', 'expired'):
        message = '生成请求未受理，本项已到期' if provider == 'rejected' else '本项已到期'
        return 'expired', message + '，' + posting
    if row['reason'] == 'cancelled_before_send':
        return 'cancelled', '已在提交前取消，积分已解冻'
    if row['reason'] == 'undeliverable':
        return 'failed', '本项未能交付，积分已解冻'

    if provider == 'cancelled':
        return 'cancelled', '已确认取消，' + posting
    if provider == 'rejected':
        return 'failed', '生成请求未受理，' + posting
    if provider == 'failed':
        return 'failed', '生成失败，' + posting
    if released:
        raise credit_ledger.LedgerError()

    if provider is None:
        return 'preparing', '尚未发起生成请求'
    if provider == 'submitting':
        return 'provider_submitting', '已准备提交，尚未确认受理'
    if provider == 'accepted':
        return 'provider_accepted', '已受理，等待生成结果'
    if provider in ('unknown', 'expired_unknown'):
        return 'provider_unconfirmed', '生成结果尚未确认，请勿重复提交'
    if provider == 'completed':
        if has_result:
            return 'artifact_pending', '已取得生成回执，等待校验和交付'
        return 'artifact_downloading', '已生成，等待取回结果'
    raise credit_ledger.LedgerError()


def _read(cur, owner, order, target, *, audit=False):
    credit_ledger._scope(owner, order, target)
    if cur.connection.get_autocommit():
        raise ValueError('order reads require caller transaction')
    # Immutable order-to-job mapping. No locks before the business parent.
    cur.execute("""SELECT job_id FROM credit_orders WHERE owner_id=%s AND order_key=%s
                   AND is_deleted=0""", (owner, order))
    parent = cur.fetchone()
    if not parent:
        raise credit_ledger.LedgerError('credit_order_missing', '未找到积分订单明细')
    job = parent['job_id']
    # Financial history survives archival of the original job and attempt.
    cur.execute('SELECT id,owner_id FROM media_jobs WHERE id=%s AND owner_id=%s FOR SHARE', (job, owner))
    if cur.fetchone() != dict(id=job, owner_id=owner):
        raise credit_ledger.LedgerError()
    key = request_key(job, target)
    # The projected receipt fragment is strictly internal, separate from the
    # locally final occupancy state. Never load arbitrary diagnostic payloads.
    late = ",LEFT(receipt->>'$.late_reconciliation.status',16) AS late_state" if audit else ""
    cur.execute(f"""SELECT pk_id,job_id,request_key,item_id,state{late} FROM provider_attempts
                   WHERE job_id=%s AND request_key=%s FOR SHARE""", (job, key))
    attempt = cur.fetchone()
    cur.execute("""SELECT attempt_id,credit_item_id,delivery_digest,result_ref IS NOT NULL AS has_result
                   FROM direct_execution_bindings
                   WHERE job_id=%s AND target=%s FOR SHARE""", (job, target))
    binding = cur.fetchone()
    cur.execute("""SELECT id,state,amount_units,settled_units,released_units,refunded_units,deadline_us,decision_key
                   FROM credit_order_items WHERE owner_id=%s AND order_key=%s AND target=%s
                   AND is_deleted=0 FOR SHARE""", (owner, order, target))
    row = cur.fetchone()
    if not row:
        raise credit_ledger.LedgerError('credit_order_missing', '未找到积分订单明细')
    if (bool(binding) != bool(attempt) or binding and (
            binding['credit_item_id'] != row['id'] or binding['attempt_id'] != attempt['pk_id']
            or (attempt['job_id'], attempt['request_key'], attempt['item_id']) != (job, key, target))):
        raise credit_ledger.LedgerError()
    reason = None
    if row['decision_key']:
        cur.execute("""SELECT reason FROM credit_transactions WHERE owner_id=%s AND op_key=%s
                       AND part=0 AND order_key=%s AND target=%s AND is_deleted=0 FOR SHARE""",
                    (owner, row['decision_key'], order, target))
        reason = (cur.fetchone() or {}).get('reason')
    row.update(reason=reason, delivery_digest=binding and binding['delivery_digest'],
               attempt_id=binding and binding['attempt_id'], provider_state=attempt and attempt['state'])
    if audit and attempt:
        late_state = attempt['late_state']
        if late_state is not None and (attempt['state'] != 'expired_unknown'
                                       or late_state not in _TERMINAL | {'accepted', 'unknown'}):
            raise credit_ledger.LedgerError()
        row['late_state'] = late_state
        cur.execute("""SELECT revision,unit,amount,confirmed,reversed_amount,is_deleted
                       FROM provider_cost_events FORCE INDEX(uk_cost_attempt)
                       WHERE attempt_id=%s ORDER BY revision DESC LIMIT 1 FOR SHARE""", (attempt['pk_id'],))
        row.update(cur.fetchone() or {})
    now_us = credit_ledger._clock(cur) if row['state'] == 'frozen' else None
    return customer_facts(row, has_result=bool(binding and binding['has_result']), now_us=now_us), row


def customer_facts(row, *, has_result, now_us):
    """Project one verified set of facts, from shared locks or a single consistent snapshot."""
    closed = row['state'] != 'frozen'
    delivered = row['state'] == 'settled'
    attempted = row['attempt_id'] is not None
    if (closed != bool(row['reason']) or attempted != bool(row['provider_state'])
            or delivered != bool(row['delivery_digest'])
            or delivered and (row['reason'] != 'delivered' or row['provider_state'] != 'completed')):
        raise credit_ledger.LedgerError()
    net = row['settled_units'] - row['refunded_units']
    explanation = 'refund' if row['refunded_units'] else row['reason']
    if not closed:
        # Read DB time after any wait for the item lock. Expiry is not a posting.
        if now_us >= row['deadline_us']:
            explanation = 'expiry_pending'
        else:
            explanation = {None: 'awaiting_submission', 'accepted': 'awaiting_provider',
                           'completed': 'awaiting_delivery', 'failed': 'release_pending',
                           'rejected': 'release_pending', 'cancelled': 'release_pending'}.get(
                               row['provider_state'], 'unconfirmed')
        bearer = 'pending'
    elif not attempted:
        bearer = 'none'
    elif not net:
        bearer = 'platform'
    elif row['refunded_units']:
        bearer = 'shared'
    else:
        bearer = 'user'
    stage, message = _progress(row, explanation, has_result)
    # Difference relative to the authorized ceiling, never a debt.
    facts = dict(state=row['state'], stage=stage, stage_message=message, quoted_units=row['amount_units'],
                 frozen_units=0 if closed else row['amount_units'], deadline_us=row['deadline_us'],
                 settled_units=row['settled_units'], released_units=row['released_units'],
                 refunded_units=row['refunded_units'], net_units=net,
                 difference_units=row['amount_units'] - net if closed else None,
                 bearer=bearer, reason=explanation,
                 decision_reason=row['reason'])
    return facts


def customer_item(cur, owner, order, target):
    """Allowlisted user facts. Never include the upstream bill or diagnostics."""
    return _read(cur, owner, order, target)[0]


def audit_item(cur, owner, order, target):
    """Internal only. Responsibility survives reversal, actual exposure can go to zero."""
    credits, row = _read(cur, owner, order, target, audit=True)
    cost = provider_costs.summarize(row if 'revision' in row else None)
    delivery = {'frozen': 'pending', 'released': 'not_delivered', 'settled': 'delivered'}
    return dict(credits=credits, delivery=delivery[credits['state']],
                provider=row.get('late_state') or row['provider_state'] or 'not_sent',
                attempt_state=row['provider_state'] or 'not_sent', cost=cost,
                platform_cost=cost['net'] if credits['bearer'] == 'platform' else None)
