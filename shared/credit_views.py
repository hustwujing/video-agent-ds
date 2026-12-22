"""Read-only, owner-scoped customer statements. No provider cost or diagnostic data."""
from datetime import datetime, timedelta, timezone

from . import credit_ledger as ledger, direct_order
from .credit_pricing import format_credits
from .direct_execution import request_key


_AMOUNTS = ('quoted', 'frozen', 'settled', 'released', 'refunded', 'net')
_REASONS = {
    ('grant', 'grant'): '积分发放',
    ('freeze', 'freeze'): '已按确认报价冻结，交付后结算',
    ('settle', 'delivered'): '已按实际交付核销',
    ('release', 'delivered'): '已解冻交付后的剩余预留积分',
    ('release', 'cancelled_before_send'): '提交前已取消，积分已解冻',
    ('release', 'expired'): '到期未交付，积分已解冻',
    ('release', 'undeliverable'): '未能交付，积分已解冻',
    ('release', 'provider_cancelled'): '已确认取消，积分已解冻',
    ('release', 'provider_failed'): '生成未成功，积分已解冻',
    ('refund', 'refund'): '已退回原核销积分',
}


def _check(ok):
    if not ok:
        raise ledger.LedgerError()


def _time(microseconds):
    seconds, micros = divmod(microseconds, 1_000_000)
    return (datetime.fromtimestamp(seconds, timezone.utc) + timedelta(microseconds=micros)).isoformat()


def balance(cur, owner):
    row = ledger.balance(cur, owner, allow_unopened=True)
    if row is None:
        return dict(account_exists=False, available='0.0000', frozen='0.0000', version='0')
    return dict(account_exists=True, available=format_credits(row['available_units']),
                frozen=format_credits(row['frozen_units']), version=str(row['version']))


def transactions(cur, owner, *, limit, before_id=None):
    page = ledger.history(cur, owner, limit=limit, before_id=before_id, with_timestamp=True)
    items = []
    for row in page['items']:
        kind = row['kind']
        message = _REASONS.get((kind, row['reason']))
        _check(message and bool(row['order_key']) == (kind != 'grant')
               and bool(row['target']) == (kind not in ('grant', 'freeze')))
        if row['order_key']:
            ledger._scope(owner, row['order_key'])
        if row['target']:
            ledger._scope(owner, row['target'])
        available, frozen = ledger._DELTAS[kind]
        _check(row['available_before'] + available * row['units'] == row['available_after']
               and row['frozen_before'] + frozen * row['units'] == row['frozen_after'])
        items.append(dict(version=str(row['account_version']), kind=kind, amount=format_credits(row['units']),
                          available_before=format_credits(row['available_before']),
                          available_after=format_credits(row['available_after']),
                          frozen_before=format_credits(row['frozen_before']),
                          frozen_after=format_credits(row['frozen_after']), order_key=row['order_key'],
                          target=row['target'], created_at=_time(row['created_us']), reason_message=message))
    return dict(page, items=items, page_size=limit)


def _requests(cur, parent, items):
    """Archived attempts are still evidence. Read only the original request and binding keys."""
    job = parent['id']
    requests = {row['target']: request_key(job, row['target']) for row in items}
    marks = ','.join(['%s'] * len(items))
    cur.execute(f"""SELECT pk_id,job_id,request_key,conversation_id,item_id,media_kind,state
                    FROM provider_attempts FORCE INDEX(uk_provider_request)
                    WHERE job_id=%s AND request_key IN ({marks}) LIMIT %s""",
                (job, *requests.values(), len(items)+1))
    attempts = {row['request_key']: row for row in cur.fetchall()}
    cur.execute(f"""SELECT job_id,target,attempt_id,credit_item_id,delivery_digest IS NOT NULL AS delivered,
                           result_ref IS NOT NULL AS has_result
                    FROM direct_execution_bindings FORCE INDEX(uk_direct_credit_item)
                    WHERE credit_item_id IN ({marks}) LIMIT %s""", (*[row['id'] for row in items], len(items)+1))
    links = {row['credit_item_id']: row for row in cur.fetchall()}
    for row in items:
        target = row['target']
        attempt = attempts.pop(requests[target], None)
        link = links.pop(row['id'], None)
        _check(bool(attempt) == bool(link))
        if attempt:
            _check((attempt['job_id'], attempt['conversation_id'], attempt['item_id'], attempt['media_kind'])
                   == (job, parent['conversation_id'], target, row['media']))
            _check((link['job_id'], link['target'], link['attempt_id']) == (job, target, attempt['pk_id']))
        row.update(attempt_id=link and link['attempt_id'], delivery_digest=link and link['delivered'],
                   provider_state=attempt and attempt['state'], has_result=bool(link and link['has_result']))
    _check(not attempts and not links)


def _movements(cur, owner, key, total, items):
    """Original freeze and decisions have at most two immutable postings each."""
    operations = [key] + [row['decision_key'] for row in items if row['decision_key']]
    marks = ','.join(['%s'] * len(operations))
    cur.execute(f"""SELECT op_key,part,kind,target,reason,units FROM credit_transactions
                    FORCE INDEX(uk_credit_operation)
                    WHERE owner_id=%s AND op_key IN ({marks}) AND order_key=%s AND is_deleted=0 LIMIT %s""",
                (owner, *operations, key, 2 * len(operations)+1))
    postings = {(row['op_key'], row['part']): row for row in cur.fetchall()}

    def verify(operation, part, kind, target, amount):
        row = postings.pop((operation, part), None)
        _check(row and (row['kind'], row['target'], row['units']) == (kind, target, amount)
               and (kind, row['reason']) in _REASONS)
        return row['reason']

    verify(key, 0, 'freeze', None, total)
    for row in items:
        decision = row['decision_key']
        row['reason'] = None
        if row['settled_units']:
            row['reason'] = verify(decision, 0, 'settle', row['target'], row['settled_units'])
        if row['released_units']:
            reason = verify(decision, int(bool(row['settled_units'])), 'release', row['target'], row['released_units'])
            _check((reason == 'delivered') == bool(row['settled_units']))
            row['reason'] = reason
    _check(not postings)


def _explain(facts):
    if facts['refunded_units']:
        return '已交付，原核销积分已部分退回' if facts['net_units'] else '已交付，原核销积分已全额退回'
    if facts['settled_units']:
        return '按实际交付核销，剩余预留积分已解冻' if facts['released_units'] else '按实际交付核销'
    return facts['stage_message']


def order(cur, owner, key):
    """First operation on a fresh db.tx cursor. Never mix locked reads with this snapshot."""
    ledger._scope(owner, key)
    _check(not cur.connection.get_autocommit())
    cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    cur.execute("""SELECT job_id,total_units,CAST(UNIX_TIMESTAMP(ctime)*1000000 AS UNSIGNED) AS created_us,
                          CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED) AS now_us
                   FROM credit_orders WHERE owner_id=%s AND order_key=%s AND is_deleted=0""", (owner, key))
    header = cur.fetchone()
    if not header:
        raise ledger.LedgerError('credit_order_missing', '未找到积分订单', '请从当前账号的积分流水重新打开')
    account = ledger.balance(cur, owner)
    cur.execute('SELECT id,owner_id,conversation_id,generation_domain FROM media_jobs WHERE id=%s AND owner_id=%s',
                (header['job_id'], owner))
    parent = cur.fetchone()
    _check(parent and (parent['id'], parent['owner_id']) == (header['job_id'], owner))
    cur.execute("""SELECT id,target,media,state,amount_units,settled_units,released_units,refunded_units,
                          deadline_us,decision_key,is_deleted FROM credit_order_items FORCE INDEX(uk_credit_target)
                   WHERE owner_id=%s AND order_key=%s ORDER BY target LIMIT %s""", (owner, key, ledger.MAX_ITEMS+1))
    rows = list(cur.fetchall())
    _check(1 <= len(rows) <= ledger.MAX_ITEMS and sum(i['amount_units'] for i in rows) == header['total_units'])
    for row in rows:
        ledger._scope(owner, row['target'])
        _check(not row['is_deleted'] and row['media'] in ('image', 'video')
               and row['media'] == parent['generation_domain'])
    _requests(cur, parent, rows)
    _movements(cur, owner, key, header['total_units'], rows)
    totals = dict.fromkeys(_AMOUNTS, 0)
    items = []
    for row in rows:
        facts = direct_order.customer_facts(row, has_result=row['has_result'], now_us=header['now_us'])
        item = {field: facts[field] for field in ('stage', 'stage_message', 'state', 'bearer')}
        for name in totals:
            units = facts[name + '_units']
            totals[name] += units
            item[name] = format_credits(units)
        difference = facts['difference_units']
        items.append(dict(item, target=row['target'], media=row['media'], deadline=_time(row['deadline_us']),
                          reason_message=_explain(facts),
                          difference=None if difference is None else format_credits(difference)))
    _check(totals['frozen'] <= account['frozen_units'])
    return dict(order_key=key, created_at=_time(header['created_us']), items=items, version=str(account['version']),
                **{name: format_credits(units) for name, units in totals.items()})
