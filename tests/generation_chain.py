"""NEXT-007. Check one consumed order and the three original POST bodies against private receipts."""
import hashlib

from shared import db, direct_chain, direct_execution, direct_snapshot, direct_takes
from shared.credit_pricing import credit_units
from shared.direct_media import DirectMediaAdapter
from shared.media_errors import Scope
from shared.runtime_config import OPTIONS


def require(ok):
    if not ok:
        raise RuntimeError('NEXT-007 缺少同批原图、并行请求、唯一父绑定或实际交付证据')


def original(cur, attempt, case, assets):
    jid = attempt['job_id']
    require(sorted(attempt['selected']) == ['child', 'parent', 'sibling'])
    cur.execute("""SELECT payload->'$._direct_snapshot' AS original FROM media_jobs
                   WHERE id=%s AND conversation_id=%s AND owner_id=%s AND is_deleted=0
                     AND JSON_STORAGE_SIZE(payload)<=%s LIMIT 1""",
                (jid, case['cid'], case['uid'], OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]))
    snap = db.decode(cur.fetchone()['original'])
    digest = attempt['quote_digest']
    batch = direct_snapshot.batch_manifest(snap, expected_quote_digest=digest)
    require(batch.targets == ('child', 'parent', 'sibling') and batch.owner_id == case['uid']
            and batch.conversation_id == case['cid'] and batch.route.ref.route_id == 'ark-image')
    require(direct_snapshot.reference_identities(snap, expected_quote_digest=digest)
            == {'child': direct_chain.Parent('parent').identity()})
    aid = direct_takes.asset_id(jid, 'parent')
    parent, = [asset for asset in assets if asset['id'] == aid]
    ref = db.decode(parent['object_ref'])
    require(set(ref) == {'size', 'sha256'} and 32 < ref['size'] <= direct_chain.LIMIT)
    cur.execute("""SELECT target,diagnostics->'$.batch_parent' AS parent FROM direct_execution_bindings
                   WHERE job_id=%s AND is_deleted=0 AND (diagnostics IS NULL OR JSON_STORAGE_SIZE(diagnostics)<=65536)
                   ORDER BY target LIMIT 4""", (jid,))
    rows = list(cur.fetchall())
    require([r['target'] for r in rows] == list(batch.targets)
            and db.decode(rows[0]['parent']) == dict(target='parent', asset_id=aid, **ref)
            and rows[1]['parent'] is None and rows[2]['parent'] is None)
    attempt['parent_binding'] = db.decode(rows[0]['parent'])
    return snap


def ledger(cur, uid, attempt, budget, profile):
    """One grant and freeze, then one settlement for each exact target in commit order."""
    order = 'direct.' + attempt['approval_id']
    cur.execute("""SELECT approval_id,job_id,quote_digest,total_units FROM credit_orders
                   WHERE owner_id=%s AND order_key=%s AND is_deleted=0 LIMIT 1""", (uid, order))
    sale = cur.fetchone()
    total = credit_units(attempt['quote']['estimated_credits'])
    maximum = credit_units(budget['max_credits'])
    amounts = profile['target_units']
    require(sale and sale['approval_id'] == attempt['approval_id'] and sale['job_id'] == attempt['job_id']
            and sale['quote_digest'] == attempt['quote_digest'] == profile['quote_digest']
            and 0 < sale['total_units'] == total == profile['quoted_units'] == sum(amounts.values()) <= maximum
            and credit_units(attempt['reserved_credits']) == total == credit_units(budget['reserved_credits'])
            and credit_units(budget['remaining_credits']) == maximum - total)
    cur.execute("""SELECT account_version,kind,units,available_after,frozen_after,order_key,target
                   FROM credit_transactions FORCE INDEX(idx_credit_history)
                   WHERE owner_id=%s AND is_deleted=0 ORDER BY id LIMIT 6""", (uid,))
    rows = list(cur.fetchall())
    targets = [row['target'] for row in rows[2:]]
    require(len(rows) == 5 and set(targets) == set(amounts) == {'child', 'parent', 'sibling'}
            and targets.index('parent') < targets.index('child')
            and all(row['order_key'] == order for row in rows[1:]))
    left = total
    expected = [(1, 'grant', maximum, maximum, 0), (2, 'freeze', total, maximum - total, total)]
    for version, target in enumerate(targets, start=3):
        left -= amounts[target]
        expected.append((version, 'settle', amounts[target], maximum - total, left))
    require([(r['account_version'], r['kind'], r['units'], r['available_after'], r['frozen_after'])
             for r in rows] == expected)
    attempt['ledger'] = rows


def expected(snapshot, attempt, case, jpeg):
    parent = attempt['parent_binding']
    require(len(jpeg) == parent['size'] and hashlib.sha256(jpeg).hexdigest() == parent['sha256'])
    keys = {}
    for receipt in attempt['provider_receipts']:
        target = receipt['item_id']
        plan, _ = direct_snapshot.recover_one(snapshot, expected_quote_digest=attempt['quote_digest'], target=target)
        request = direct_execution.request_key(attempt['job_id'], target)
        require(request == receipt['request_key'])
        scope = Scope(case['uid'], attempt['job_id'], target, 'check', str(receipt['attempt_id']),
                      request, plan.route.ref.version)
        adapter = DirectMediaAdapter(plan.route, scope)
        wire = adapter.prepare(plan.intent, clips=(jpeg,) if target == 'child' else ())
        require(wire.path == '/images/generations' and wire.method == 'POST')
        keys[target] = dict(request_key=request, attempt=str(receipt['attempt_id']),
                            body_sha256=hashlib.sha256(wire.body).hexdigest(), body_bytes=len(wire.body))
    return dict(job_id=attempt['job_id'], conversation_id=case['cid'], turn_id=case['tid'], requests=keys)


def evidence(records, wanted):
    keys = wanted['requests']
    events = ('media.direct.observed', 'media.direct.parallel', 'media.direct.finishing')
    rows = [r for r in records if r.get('event') in events and
            (r.get('job_id') == wanted['job_id'] or r.get('conversation_id') == wanted['conversation_id'])]
    require(len(rows) == 5 and set(keys) == {'parent', 'sibling', 'child'}
            and all(r.get('_line_sha256') and all(r.get(k) == wanted[k] for k in
                    ('job_id', 'turn_id', 'conversation_id')) for r in rows))
    first, second, overlap, child, done = rows
    require(done['event'] == events[2] and done.get('committed') is True and done['status'] == 'completed'
            and done['asset_count'] == 3 and overlap['event'] == events[1]
            and type(overlap.get('overlap_ns')) is int and overlap['overlap_ns'] > 0
            and {overlap.get('request_key'), overlap.get('peer_request')}
            == {keys[t]['request_key'] for t in ('parent','sibling')})
    for target in keys:
        expected_row = keys[target]
        matches = [r for r in (first, second, child) if r.get('request_key') == expected_row['request_key']]
        require(len(matches) == 1 and (matches[0] is child) == (target == 'child'))
        row = matches[0]
        require(row.get('event') == events[0] and row.get('route') == 'ark-image'
                and row.get('operation') == 'submit' and row.get('state') == 'completed'
                and all(row.get(k) == v for k,v in expected_row.items()))
    return dict(complete=True, overlap_ns=overlap['overlap_ns'], requests=keys,
                line_sha256=[r['_line_sha256'] for r in rows])
