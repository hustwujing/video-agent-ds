"""Private one-request billing journal. No user postings, delivery or provider I/O.

The host verifies original route/account, evidence, business ownership and lease
before calling. Abort the caller transaction on any exception. Charge is a
single authoritative total, not an incremental or per-poll usage counter.
"""
from decimal import Decimal
import re

from pymysql.err import IntegrityError

from .errors import Failure, OperationError


_FIELDS = ('attempt_id,revision,account_scope,evidence,kind,unit,amount,confirmed,'
           'reversed_amount,is_deleted')


def _conflict():
    return OperationError(Failure('provider_cost_conflict', '供应商成本凭据待核查',
                                  'reconciliation', '保留原请求和账单，核对计费账户、单据与金额'))


def _attempt(cur, job, request):
    if (type(job) is not str or not re.fullmatch('[a-f0-9]{32}', job)
            or type(request) is not str or not re.fullmatch('[A-Za-z0-9_.:-]{1,96}', request)
            or cur.connection.get_autocommit()):
        raise ValueError('invalid provider request or transaction')
    # Keep archived identities. Legacy request columns may be case insensitive.
    cur.execute('SELECT pk_id,job_id,request_key FROM provider_attempts '
                'WHERE job_id=%s AND request_key=%s FOR UPDATE', (job, request))
    row = cur.fetchone()
    if not row or (row['job_id'], row['request_key']) != (job, request):
        raise _conflict()
    return row['pk_id']


def _latest(cur, attempt):
    cur.execute(f'SELECT {_FIELDS} FROM provider_cost_events FORCE INDEX(uk_cost_attempt) WHERE attempt_id=%s '
                'ORDER BY revision DESC LIMIT 1 FOR UPDATE', (attempt,))
    row = cur.fetchone()
    if row and row['is_deleted']:
        raise _conflict()
    return row


def inspect_cost(cur, job, request):
    """Current internal view under the original attempt lock."""
    return summarize(_latest(cur, _attempt(cur, job, request)))


def summarize(row):
    """Use the latest posting from a single consistent snapshot."""
    if row and row['is_deleted']:
        raise _conflict()
    if row is None:
        return dict(state='unknown', revision=0, unit=None, net=None)
    charge = row['confirmed']
    offset = row['reversed_amount']
    state = 'estimated' if charge is None else 'confirmed'
    if offset:
        state = 'reversed' if offset == charge else 'partially_reversed'
    return dict(state=state, revision=row['revision'], unit=row['unit'],
                estimate=row['amount'] if charge is None else None,
                charged=charge, reversed=offset, net=None if charge is None else charge - offset)


def record(cur, job, request, *, account_scope, evidence, kind, unit, amount):
    """Return True for a new posting, False for an exact replay, never commit."""
    if (any(type(v) is not str or not re.fullmatch('[A-Za-z0-9_.:-]{1,96}', v)
            for v in (account_scope, evidence))
            or kind not in ('estimate', 'charge', 'reverse')
            or type(unit) is not str or not re.fullmatch('[A-Z][A-Z0-9_]{0,31}', unit)
            or type(amount) is not str or not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,6})?', amount)):
        raise ValueError('invalid provider cost evidence')
    value = Decimal(amount)
    attempt = _attempt(cur, job, request)
    last = _latest(cur, attempt)
    cur.execute(f'SELECT {_FIELDS} FROM provider_cost_events '
                'WHERE account_scope=%s AND evidence=%s FOR UPDATE', (account_scope, evidence))
    prior = cur.fetchone()
    if prior:
        if (prior['is_deleted'] or prior['attempt_id'] != attempt or prior['kind'] != kind
                or prior['unit'] != unit or prior['amount'] != value):
            raise _conflict()
        return False
    if last and (last['account_scope'] != account_scope or last['unit'] != unit):
        raise _conflict()
    confirmed = last['confirmed'] if last else None
    offset = last['reversed_amount'] if last else Decimal(0)
    if kind == 'reverse':
        if confirmed is None or not value or offset + value > confirmed:
            raise _conflict()
        offset += value
    elif confirmed is not None or (last and kind == 'estimate'):
        raise _conflict()
    elif kind == 'charge':
        confirmed = value
    revision = last['revision'] + 1 if last else 1
    try:
        cur.execute('INSERT INTO provider_cost_events '
                    '(attempt_id,revision,account_scope,evidence,kind,unit,amount,confirmed,reversed_amount) '
                    'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                    (attempt, revision, account_scope, evidence, kind, unit, value, confirmed, offset))
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise _conflict() from exc
        raise
    if cur.rowcount != 1:
        raise _conflict()
    return True
