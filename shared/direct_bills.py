"""Operator-only, one authenticated provider statement line. No model calls or user postings."""
from decimal import Decimal
import json
import os
import re
from uuid import UUID

from . import db, direct_execution as host, direct_snapshot, provider_costs
from .direct_media import USAGE_PATHS, safe_report_field
from .media_routes import AcceptedRequest, ApprovedQuote, RouteQuote


MAX_MANIFEST = 16_384
_TRACE_PROTOCOLS = {'openai_image', 'happywan_video', 'pixverse_video'}
_COST_FIELDS = 'attempt_id,revision,account_scope,evidence,kind,unit,amount,confirmed,reversed_amount,is_deleted'


class Refused(Exception):
    """Only literal safe codes may cross the operator boundary."""


def require(ok, code):
    if not ok:
        raise Refused(code)


def _unique(pairs):
    row = dict(pairs)
    require(len(pairs) == len(row), 'duplicate_field')
    return row


def decode(raw):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_MANIFEST, 'manifest_size')
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise Refused('invalid_json') from None


def _matches(pattern, text):
    return type(text) is str and re.fullmatch(pattern, text) is not None


def _scope(account):
    require(_matches(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', account), 'invalid_account')


def _trace(text):
    require(_matches('[a-f0-9-]{36}', text), 'invalid_trace')
    try:
        identity = UUID(text)
    except ValueError:
        raise Refused('invalid_trace') from None
    require(identity.version == 4 and str(identity) == text, 'invalid_trace')


def parse(raw, account):
    _scope(account)
    data = decode(raw)
    require(type(data) is dict and set(data) == {'actor', 'reviewer', 'ticket', 'valid_from', 'valid_until',
                                                'original', 'statement'}, 'manifest_fields')
    require(all(_matches(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}', data[k]) for k in ('actor', 'reviewer', 'ticket'))
            and data['actor'].lower() != data['reviewer'].lower(), 'invalid_review')
    start, end = data['valid_from'], data['valid_until']
    require(type(start) is type(end) is int and 0 < start < end < 2**63 and end-start <= 3600, 'invalid_window')
    original, item = data['original'], data['statement']
    require(type(original) is dict and set(original) == {'binding_sha256', 'job_id', 'order_key', 'target', 'provider',
        'account_scope', 'region', 'route_id', 'route_version', 'request', 'submission_trace', 'task_id'}
        and all(type(v) is str or k == 'task_id' and v is None for k, v in original.items()), 'original_fields')
    _trace(original['submission_trace'])
    require(type(item) is dict and set(item) == {'provider', 'region', 'account_scope', 'match', 'match_id',
        'document_sha256', 'evidence', 'kind', 'charge_evidence', 'unit', 'amount'}, 'statement_fields')
    require(account == original['account_scope'] and all(item[k] == original[k] for k in
            ('account_scope', 'provider', 'region')), 'account_mismatch')
    field = 'task_id' if original['task_id'] is not None else 'submission_trace'
    require(item['match'] == field and item['match_id'] == original[field], 'external_identity_mismatch')
    require(_matches('[0-9a-f]{64}', item['document_sha256']), 'invalid_document_hash')
    require(_matches('[A-Z][A-Z0-9_]{0,31}', item['unit'])
            and _matches(r'(0|[1-9][0-9]{0,11})(\.[0-9]{1,6})?', item['amount']), 'invalid_amount')
    require(_matches(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}', item['evidence']), 'invalid_evidence')
    prior = item['charge_evidence']
    require(item['kind'] == 'charge' and prior is None or
            item['kind'] == 'reverse' and _matches(r'[A-Za-z0-9_.:-]{1,96}', prior)
            and prior != item['evidence'] and Decimal(item['amount']) > 0, 'invalid_charge_reference')
    return data


def digest(data):
    name = os.environ.get('XIAOBAI_DB_NAME')
    require(name, 'explicit_database_required')
    address = (os.getenv('XIAOBAI_DB_HOST', '127.0.0.1'), os.getenv('XIAOBAI_DB_PORT', '13307'), name)
    return db.fingerprint(('direct-bill/v1', address, data))


def pending(cur, account, *, after=0, limit=50):
    _scope(account)
    rows = host.pending_costs(cur, account, after=after, limit=limit)
    return dict(items=rows, next_after=rows[-1]['id'] if len(rows) == limit else None)


def _execution(row):
    try:
        original = db.decode(row['binding'])
        quote = dict(original['approved']['quote'])
        quote['route'] = direct_snapshot._route(quote['route'])
        approved = ApprovedQuote(RouteQuote(**quote), original['approved']['approval_id'])
        # A private correlation nonce, never a media lease or execution authority.
        e = host.Execution(**dict(original, approved=approved, lease=db.ident()))
        require(e.binding() == original and (e.job_id, e.target, e.route.account_scope) ==
                (row['job_id'], row['target'], row['account_scope']), 'binding_conflict')
        return e
    except (ValueError, TypeError, KeyError, RecursionError):
        raise Refused('binding_conflict') from None


_STAGES = ('accepted', 'pending', 'succeeded', 'completed', 'failed', 'cancelled')
# Only inspect reads these projections. Never select incident text or result references.
_REPORT_FIELDS = ", IF(JSON_STORAGE_SIZE(diagnostics)<=65536, JSON_OBJECT(" + ", ".join(
    f"'{key}', diagnostics->'$.{key}'" for key in ('provider_reported', *('usage_' + stage for stage in _STAGES))
) + "), NULL) AS reports"


def _reports(raw):
    data = db.decode(raw) or {}
    reported = data.get('provider_reported')
    require(reported is None or type(reported) is dict, 'invalid_report')
    result = {}
    for stage in _STAGES:
        snapshot = (reported or {}).get(stage)
        if snapshot is None:
            # Earlier observations stored only normalized integer counters.
            counters = data.get('usage_' + stage)
            if type(counters) is dict:
                fields = {USAGE_PATHS[key]: n for key, n in counters.items()
                          if key in USAGE_PATHS and type(n) is int and 0 <= n < 2**63}
                if fields:
                    result[stage] = dict(source=None, observed_at_us=None, fields=fields)
            continue
        require(type(snapshot) is dict and set(snapshot) == {'source', 'observed_at_us', 'fields'}
                and snapshot['source'] in ('submit', 'query')
                and type(snapshot['observed_at_us']) is int and 0 < snapshot['observed_at_us'] < 2**63,
                'invalid_report')
        fields = snapshot['fields']
        require(type(fields) is dict and 0 < len(fields) <= 64 and
                all(safe_report_field(k, v) for k, v in fields.items()), 'invalid_report')
        result[stage] = snapshot
    return result


def _load(cur, account, trace, *, locked=None, reports=False):
    _scope(account)
    _trace(trace)
    # Under write authorization, lock the original attempt first. This also
    # serializes against automatic observations and late task identifiers.
    fields = """SELECT pk_id,job_id,item_id,conversation_id,media_kind,request_key,task_id,state,reconcile_at,
                       LEFT(receipt->>'$.late_reconciliation.status',16) AS late_state,
                       receipt->'$.direct'=CAST('1' AS JSON) AS direct FROM provider_attempts """
    if locked is not None:
        cur.execute(fields + 'WHERE job_id=%s AND request_key=%s FOR UPDATE', (locked['job_id'], locked['request']))
        attempt = cur.fetchone()
    cur.execute(f"""SELECT job_id,target,attempt_id,credit_item_id,remote_identity,account_scope,submission_trace,
                          binding,cost_pending,delivery_digest IS NOT NULL AS delivery_recorded
                          {_REPORT_FIELDS if reports else ''}
                   FROM direct_execution_bindings WHERE submission_trace=%s AND account_scope=%s
                     AND JSON_STORAGE_SIZE(binding)<=%s""" + (' FOR UPDATE' if locked is not None else ''),
                (trace, account, MAX_MANIFEST))
    row = cur.fetchone()
    require(row and row['submission_trace'] == trace and row['account_scope'] == account, 'original_missing')
    if locked is None:
        cur.execute(fields + 'WHERE pk_id=%s', (row['attempt_id'],))
        attempt = cur.fetchone()
    e = _execution(row)
    require(attempt and attempt['direct'] == 1 and attempt['reconcile_at'] is None
            and attempt['state'] in host._PROVIDER and
            (attempt['pk_id'], attempt['job_id'], attempt['item_id'], attempt['conversation_id'],
             attempt['media_kind'], attempt['request_key']) ==
            (row['attempt_id'], e.job_id, e.target, e.conversation_id, e.route.adapter.role, e.request),
            'binding_conflict')
    task = attempt['task_id']
    if task is not None:
        AcceptedRequest(e.route, e.request, task)
    require(host._remote_identity(e, task) == row['remote_identity'], 'binding_conflict')
    anchor = db.fingerprint((e.binding(), row['attempt_id'], row['credit_item_id']))
    identity = dict(binding_sha256=anchor, job_id=e.job_id, order_key=e.order_key,
                    target=e.target, provider=e.route.provider, account_scope=account, region=e.route.region,
                    route_id=e.route.ref.route_id, route_version=e.route.ref.version, request=e.request,
                    submission_trace=trace, task_id=task)
    cur.execute(f"""SELECT {_COST_FIELDS} FROM provider_cost_events FORCE INDEX(uk_cost_attempt)
                    WHERE attempt_id=%s ORDER BY revision DESC LIMIT 1""", (row['attempt_id'],))
    last = cur.fetchone()
    require((not last or not last['is_deleted'] and last['account_scope'] == account)
            and bool(row['cost_pending']) == (not last or last['confirmed'] is None), 'cost_projection_conflict')
    execution = dict(attempt_state=attempt['state'], late_state=attempt['late_state'],
                     delivery_recorded=bool(row['delivery_recorded']))
    return identity, e, row['attempt_id'], last, execution, row.get('reports')


def inspect(cur, account, trace):
    identity, e, _, last, execution, raw = _load(cur, account, trace, reports=True)
    # Late evidence belongs to the expired attempt. Never send arbitrary receipt
    # data or fold mutable facts into the signed original request identity.
    if execution['late_state'] is not None:
        require(execution['attempt_state'] == 'expired_unknown'
                and execution['late_state'] in host._TERMINAL | {'accepted', 'unknown'}, 'binding_conflict')
    require(not execution['delivery_recorded'] or execution['attempt_state'] == 'completed', 'binding_conflict')
    summary = provider_costs.summarize(last)
    match = 'task_id' if identity['task_id'] is not None else (
        'submission_trace' if e.route.adapter.protocol in _TRACE_PROTOCOLS else None)
    return dict(original=identity, cost={k: str(v) if isinstance(v, Decimal) else v for k, v in summary.items()},
                execution=execution, provider_reported=_reports(raw), required_external_match=match)


def _check_rows(cur, statement, attempt, last):
    account, unit, amount = statement['account_scope'], statement['unit'], Decimal(statement['amount'])
    evidence, charge = statement['evidence'], statement['charge_evidence']
    keys = (evidence, charge) if charge else (evidence,)
    cur.execute(f"""SELECT {_COST_FIELDS} FROM provider_cost_events FORCE INDEX(uk_cost_evidence)
                    WHERE account_scope=%s AND evidence IN %s LIMIT 2""", (account, keys))
    rows = {row['evidence']: row for row in cur.fetchall()}
    require(not last or last['unit'] == unit, 'unit_conflict')
    for row in rows.values():
        require(last and not row['is_deleted'] and row['revision'] <= last['revision']
                and (row['attempt_id'], row['account_scope'], row['unit']) == (attempt, account, unit),
                'evidence_conflict')
    if charge:
        prior = rows.get(charge)
        require(prior and prior['kind'] == 'charge' and prior['amount'] == last['confirmed'], 'original_charge_missing')
    if evidence in rows:
        prior = rows[evidence]
        require((prior['kind'], prior['amount']) == (statement['kind'], amount)
                and last['confirmed'] == prior['confirmed'], 'evidence_conflict')
        return True
    if charge:
        require(last['reversed_amount'] + amount <= last['confirmed'], 'excess_reversal')
    else:
        require(not last or last['confirmed'] is None, 'already_charged')
    return False


def reconcile(cur, data, *, authorize=None):
    """Default read-only. Only the trusted CLI supplies a verified, exact authorization callback."""
    require(not cur.connection.get_autocommit(), 'transaction_required')
    original, item = data['original'], data['statement']
    identity, e, attempt, last, _, _ = _load(cur, original['account_scope'], original['submission_trace'],
                                         locked=original if authorize is not None else None)
    exists = _check_rows(cur, item, attempt, last)
    if exists and authorize is None and original['task_id'] is None:
        # A task ID may have arrived after the original trace-only posting.
        identity['task_id'] = None
    require(identity == original, 'original_changed')
    require(original['task_id'] is not None or e.route.adapter.protocol in _TRACE_PROTOCOLS, 'no_proven_link')
    if authorize is None:
        return exists
    require(authorize(cur, data) is True, 'unauthorized')
    posted = host.record_cost(cur, e, provider=item['provider'], account_scope=item['account_scope'],
                              request=e.request, task_id=original['task_id'], submission_trace=original['submission_trace'],
                              **{k: item[k] for k in ('kind', 'evidence', 'unit', 'amount')})
    require(posted is not exists and authorize(cur, data) is True, 'final_check_failed')
    return posted
