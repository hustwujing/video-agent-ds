"""Same-transaction credit postings. See deploy/CREDIT_LEDGER.md before use.

The caller owns authorization, parent locks, fencing, evidence and commit.
All exceptions must abort that transaction. Never deliver on an empty result,
a replay or a release. Rows returned here are internal, not public DTOs.
"""
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import re
import time

from pymysql.err import IntegrityError, OperationalError

from .credit_pricing import (
    MAX_CREDIT_UNITS, CreditPolicy, format_credits, price_image_units, price_video_units,
)
from .credit_settlement import CreditState, DeliveryState, ProviderState, Reason, decide_settlement
from .errors import Failure, OperationError


MAX_ITEMS = 100
MAX_PAGE = 100
_MAX_ID = (1 << 63) - 1
_NOW = 'CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED)'
_RECEIPT = """id,op_key,part,kind,units,available_before,available_after,frozen_before,
              frozen_after,account_version,order_key,target,original_key,reason,ctime"""
_DELTAS = {'grant': (1, 0), 'freeze': (-1, 1), 'settle': (0, -1),
           'release': (1, -1), 'refund': (1, 0)}


@dataclass(frozen=True, slots=True)
class Item:
    target: str
    media: str
    policy: CreditPolicy
    quantity: int
    reference_images: int
    ttl_seconds: int


@dataclass(frozen=True, slots=True, kw_only=True)
class Receipt:
    """Entries are historical on replay. Only a new settle permits publication."""
    reason: str
    entries: tuple[dict, ...] = ()
    replayed: bool = False

    @property
    def posted(self):
        return bool(self.entries) and not self.replayed

    @property
    def can_publish(self):
        return self.posted and self.entries[0]['kind'] == 'settle'


class LedgerError(OperationError):
    def __init__(self, code='credit_conflict', message='积分记录不一致', guidance='核对原交易并联系管理员'):
        super().__init__(Failure(code, message, 'credit_settlement', guidance))


def _positive(value, maximum=_MAX_ID):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError('invalid positive integer')


def _scope(owner, *keys):
    if type(owner) is not str or not re.fullmatch('[0-9a-f]{32}', owner):
        raise ValueError('invalid owner')
    for key in keys:
        if type(key) is not str or not re.fullmatch('[A-Za-z0-9_.:-]{1,96}', key):
            raise ValueError('invalid business key')


def _write(cur, owner, *keys):
    _scope(owner, *keys)
    if cur.connection.get_autocommit():
        raise ValueError('ledger writes require caller transaction')


def _digest(*facts):
    return hashlib.sha256(json.dumps(facts, separators=(',', ':')).encode()).hexdigest()


def _clock(cur):
    cur.execute(f'SELECT {_NOW} AS now_us')
    return cur.fetchone()['now_us']


def _account(cur, owner, *, lock):
    cur.execute("""SELECT available_units,frozen_units,version FROM credit_accounts
                   WHERE owner_id=%s AND is_deleted=0""" + (' FOR UPDATE' if lock else ''), (owner,))
    account = cur.fetchone()
    if not account:
        raise LedgerError('credit_account_missing', '尚无可用积分账户', '请联系管理员核对积分发放记录')
    return account


def balance(cur, owner):
    _scope(owner)
    return _account(cur, owner, lock=False)


def _receipt(cur, owner, key, digest, *, replayed=True):
    # The owner lock serializes writers. Use a current read even on a stale snapshot.
    cur.execute(f"""SELECT {_RECEIPT},request_hash,is_deleted FROM credit_transactions
                    WHERE owner_id=%s AND op_key=%s ORDER BY part LIMIT 2 FOR UPDATE""", (owner, key))
    rows = list(cur.fetchall())
    for row in rows:
        if row.pop('is_deleted') or row.pop('request_hash') != digest:
            raise LedgerError('credit_key_conflict', '积分操作号已用于其他内容')
    if not rows:
        if not replayed:
            raise LedgerError()
        return None
    return Receipt(reason=rows[0]['reason'], entries=tuple(rows), replayed=replayed)


def _post(cur, owner, account, key, digest, movements, *, actor, reason, evidence,
          order_key=None, target=None, original_key=None):
    available, frozen, version = account['available_units'], account['frozen_units'], account['version']
    rows = []
    for part, (kind, units) in enumerate(movements):
        _positive(units, MAX_CREDIT_UNITS)
        da, df = _DELTAS[kind]
        next_available, next_frozen = available + da * units, frozen + df * units
        if min(next_available, next_frozen) < 0 or next_available + next_frozen > MAX_CREDIT_UNITS:
            raise LedgerError('credit_range', '积分余额超出允许范围')
        version += 1
        rows.append((owner, key, part, digest, kind, units, available, next_available, frozen, next_frozen,
                     version, order_key, target, original_key, reason, actor, evidence))
        available, frozen = next_available, next_frozen
    cur.execute("""UPDATE credit_accounts SET available_units=%s,frozen_units=%s,version=%s
                   WHERE owner_id=%s AND version=%s AND is_deleted=0""",
                (available, frozen, version, owner, account['version']))
    if cur.rowcount != 1:
        raise LedgerError()
    cur.executemany("""INSERT INTO credit_transactions
        (owner_id,op_key,part,request_hash,kind,units,available_before,available_after,frozen_before,
         frozen_after,account_version,order_key,target,original_key,reason,actor,evidence)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", rows)
    return _receipt(cur, owner, key, digest, replayed=False)


def grant(cur, owner, key, *, units, actor, evidence):
    """key must be the stable approved grant batch identifier."""
    _write(cur, owner, key, actor, evidence)
    _positive(units, MAX_CREDIT_UNITS)
    digest = _digest('grant', units, actor, evidence)
    cur.execute('SELECT id FROM accounts WHERE id=%s AND is_deleted=0 FOR SHARE', (owner,))
    user = cur.fetchone()
    if not user or user['id'] != owner:
        raise LedgerError('credit_owner_missing', '积分用户不存在')
    cur.execute("""INSERT INTO credit_accounts (owner_id) VALUES (%s)
                   ON DUPLICATE KEY UPDATE owner_id=owner_id""", (owner,))
    account = _account(cur, owner, lock=True)
    return _receipt(cur, owner, key, digest) or _post(
        cur, owner, account, key, digest, [('grant', units)], actor=actor, reason='grant', evidence=evidence)


def _price(media, policy, quantity, references):
    if media == 'image':
        return price_image_units(policy, images=quantity, reference_images=references)
    if media == 'video' and type(references) is int and references == 0:
        return price_video_units(policy, billable_seconds=quantity)
    raise ValueError('invalid media or references')


def _terms(owner, items):
    if type(items) not in (list, tuple) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError('invalid items')
    terms = []
    targets = set()
    for item in items:
        if not isinstance(item, Item):
            raise ValueError('invalid item')
        _scope(owner, item.target)
        if item.target in targets:
            raise ValueError('duplicate target')
        targets.add(item.target)
        _positive(item.ttl_seconds, 2**31 - 1)
        policy = item.policy
        units = _price(item.media, policy, item.quantity, item.reference_images)
        _positive(units, MAX_CREDIT_UNITS)
        weights = tuple(format(Decimal(v), '.6f') for v in (
            policy.unit_weight, policy.reference_weight, policy.minimum))
        terms.append((item.target, item.media, item.quantity, item.reference_images,
                      *weights, units, item.ttl_seconds))
    return sorted(terms)


def freeze(cur, owner, key, *, approval_id, job_id, quote_digest, items):
    """Freeze a validated paid batch. key is also the order key."""
    _write(cur, owner, key, approval_id, job_id)
    if type(quote_digest) is not str or not re.fullmatch('[0-9a-f]{64}', quote_digest):
        raise ValueError('invalid quote digest')
    terms = _terms(owner, items)
    total = sum(row[-2] for row in terms)
    _positive(total, MAX_CREDIT_UNITS)
    digest = _digest('freeze', approval_id, job_id, quote_digest, terms)
    account = _account(cur, owner, lock=True)
    if receipt := _receipt(cur, owner, key, digest):
        return receipt
    available = account['available_units']
    if available < total:
        raise LedgerError('credit_insufficient',
                          f'需要 {format_credits(total)} 积分，可用 {format_credits(available)}，'
                          f'还差 {format_credits(total - available)}', '减少生成数量或补足积分后重新确认')
    try:
        cur.execute("""INSERT INTO credit_orders (owner_id,order_key,approval_id,job_id,quote_digest,total_units)
                       VALUES (%s,%s,%s,%s,%s,%s)""", (owner, key, approval_id, job_id, quote_digest, total))
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise LedgerError('credit_order_conflict', '原审批或任务已绑定积分订单') from exc
        raise
    now = _clock(cur)
    cur.executemany("""INSERT INTO credit_order_items
        (owner_id,order_key,target,media,quantity,reference_images,unit_weight,
         reference_weight,minimum,amount_units,deadline_us)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        [(owner, key, *row, now + ttl * 1_000_000) for *row, ttl in terms])
    return _post(cur, owner, account, key, digest, [('freeze', total)],
                 actor='approval', reason='freeze', evidence=approval_id, order_key=key)


def _item(cur, owner, order_key, target, *, job_id=None):
    cur.execute("""SELECT job_id FROM credit_orders WHERE owner_id=%s AND order_key=%s
                   AND is_deleted=0 FOR UPDATE""", (owner, order_key))
    order = cur.fetchone()
    if not order or (job_id is not None and job_id != order['job_id']):
        raise LedgerError()
    cur.execute("""SELECT id,state,decision_key,deadline_us,amount_units,settled_units,refunded_units,
                          media,reference_images,unit_weight,reference_weight,minimum
                   FROM credit_order_items WHERE owner_id=%s AND order_key=%s AND target=%s
                   AND is_deleted=0 FOR UPDATE""", (owner, order_key, target))
    item = cur.fetchone()
    if not item:
        raise LedgerError()
    return item


def resolve(cur, owner, key, *, order_key, job_id, target, provider: ProviderState, evidence,
            delivery=DeliveryState.PENDING, quantity=None, cancel_requested=False, cancel_supported=False):
    """Apply verified facts. Inspect Receipt.can_publish before publishing. No backdated recovery."""
    _write(cur, owner, key, order_key, job_id, target, evidence)
    if not isinstance(provider, ProviderState) or not isinstance(delivery, DeliveryState):
        raise ValueError('invalid facts')
    if delivery is DeliveryState.COMMITTED or (delivery is DeliveryState.PUBLISHING) != (quantity is not None):
        raise ValueError('quantity only for same-transaction delivery')
    if quantity is not None:
        _positive(quantity)
    if type(cancel_requested) is not bool or type(cancel_supported) is not bool:
        raise ValueError('invalid cancellation facts')
    digest = _digest('resolve', order_key, job_id, target, provider, evidence, delivery,
                     quantity, cancel_requested, cancel_supported)
    account = _account(cur, owner, lock=True)
    item = _item(cur, owner, order_key, target, job_id=job_id)
    if receipt := _receipt(cur, owner, key, digest):
        return receipt
    if item['state'] != CreditState.FROZEN:
        return Receipt(reason=Reason.ALREADY_CLOSED.value)
    charge = None
    if quantity is not None:
        policy = CreditPolicy(**{field: format(item[field], 'f')
                                 for field in ('unit_weight', 'reference_weight', 'minimum')})
        charge = _price(item['media'], policy, quantity, item['reference_images'])
    now = _clock(cur)
    decision = decide_settlement(
        state=CreditState.FROZEN, frozen_units=item['amount_units'], deadline=item['deadline_us'],
        now=now, provider=provider, delivery=delivery, cancel_requested=cancel_requested,
        cancel_supported=cancel_supported, charge_units=charge)
    if decision.state is CreditState.FROZEN:
        return Receipt(reason=decision.reason.value)
    cur.execute("""UPDATE credit_order_items SET state=%s,decision_key=%s,decided_us=%s,
                          delivered_quantity=%s,settled_units=%s,released_units=%s
                   WHERE id=%s AND state='frozen' AND is_deleted=0""",
                (decision.state.value, key, now, quantity if decision.settle_units else None,
                 decision.settle_units, decision.release_units, item['id']))
    if cur.rowcount != 1:
        raise LedgerError()
    movements = [(kind, amount) for kind, amount in (
        ('settle', decision.settle_units), ('release', decision.release_units)) if amount]
    return _post(cur, owner, account, key, digest, movements, actor='delivery',
                 reason=decision.reason.value, evidence=evidence, order_key=order_key, target=target)


def refund(cur, owner, key, *, order_key, target, settlement_key, units, actor, evidence):
    """key is a single authorized refund identity. Original posting is immutable."""
    _write(cur, owner, key, order_key, target, settlement_key, actor, evidence)
    _positive(units, MAX_CREDIT_UNITS)
    digest = _digest('refund', order_key, target, settlement_key, units, actor, evidence)
    account = _account(cur, owner, lock=True)
    item = _item(cur, owner, order_key, target)
    if receipt := _receipt(cur, owner, key, digest):
        return receipt
    if item['state'] != CreditState.SETTLED or item['decision_key'] != settlement_key:
        raise LedgerError('credit_refund_invalid', '未找到对应核销记录')
    cur.execute("""UPDATE credit_order_items SET refunded_units=refunded_units+%s
                   WHERE id=%s AND state='settled' AND is_deleted=0 AND decision_key=%s
                   AND settled_units-refunded_units >= %s""", (units, item['id'], settlement_key, units))
    if cur.rowcount != 1:
        raise LedgerError('credit_refund_exceeded', '退款超出剩余可退金额')
    return _post(cur, owner, account, key, digest, [('refund', units)], actor=actor, reason='refund',
                 evidence=evidence, order_key=order_key, target=target, original_key=settlement_key)


def history(cur, owner, *, before_id=None, limit=50):
    _scope(owner)
    _positive(limit, MAX_PAGE)
    if before_id is not None:
        _positive(before_id)
    boundary = ' AND id<%s' if before_id is not None else ''
    args = (owner, before_id, limit + 1) if boundary else (owner, limit + 1)
    cur.execute(f"""SELECT {_RECEIPT} FROM credit_transactions FORCE INDEX(idx_credit_history)
                    WHERE owner_id=%s AND is_deleted=0{boundary} ORDER BY id DESC LIMIT %s""", args)
    rows = list(cur.fetchall())
    more = len(rows) > limit
    return {'items': rows[:limit], 'has_more': more, 'next_cursor': rows[limit-1]['id'] if more else None}


def expired(cur, *, after=None, limit=50):
    """Internal discovery only. Recheck original facts and fencing before resolve."""
    _positive(limit, MAX_PAGE)
    deadline, row_id = (0, 0)
    if after is not None:
        if type(after) is not tuple or len(after) != 2:
            raise ValueError('invalid expiry cursor')
        deadline, row_id = after
        _positive(deadline)
        _positive(row_id)
    cur.execute(f"""SELECT id,owner_id,order_key,target,deadline_us FROM credit_order_items
                    WHERE state='frozen' AND is_deleted=0 AND deadline_us<={_NOW}
                    AND (deadline_us>%s OR (deadline_us=%s AND id>%s))
                    ORDER BY deadline_us,id LIMIT %s""", (deadline, deadline, row_id, limit))
    return list(cur.fetchall())


def reconcile_expired(transaction, *, lock_original, record_release, budget_seconds, after=None, limit=20):
    """Run one internal page, with a fresh transaction per candidate.

    lock_original must fence the business parent, check that no earlier
    delivery decision is outstanding, and return the original job id.
    record_release writes business events under those locks, without IO
    outside the transaction. Both callbacks must throw on failed fences.
    SQL deadlines are the caller's responsibility. The time budget bounds
    starting new work. The scheduler must revisit failures on later sweeps.
    """
    _positive(budget_seconds)
    end = time.monotonic() + budget_seconds
    with transaction() as cur:
        rows = expired(cur, after=after, limit=limit)
    released = skipped = 0
    failures = []
    cursor = after
    complete = len(rows) < limit
    for row in rows:
        if time.monotonic() >= end:
            complete = False
            break
        item_id = row['id']
        try:
            with transaction() as cur:
                job_id = lock_original(cur, row.copy())
                receipt = resolve(
                    cur, row['owner_id'], f'credit.expiry.{item_id}', order_key=row['order_key'],
                    job_id=job_id, target=row['target'], provider=ProviderState.UNKNOWN,
                    evidence=f"deadline.{row['deadline_us']}")
                if receipt.posted:
                    if receipt.reason != Reason.EXPIRED:
                        raise LedgerError()
                    record_release(cur, row.copy(), receipt)
            # Count only after commit. A replay must not republish an event.
            if receipt.posted:
                released += 1
            else:
                skipped += 1
        except LedgerError as exc:
            failures.append((item_id, exc.failure.code))
        except OperationalError as exc:
            if exc.args[0] not in (1205, 1213):
                raise
            failures.append((item_id, 'credit_lock_conflict'))
        cursor = (row['deadline_us'], item_id)
    return dict(released=released, skipped=skipped, failures=failures,
                complete=complete, next_cursor=None if complete else cursor)
