"""Operator only. Read a bounded approved manifest from stdin. See deploy/providers/credit-grants.md."""
import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shared import credit_ledger as ledger, db
from shared.credit_pricing import MAX_CREDIT_UNITS, credit_units, format_credits


MAX_INPUT = 16_384
MAX_USERS = 100
MAX_ROWS = 4096
BUDGET_SECONDS = 60


class Refused(Exception):
    """Fixed codes only. Never pass exception text, user or database values here."""


@dataclass(frozen=True)
class Batch:
    batch: str
    actor: str
    evidence: str
    grants: tuple[tuple[str, int], ...]

    def digest(self):
        database = os.getenv('XIAOBAI_DB_NAME')
        if not database:
            raise Refused('explicit_database_required')
        endpoint = (os.getenv('XIAOBAI_DB_HOST', '127.0.0.1'), os.getenv('XIAOBAI_DB_PORT', '13307'), database)
        return db.fingerprint(('grant-v1', endpoint, self.batch, self.actor, self.evidence, self.grants))


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise Refused('duplicate_field')
    return dict(pairs)


def parse(raw):
    if not 0 < len(raw) <= MAX_INPUT:
        raise Refused('input_size')
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError) as error:
        raise Refused('invalid_json') from error
    fields = ('batch', 'actor', 'evidence')
    if not isinstance(data, dict) or set(data) != {*fields, 'grants'}:
        raise Refused('manifest_fields')
    if any(type(data[k]) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', data[k]) for k in fields):
        raise Refused('approval_fields')
    rows = data['grants']
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_USERS:
        raise Refused('batch_size')
    grants = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'owner_id', 'credits'}:
            raise Refused('grant_fields')
        owner, amount = row['owner_id'], row['credits']
        if type(owner) is not str or not re.fullmatch('[0-9a-f]{32}', owner) or owner in grants:
            raise Refused('invalid_or_duplicate_owner')
        if type(amount) is not str or not re.fullmatch(r'[0-9]{1,14}(?:\.[0-9]{1,4})?', amount):
            raise Refused('invalid_amount')
        units = credit_units(amount)
        if not units:
            raise Refused('invalid_amount')
        grants[owner] = units
    if sum(grants.values()) > MAX_CREDIT_UNITS:
        raise Refused('batch_amount')
    return Batch(data['batch'], data['actor'], data['evidence'], tuple(sorted(grants.items())))


def _check(condition):
    if not condition:
        raise Refused('ledger_mismatch')


def _read(cur, sql, owners, limit=None):
    limit = MAX_ROWS if limit is None else limit
    cur.execute(sql, (owners, limit + 1))
    rows = cur.fetchall()
    if len(rows) > limit:
        raise Refused('audit_limit')
    return rows


def _audit(cur, batch):
    # Five indexed reads plus direct bindings share one snapshot. Never interpret a truncated page as a clean audit.
    wanted = dict(batch.grants)
    owners = tuple(wanted)
    active = _read(cur, """SELECT id FROM accounts FORCE INDEX(uk_account_id)
                           WHERE id IN %s AND is_deleted=0 LIMIT %s""", owners, MAX_USERS)
    if {r['id'] for r in active} != set(owners):
        raise Refused('owner_missing')
    accounts = _read(cur, """SELECT owner_id,available_units,frozen_units,version,is_deleted
                             FROM credit_accounts FORCE INDEX(uk_credit_owner)
                             WHERE owner_id IN %s LIMIT %s""", owners, MAX_USERS)
    actual = {}
    for r in accounts:
        _check(not r['is_deleted'])
        actual[r['owner_id']] = (r['available_units'], r['frozen_units'], r['version'])

    entries = _read(cur, """SELECT owner_id,op_key,part,kind,units,actor,evidence,request_hash,reason,
                                   available_before,available_after,frozen_before,frozen_after,
                                   account_version,order_key,target,original_key,is_deleted
                            FROM credit_transactions FORCE INDEX(idx_credit_history)
                            WHERE owner_id IN %s ORDER BY owner_id,is_deleted,id LIMIT %s""", owners)
    balances = {}
    frozen, movements = {}, Counter()
    deltas = {'grant': (1, 0), 'freeze': (-1, 1), 'settle': (0, -1), 'release': (1, -1), 'refund': (1, 0)}
    for r in entries:
        owner, kind, units = r['owner_id'], r['kind'], r['units']
        available, held, version = balances.get(owner, (0, 0, 0))
        _check(not r['is_deleted'] and kind in deltas and r['account_version'] == version + 1)
        _check((available, held) == (r['available_before'], r['frozen_before']))
        da, df = deltas[kind]
        available, held = available + da * units, held + df * units
        _check((available, held) == (r['available_after'], r['frozen_after']))
        _check(min(available, held) >= 0 and available + held <= MAX_CREDIT_UNITS)
        balances[owner] = (available, held, version + 1)
        if r['op_key'] == batch.batch:
            if (kind != 'grant' or units != wanted.get(owner) or r['actor'] != batch.actor
                    or r['evidence'] != batch.evidence):
                raise Refused('credit_key_conflict')
            del wanted[owner]
        if kind == 'grant':
            _check(r['part'] == 0 and r['reason'] == 'grant' and r['order_key'] is None)
            _check(r['request_hash'] == ledger._digest('grant', units, r['actor'], r['evidence']))
        elif kind == 'freeze':
            _check(r['order_key'] == r['op_key'] and r['part'] == 0)
            frozen[owner, r['order_key']] = units
        else:
            key = r['original_key'] if kind == 'refund' else r['op_key']
            movements[owner, r['order_key'], r['target'], key, kind] += units
    for owner, balance in actual.items():
        _check(balance == balances.get(owner, (0, 0, 0)))
    _check(balances.keys() <= actual.keys())

    orders = _read(cur, """SELECT owner_id,order_key,job_id,total_units,is_deleted
                           FROM credit_orders FORCE INDEX(uk_credit_order)
                           WHERE owner_id IN %s LIMIT %s""", owners)
    for r in orders:
        _check(not r['is_deleted'] and frozen.get((r['owner_id'], r['order_key'])) == r['total_units'])
    _check(len(orders) == len(frozen))
    items = _read(cur, """SELECT id,owner_id,order_key,target,decision_key,state,amount_units,
                                 deadline_us,CAST(UNIX_TIMESTAMP(ctime)*1000000 AS UNSIGNED) AS created_us,
                                 CAST(UNIX_TIMESTAMP(NOW(6))*1000000 AS UNSIGNED) AS now_us,
                                 settled_units,released_units,refunded_units,is_deleted
                          FROM credit_order_items FORCE INDEX(uk_credit_target)
                          WHERE owner_id IN %s LIMIT %s""", owners)
    jobs = {(row['owner_id'], row['order_key']): row['job_id'] for row in orders}
    direct = tuple(r['id'] for r in items if r['order_key'].startswith('direct.'))
    bindings = {}
    if direct:
        bindings = {b['credit_item_id']: b for b in _read(cur, """
            SELECT credit_item_id,job_id,target,delivery_digest IS NOT NULL AS delivered,
                   delivery_evidence IS NOT NULL AS evidenced
            FROM direct_execution_bindings FORCE INDEX(uk_direct_credit_item)
            WHERE credit_item_id IN %s LIMIT %s""", direct, len(direct))}
    totals, held = Counter(), Counter()
    overdue = overdue_units = oldest_us = 0
    for r in items:
        owner, order = r['owner_id'], r['order_key']
        _check(not r['is_deleted'] and r['state'] in ('frozen', 'settled', 'released'))
        if order.startswith('direct.'):
            binding = bindings.get(r['id'])
            if binding:
                _check((binding['job_id'], binding['target']) == (jobs.get((owner, order)), r['target']))
                _check(binding['delivered'] == binding['evidenced'])
            _check((r['state'] == 'settled') == bool(binding and binding['delivered']))
        totals[owner, order] += r['amount_units']
        if r['state'] == 'frozen':
            held[owner] += r['amount_units']
            oldest_us = max(oldest_us, r['now_us'] - r['created_us'])
            if r['deadline_us'] <= r['now_us']:
                overdue += 1
                overdue_units += r['amount_units']
        else:
            _check(r['amount_units'] == r['settled_units'] + r['released_units'])
        for kind, col in [('settle', 'settled_units'), ('release', 'released_units'), ('refund', 'refunded_units')]:
            key = (owner, order, r['target'], r['decision_key'], kind)
            _check(movements.pop(key, 0) == r[col])
    _check(not movements and totals == frozen)
    for owner, (available, locked, _) in actual.items():
        _check(held[owner] == locked)
        if available + locked + wanted.get(owner, 0) > MAX_CREDIT_UNITS:
            raise Refused('credit_range')
    if len(entries) + len(wanted) > MAX_ROWS:
        raise Refused('audit_limit')
    return wanted, dict(overdue_items=overdue, overdue_units=str(overdue_units),
                        oldest_hold_seconds=oldest_us // 1_000_000, direct_items=len(direct))


def _snapshot(batch):
    with db.tx() as cur:
        cur.execute('SET SESSION lock_wait_timeout=3, max_execution_time=3000')
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        return _audit(cur, batch)


def run(batch, *, apply=None, verify=False):
    digest = batch.digest()
    if apply is not None and (verify or apply != digest):
        raise Refused('approval_digest_mismatch')
    deadline = time.monotonic() + BUDGET_SECONDS
    pending, audit = _snapshot(batch)
    posted = 0
    if apply is not None:
        for owner, units in pending.items():
            if time.monotonic() >= deadline:
                raise Refused('batch_deadline')
            with db.tx() as cur:
                cur.execute('SET SESSION innodb_lock_wait_timeout=3, lock_wait_timeout=3')
                receipt = ledger.grant(cur, owner, batch.batch, units=units, actor=batch.actor, evidence=batch.evidence)
                _check(len(receipt.entries) == 1 and receipt.entries[0]['kind'] == 'grant'
                       and receipt.entries[0]['units'] == units)
            posted += int(receipt.posted)
        if pending:
            pending, audit = _snapshot(batch)
    mode = 'apply' if apply is not None else 'verify' if verify else 'preview'
    return dict(mode=mode, ok=mode == 'preview' or not pending, digest=digest, users=len(batch.grants),
                credits=format_credits(sum(units for _, units in batch.grants)),
                audit=audit, pending=len(pending), pending_credits=format_credits(sum(pending.values())), posted=posted)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused('arguments')


def main(argv=None, stream=None):
    parser = _Parser(allow_abbrev=False, description='Read an approved grant manifest from stdin. '
                     'Default is read-only preview. Requires explicit XIAOBAI_DB_NAME and the installed ledger. '
                     'On failure verify the same batch before resuming.')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--verify', action='store_true', help='read only, fail if any listed grant is missing')
    group.add_argument('--apply', metavar='APPROVED_DIGEST', help='post approved grants in per-user transactions')
    writing = False
    try:
        args = parser.parse_args(argv)
        batch = parse((stream or sys.stdin.buffer).read(MAX_INPUT + 1))
        writing = args.apply is not None
        report = run(batch, apply=args.apply, verify=args.verify)
    except (Refused, ledger.LedgerError) as error:
        code = error.args[0] if isinstance(error, Refused) else error.failure.code
        report = dict(ok=False, error=code, verify_original=writing)
    except Exception as error:
        report = dict(ok=False, error='operation_failed', verify_original=writing, category=type(error).__name__)
        if error.args and type(error.args[0]) is int and 0 < error.args[0] < 100000:
            report['errno'] = error.args[0]
    print(json.dumps(report, sort_keys=True))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
