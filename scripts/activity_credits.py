"""Operator-only, bounded activity sweep. See deploy/ACTIVITY_CREDITS.md."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

from scripts import credit_grants as grants
from shared import credit_ledger as ledger, db
from shared.credit_pricing import credit_units, format_credits
from shared.error_diagnostics import exception_details
from shared.settings import DATA
from shared.storage_budget import require_data_path


TARGET = credit_units(2000)
ACTOR = 'ops.activity'
SOURCES = {'login': ('login_sessions', 'pk_id'), 'create': ('conversation_create_receipts', 'id'),
           'turn': ('turns', 'sequence_id')}
USER_ACTIONS = ('user', 'copy', 'studio', 'approval', 'interaction')
PAGE = 32
FIXTURE = re.compile(r'real-[a-zA-Z0-9_-]+-[0-9a-f]{8,32}')


def _transaction(cur, apply):
    cur.execute('SET SESSION innodb_lock_wait_timeout=2, lock_wait_timeout=2, max_execution_time=2000')
    if not apply:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')


def post(owner, source, pk, *, apply, approval='isolated'):
    """One independently committed event. A preview returns only the prospective amount."""
    table, column = SOURCES[source]
    if type(pk) is not int or not 0 < pk < 2**63 or type(apply) is not bool:
        raise grants.Refused('invalid_activity')
    key = f'activity.{source}.{pk}'
    with db.tx() as cur:
        _transaction(cur, apply)
        # The user lock also serializes first grants before a credit account exists.
        cur.execute('SELECT id,username FROM accounts WHERE id=%s AND is_deleted=0'
                    + (' FOR UPDATE' if apply else ''), (owner,))
        user = cur.fetchone()
        if not user or user['id'] != owner or FIXTURE.fullmatch(user['username']):
            return 0
        condition = ' AND source IN %s' if source == 'turn' else ''
        args = (pk, owner, USER_ACTIONS) if condition else (pk, owner)
        cur.execute(f'SELECT owner_id FROM {table} WHERE {column}=%s AND owner_id=%s AND is_deleted=0'
                    + condition, args)
        if not cur.fetchone():
            return 0
        cur.execute('SELECT available_units,frozen_units,is_deleted FROM credit_accounts WHERE owner_id=%s'
                    + (' FOR UPDATE' if apply else ''), (owner,))
        account = cur.fetchone()
        if account and account['is_deleted']:
            raise grants.Refused('ledger_mismatch')
        gap = TARGET - (account['available_units'] + account['frozen_units'] if account else 0)
        if gap <= 0:
            return 0
        cur.execute('SELECT units FROM credit_transactions WHERE owner_id=%s AND op_key=%s AND part=0',
                    (owner, key))
        previous = cur.fetchone()
        units = previous['units'] if previous else gap
        batch = grants.Batch(key, ACTOR, approval, ((owner, units),))
        pending, _ = grants._audit(cur, batch)
        if not pending:
            return 0
        if previous or pending != {owner: gap}:
            raise grants.Refused('ledger_mismatch')
        if apply:
            receipt = ledger.grant(cur, owner, key, units=gap, actor=ACTOR, evidence=approval)
            if not receipt.posted or grants._audit(cur, batch)[0]:
                raise grants.Refused('ledger_mismatch')
        return gap


def page(source, after, *, apply):
    table, column = SOURCES[source]
    fields = ',source' if source == 'turn' else ''
    with db.tx() as cur:
        _transaction(cur, apply)
        # Scan unfiltered keys. A locking read waits for lower uncommitted inserts.
        cur.execute(f'SELECT {column} AS position_id,owner_id,is_deleted{fields} FROM {table} '
                    f'FORCE INDEX(PRIMARY) WHERE {column}>%s ORDER BY {column} LIMIT %s'
                    + (' FOR SHARE' if apply else ''), (after, PAGE))
        rows = cur.fetchall()
        eligible = {r['owner_id']: r['position_id'] for r in rows
                    if not r['is_deleted'] and (source != 'turn' or r['source'] in USER_ACTIONS)}
        if eligible:
            cur.execute('SELECT owner_id,available_units,frozen_units,is_deleted FROM credit_accounts '
                        'WHERE owner_id IN %s LIMIT %s', (tuple(eligible), PAGE))
            for row in cur.fetchall():
                if not row['is_deleted'] and row['available_units'] + row['frozen_units'] >= TARGET:
                    eligible.pop(row['owner_id'])
    return rows[-1]['position_id'] if rows else after, eligible, len(rows)


def _positions(value):
    return (type(value) is dict and value.keys() == SOURCES.keys() and
            all(type(n) is int and 0 <= n < 2**63 for n in value.values()))


def policy(record):
    if (not isinstance(record, dict) or set(record) != {'approval', 'start', 'cursor'} or
            not _positions(record['start']) or not _positions(record['cursor']) or
            any(record['cursor'][k] < v for k, v in record['start'].items()) or
            not isinstance(record['approval'], str) or
            not re.fullmatch('[A-Za-z0-9_.:-]{1,96}', record['approval'])):
        raise grants.Refused('invalid_checkpoint')
    identity = grants.Batch('activity.v1', ACTOR, record['approval'], ()).digest()
    return db.fingerprint([identity, TARGET, record['start'], USER_ACTIONS])


def save(path, record):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        name = Path(f.name)
        try:
            f.write(json.dumps(record, sort_keys=True).encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(name, path)
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            name.unlink(missing_ok=True)


def overdue():
    """Only inspect the oldest due item. The existing expiry worker alone releases it."""
    with db.tx() as cur:
        _transaction(cur, False)
        cur.execute("""SELECT deadline_us, CAST(UNIX_TIMESTAMP(NOW(6))*1000000 AS UNSIGNED) AS now_us
                       FROM credit_order_items FORCE INDEX(idx_credit_expiry)
                       WHERE state='frozen' AND is_deleted=0
                       AND deadline_us<=CAST(UNIX_TIMESTAMP(NOW(6))*1000000 AS UNSIGNED)
                       ORDER BY deadline_us,id LIMIT 1""")
        row = cur.fetchone()
    return (row['now_us'] - row['deadline_us']) // 1000000 if row else None


def sweep(path, approved=None):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or info.st_size > 4096 or info.st_nlink != 1):
        raise grants.Refused('private_checkpoint_required')
    record = json.loads(path.read_bytes(), object_pairs_hook=grants._unique)
    digest = policy(record)
    apply = approved is not None
    if apply and digest != approved:
        raise grants.Refused('approval_digest_mismatch')
    deadline = time.monotonic() + 15
    checked = count = total = 0
    full = []
    previewed = set()
    for source in SOURCES:
        start = record['cursor'][source]
        end, eligible, scanned = page(source, start, apply=apply)
        checked += scanned
        if scanned == PAGE:
            full.append(source)
        for owner, pk in eligible.items():
            if not apply and owner in previewed:
                continue
            if time.monotonic() >= deadline:
                raise grants.Refused('batch_deadline')
            units = post(owner, source, pk, apply=apply, approval=record['approval'])
            if units and not apply:
                previewed.add(owner)
            count += int(units > 0)
            total += units
        if apply and end > start:
            record['cursor'][source] = end
            save(path, record)
    return dict(ok=True, mode='apply' if apply else 'preview', digest=digest,
                scanned=checked, grants=count, credits=format_credits(total), full_pages=full, oldest_overdue_seconds=overdue())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', metavar='APPROVED_POLICY_DIGEST')
    args = parser.parse_args()
    try:
        directory = DATA / 'activity-credits'
        require_data_path(directory)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise grants.Refused('private_checkpoint_required')
        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            report = sweep(directory / 'checkpoint.json', args.apply)
        finally:
            os.close(fd)
    except Exception as exc:
        code = exc.args[0] if isinstance(exc, grants.Refused) else 'activity_credit_failed'
        if isinstance(exc, ledger.LedgerError):
            code = exc.failure.code
        report = dict(ok=False, code=code, phase='activity_credit', retryable=False,
                      side_effect_state='unknown' if args.apply is not None else 'none',
                      diagnostic=exception_details(exc))
    print(json.dumps(report, sort_keys=True))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
