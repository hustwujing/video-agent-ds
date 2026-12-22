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


def balance(cur, owner, *, allow_unopened=False):
    _scope(owner)
    if not allow_unopened:
        return _account(cur, owner, lock=False)
    # No row means no grants yet. An archived row must never look like an empty account.
    cur.execute("""SELECT available_units,frozen_units,version,is_deleted FROM credit_accounts
                   WHERE owner_id=%s""", (owner,))
    account = cur.fetchone()
    if account and account.pop('is_deleted'):
        raise LedgerError()
    return account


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
    _append(cur, owner, account, (
        (key, part, digest, kind, units, order_key, target, original_key, reason, actor, evidence)
        for part, (kind, units) in enumerate(movements)))
    return _receipt(cur, owner, key, digest, replayed=False)


def _append(cur, owner, account, postings):
    available, frozen, version = account['available_units'], account['frozen_units'], account['version']
    rows = []
    for key, part, digest, kind, units, order_key, target, original_key, reason, actor, evidence in postings:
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
    if cur.rowcount != len(rows):
        raise LedgerError()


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


def history(cur, owner, *, before_id=None, limit=50, with_timestamp=False):
    _scope(owner)
    _positive(limit, MAX_PAGE)
    if before_id is not None:
        _positive(before_id)
    boundary = ' AND id<%s' if before_id is not None else ''
    args = (owner, before_id, limit + 1) if boundary else (owner, limit + 1)
    fields = _RECEIPT
    if with_timestamp:
        fields = """id,kind,units,available_before,available_after,frozen_before,frozen_after,
                    account_version,order_key,target,reason,
                    CAST(UNIX_TIMESTAMP(ctime)*1000000 AS UNSIGNED) AS created_us"""
    cur.execute(f"""SELECT {fields} FROM credit_transactions FORCE INDEX(idx_credit_history)
                    WHERE owner_id=%s AND is_deleted=0{boundary} ORDER BY id DESC LIMIT %s""", args)
    rows = list(cur.fetchall())
    more = len(rows) > limit
    return {'items': rows[:limit], 'has_more': more, 'next_cursor': rows[limit-1]['id'] if more else None}


def expired(cur, *, after=None, limit=50):
    """Internal discovery only. Recheck original facts and fencing before resolve."""
    _positive(limit, MAX_PAGE)
    deadline, row_id, through = 0, 0, None
    if after is not None:
        if type(after) is not tuple or len(after) != 3:
            raise ValueError('invalid expiry cursor')
        deadline, row_id, through = after
        _positive(through)
        _positive(deadline, through)
        _positive(row_id)
    # CURRENT_TIMESTAMP is constant within this statement. Carry that first
    # cutoff even across full pages so new expiries cannot starve earlier failures.
    cutoff = _NOW if through is None else '%s'
    bound = () if through is None else (through,)
    cur.execute(f"""SELECT id,owner_id,order_key,target,amount_units,deadline_us,{cutoff} AS sweep_us
                    FROM credit_order_items
                    WHERE state='frozen' AND is_deleted=0 AND deadline_us<={cutoff}
                    AND (deadline_us>%s OR (deadline_us=%s AND id>%s))
                    ORDER BY deadline_us,id LIMIT %s""", (*bound, *bound, deadline, deadline, row_id, limit))
    return list(cur.fetchall())


def expiry_cursor(row):
    return row['deadline_us'], row['id'], row['sweep_us']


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
        cursor = expiry_cursor(row)
    return dict(released=released, skipped=skipped, failures=failures,
                complete=complete, next_cursor=None if complete else cursor)


def _queued_manifest(cur, owner, order, job_id, approval, digest):
    from . import db
    from .direct_batch import approved_manifest
    from .runtime_config import OPTIONS

    maximum = OPTIONS['GENERATION_SCOPE_MAX_BYTES'][2]
    cur.execute("""SELECT id,owner_id,conversation_id,run_id,generation_domain,payload,
                          CAST(UNIX_TIMESTAMP(queue_deadline)*1000000 AS UNSIGNED) AS expires
                   FROM media_jobs WHERE id=%s AND owner_id=%s AND kind='run_generation'
                   AND status='queued' AND phase='queued' AND is_deleted=0 AND result IS NULL
                   AND started_at IS NULL AND finished_at IS NULL AND lease IS NULL AND lease_until IS NULL
                   AND JSON_STORAGE_SIZE(payload)<=%s FOR UPDATE""", (job_id, owner, maximum))
    job = cur.fetchone()
    if not job or (job['id'], job['owner_id']) != (job_id, owner):
        raise LedgerError()
    payload = db.decode(job['payload'])
    if (type(payload) is not dict or payload.get('_direct_order') != order
            or payload.get('approval_id') != approval or payload.get('quote_digest') != digest):
        raise LedgerError()
    cur.execute("""SELECT id,conversation_id,run_id,consumed_job_id,phase,scope FROM approvals
                   WHERE id=%s AND status='consumed' AND is_deleted=0 AND JSON_STORAGE_SIZE(scope)<=%s
                   FOR UPDATE""", (approval, maximum))
    row = cur.fetchone()
    if not row or (row['id'], row['conversation_id'], row['run_id'], row['consumed_job_id'], row['phase']) != (
            approval, job['conversation_id'], job['run_id'], job_id, payload.get('phase')):
        raise LedgerError()
    manifest = approved_manifest(db.decode(row['scope']), owner, job['conversation_id'], job['run_id'],
                                 job['generation_domain'], digest)
    if not manifest or list(manifest) != payload.get('shot_ids'):
        raise LedgerError()
    # Include archived requests and orphan bindings. The locked job fences all new intents.
    cur.execute('SELECT pk_id FROM provider_attempts WHERE job_id=%s LIMIT 1 FOR UPDATE', (job_id,))
    if cur.fetchone():
        raise LedgerError()
    cur.execute('SELECT id FROM direct_execution_bindings WHERE job_id=%s LIMIT 1 FOR UPDATE', (job_id,))
    if cur.fetchone():
        raise LedgerError()
    return job, manifest


def _batch_entries(cur, owner, keys):
    cur.execute(f"""SELECT {_RECEIPT},request_hash,actor,evidence,is_deleted,
                           CAST(UNIX_TIMESTAMP(ctime)*1000000 AS UNSIGNED) AS stamp
                    FROM credit_transactions FORCE INDEX(uk_credit_operation)
                    WHERE owner_id=%s AND op_key IN %s LIMIT %s FOR UPDATE""", (owner, tuple(keys), len(keys) + 1))
    entries = {}
    for row in cur.fetchall():
        if row['is_deleted'] or row['part'] or row['op_key'] in entries:
            raise LedgerError()
        entries[row['op_key']] = row
    return entries


def _original_freeze(cur, owner, order, job, approval, digest, manifest, account):
    cur.execute("""SELECT approval_id,job_id,quote_digest,total_units,
                          CAST(UNIX_TIMESTAMP(ctime)*1000000 AS UNSIGNED) AS stamp
                   FROM credit_orders WHERE owner_id=%s AND order_key=%s AND is_deleted=0 FOR UPDATE""",
                (owner, order))
    parent = cur.fetchone()
    total = sum(t.amount for t in manifest.values())
    if not parent or (parent['approval_id'], parent['job_id'], parent['quote_digest'], parent['total_units']) != (
            approval, job['id'], digest, total):
        raise LedgerError()
    cur.execute("""SELECT id,target,media,quantity,reference_images,unit_weight,reference_weight,minimum,
                          amount_units,deadline_us,state,decision_key,decided_us,delivered_quantity,
                          settled_units,released_units,refunded_units,is_deleted
                   FROM credit_order_items FORCE INDEX(uk_credit_target)
                   WHERE owner_id=%s AND order_key=%s ORDER BY target LIMIT %s FOR UPDATE""",
                (owner, order, MAX_ITEMS + 1))
    items = list(cur.fetchall())
    if [i['target'] for i in items] != list(manifest):
        raise LedgerError()
    terms, starts = [], set()
    for item in items:
        original = manifest[item['target']]
        if (item['is_deleted'] or item['media'] != job['generation_domain'] or not original.matches(item)
                or item['delivered_quantity'] is not None or item['settled_units'] or item['refunded_units']):
            raise LedgerError()
        starts.add(item['deadline_us'] - original.ttl_seconds * 1_000_000)
        weights = [format(item[k], '.6f') for k in ('unit_weight', 'reference_weight', 'minimum')]
        terms.append((item['target'], item['media'], item['quantity'], item['reference_images'],
                      *weights, item['amount_units'], original.ttl_seconds))
    freeze = _batch_entries(cur, owner, [order]).get(order)
    if (not freeze or freeze['request_hash'] != _digest('freeze', approval, job['id'], digest, terms)
            or (freeze['kind'], freeze['order_key'], freeze['target'], freeze['original_key'], freeze['units'],
                freeze['reason'], freeze['actor'], freeze['evidence']) != (
                    'freeze', order, None, None, total, 'freeze', 'approval', approval)
            or freeze['available_before'] - freeze['available_after'] != total
            or freeze['frozen_after'] - freeze['frozen_before'] != total
            or len(starts) != 1 or not parent['stamp'] <= starts.pop() <= freeze['stamp']):
        raise LedgerError()
    cur.execute("""SELECT available_after,frozen_after,account_version FROM credit_transactions
                   FORCE INDEX(idx_credit_history) WHERE owner_id=%s AND is_deleted=0
                   ORDER BY id DESC LIMIT 1 FOR UPDATE""", (owner,))
    latest = cur.fetchone()
    if (not latest or freeze['account_version'] > account['version']
            or (latest['available_after'], latest['frozen_after'], latest['account_version']) != (
                account['available_units'], account['frozen_units'], account['version'])):
        raise LedgerError()
    return items


def _release_receipt(cur, owner, keys, items, order, job_id, digest, reason, *, replayed):
    entries = _batch_entries(cur, owner, keys)
    rows = []
    for key, item in zip(keys, items, strict=True):
        row = entries.get(key)
        if (not row or (row['kind'], row['order_key'], row['target'], row['original_key'], row['units'],
                        row['reason'], row['actor'], row['evidence'], row['request_hash']) != (
                    'release', order, item['target'], None, item['amount_units'], reason,
                    'queue', job_id, _digest('unstarted', key, digest, reason, item['amount_units']))
                or row['available_after'] - row['available_before'] != item['amount_units']
                or row['frozen_before'] - row['frozen_after'] != item['amount_units']
                or rows and (row['available_before'], row['frozen_before'], row['account_version']) != (
                    rows[-1]['available_after'], rows[-1]['frozen_after'], rows[-1]['account_version'] + 1)):
            raise LedgerError()
        for field in ('request_hash', 'actor', 'evidence', 'is_deleted', 'stamp'):
            del row[field]
        rows.append(row)
    return Receipt(reason=reason, entries=tuple(rows), replayed=replayed)


def release_unstarted(cur, owner, *, order_key, job_id, approval_id, quote_digest, reason, close_queue=None):
    """Release one untouched direct batch under the conversation and job locks.

    The queue owner passes a transaction-local transition: only after proving
    queued and untouched, and before locking the credit account. Any exception
    must roll back the whole transaction. A replay never permits another event.
    """
    _write(cur, owner, order_key, job_id, approval_id)
    if (type(quote_digest) is not str or not re.fullmatch('[0-9a-f]{64}', quote_digest)
            or reason not in ('cancelled_before_send', 'expired', 'undeliverable')):
        raise ValueError('invalid unstarted release')
    job, manifest = _queued_manifest(cur, owner, order_key, job_id, approval_id, quote_digest)
    if close_queue is not None:
        close_queue()
    account = _account(cur, owner, lock=True)
    items = _original_freeze(cur, owner, order_key, job, approval_id, quote_digest, manifest, account)
    keys = [_digest('queued-release-v1', owner, order_key, job_id, approval_id, item['target']) for item in items]
    replayed = all(item['state'] == 'released' and item['decision_key'] == key and
                   item['released_units'] == item['amount_units'] for key, item in zip(keys, items, strict=True))
    if not replayed:
        if any(i['state'] != 'frozen' or i['decision_key'] is not None or i['decided_us'] is not None
               or i['released_units'] for i in items):
            raise LedgerError()
        now = _clock(cur)
        if reason == 'expired' and not (job['expires'] is not None and job['expires'] <= now
                                        or all(i['deadline_us'] <= now for i in items)):
            raise LedgerError()
        cases = ' '.join('WHEN %s THEN %s' for _ in items)
        params = [v for key, item in zip(keys, items, strict=True) for v in (item['id'], key)]
        cur.execute(f"""UPDATE credit_order_items FORCE INDEX(uk_credit_target)
                        SET state='released',decision_key=CASE id {cases} END,decided_us=%s,released_units=amount_units
                        WHERE owner_id=%s AND order_key=%s AND state='frozen' AND is_deleted=0""",
                    (*params, now, owner, order_key))
        if cur.rowcount != len(items):
            raise LedgerError()
        try:
            _append(cur, owner, account, (
                (key, 0, _digest('unstarted', key, quote_digest, reason, i['amount_units']), 'release',
                 i['amount_units'], order_key, i['target'], None, reason, 'queue', job_id)
                for key, i in zip(keys, items, strict=True)))
        except IntegrityError as exc:
            if exc.args[0] == 1062:
                raise LedgerError() from exc
            raise
    return _release_receipt(cur, owner, keys, items, order_key, job_id, quote_digest, reason, replayed=replayed)
