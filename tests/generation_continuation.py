"""V6 5s + 5s original approvals, immutable delivery and first-frame evidence. No paid calls."""
import asyncio
from time import monotonic

from shared import db, direct_channel, direct_inputs, direct_snapshot, direct_story, direct_tail, direct_takes
from shared.credit_pricing import credit_units, price_video_units
from shared.direct_media import MediaIntent
from v6_video_acceptance import require


def prices(offers):
    require(offers is not None, 'Original video offers not loaded')
    offer = offers.resolve('video', 'sed2', 'ark')
    require(offer.route.ref.route_id == 'ark-video', 'Original Ark route unavailable')
    result = {}
    for mode, count in (('text_to_video', 0), (direct_tail.MODE, 1)):
        intent = MediaIntent(mode, '固定机位拍摄窗边花瓶', '480p', '16:9', duration_sec=5, enable_audio=False)
        policy = offer.policy_for(intent, reference_images=count)
        result[mode] = price_video_units(policy, billable_seconds=5)
        require(result[mode] > 0, 'Expected separately priced original and continuation')
    return offer, result


def check_plan(state, root):
    offer, _ = prices(direct_channel.current())
    parent, child = state['video_shots']
    require([parent['shot_id'], child['continue_from_shot'], child['shot_id']] == ['shot_01', 'shot_01', 'shot_02']
            and not parent.get('continue_from_shot') and not any(row.get('takes') for row in (parent, child))
            and not direct_story._inputs(parent, 'video')
            and [(r['shot_id'], r['target_duration_ms']) for r in state['post_assembly']['video_sequence']]
            == [('shot_01', 5000), ('shot_02', 5000)], 'Expected two separate, ordered 5s shots')
    intent = direct_story._video(state, parent, direct_story._prompt(parent, None, root))
    direct_story._check_routes(parent, offer.route, intent)
    require(intent.mode == 'text_to_video' and intent.duration_sec == 5 and intent.enable_audio is False,
            'Expected original silent text shot')
    offer.policy_for(intent)
    offer.policy_for(direct_story.continuation_intent(state, child, offer.route, root), reference_images=1)


def before_consent(report, state):
    """Check actual public quote and the exact parent before authorizing the current order."""
    offer, rates = prices(direct_channel.current())
    attempt = report['jobs'][-1]
    target, = attempt['selected']
    quote = attempt['quote']
    item, = quote['items']
    child = target == report['child_shot_id']
    mode = direct_tail.MODE if child else 'text_to_video'
    expected = []
    if child:
        parents = ([report['reused_parent']] if 'reused_parent' in report else report['jobs'][:-1])
        parent, = parents
        require(parent.get('verified') is True and parent['selected'] == [report['parent_shot_id']]
                and parent['state'] == 'completed' and parent.get('wire_expected', {}).get('mode') == 'text_to_video'
                and state['video_shots'][1].get('continue_from_shot') == report['parent_shot_id'],
                'Unverified original parent, do not authorize another request')
        expected.append(dict(kind='video', asset_id=direct_takes.asset_id(parent['job_id'], report['parent_shot_id'])))
    else:
        require(target == report['parent_shot_id'] and len(report['jobs']) == 1 and 'reused_parent' not in report,
                'Unexpected repeat parent')
    require(quote['direct'] is True and quote['phase'] == 'smoke' and quote['domain'] == 'video'
            and (quote['model'], quote['provider'], quote['price_version']) == ('sed2', 'ark', offer.route.price_version)
            and item['id'] == target and item['mode'] == mode and item['duration_sec'] == 5
            and item['enable_audio'] is False and item['aspect_ratio'] == '16:9' and item['resolution'] == '480p'
            and item.get('references', []) == expected and not item.get('reference_asset_id')
            and credit_units(item['credits']) == credit_units(quote['estimated_credits']) == rates[mode],
            'Original approval price, model, reference or duration changed')


def transactions(rows, jobs, grant):
    """Only this artificial account: one grant and one freeze/settlement pair per exact target."""
    require(1 <= len(jobs) <= 2 and len(rows) == 1 + 2 * len(jobs)
            and len({j['approval_id'] for j in jobs}) == len({j['job_id'] for j in jobs}) == len(jobs),
            'Unexpected repeated or additional orders')
    available = credit_units(grant)
    expected = [(1, 'grant', available, available, 0)]
    for i, job in enumerate(jobs):
        units = credit_units(job['quote']['estimated_credits'])
        available -= units
        hold, paid = rows[2*i+1:2*i+3]
        require(available >= 0 and units > 0 and hold['order_key'] == paid['order_key'] == 'direct.'+job['approval_id']
                and [paid['target']] == job['selected'], 'Wrong order or target in credit transactions')
        expected.extend([(2*i+2, 'freeze', units, available, units), (2*i+3, 'settle', units, available, 0)])
    require([(r['account_version'], r['kind'], r['units'], r['available_after'], r['frozen_after'])
             for r in rows] == expected, 'Expected a single owned grant and exactly one settlement per shot')


def ledger(cur, flow, attempt):
    report, uid = flow.report, flow.case['uid']
    jobs = ([report['reused_parent']] if 'reused_parent' in report else []) + report['jobs']
    require(attempt in jobs and 1 <= len(jobs) <= 2, 'Unrecognized original attempt')
    cur.execute("""SELECT account_version,kind,units,available_after,frozen_after,order_key,target
                   FROM credit_transactions FORCE INDEX(idx_credit_history)
                   WHERE owner_id=%s AND is_deleted=0 ORDER BY id LIMIT 6""", (uid,))
    rows = list(cur.fetchall())
    transactions(rows, jobs, report['fixture_credits'])
    attempt['ledger'] = rows
    cur.execute("""SELECT j.payload->'$._direct_snapshot' AS snapshot,o.quote_digest,o.total_units
                   FROM media_jobs j JOIN credit_orders o ON o.job_id=j.id AND o.owner_id=j.owner_id
                   JOIN approvals a ON a.id=o.approval_id AND a.consumed_job_id=j.id
                   WHERE j.id=%s AND j.owner_id=%s AND j.conversation_id=%s AND j.run_id=%s
                   AND o.approval_id=%s AND o.order_key=%s AND j.payload->>'$.approval_id'=a.id
                   AND j.payload->>'$.quote_digest'=o.quote_digest AND a.scope->>'$.quote_digest'=o.quote_digest
                   AND JSON_STORAGE_SIZE(j.payload)<=262144 AND JSON_STORAGE_SIZE(a.scope)<=262144
                   AND j.is_deleted=0 AND a.is_deleted=0 AND o.is_deleted=0 LIMIT 1""",
                (attempt['job_id'], uid, flow.case['cid'], report['run_id'], attempt['approval_id'],
                 'direct.'+attempt['approval_id']))
    order = cur.fetchone()
    require(order and order['snapshot'] and order['total_units'] == credit_units(attempt['quote']['estimated_credits']),
            'Order, approved digest or price changed')
    digest = order['quote_digest']
    snapshot = db.decode(order['snapshot'])
    batch = direct_snapshot.batch_manifest(snapshot, expected_quote_digest=digest)
    require(batch.units == order['total_units'] and batch.targets == tuple(attempt['selected'])
            and batch.route.price_version == attempt['quote']['price_version'], 'Frozen terms changed')
    attempt['quote_digest'] = digest
    parent_asset = None
    if attempt['selected'] == [report.get('child_shot_id')]:
        parent = jobs[0]
        aid = direct_takes.asset_id(parent['job_id'], report['parent_shot_id'])
        cur.execute("""SELECT id,conversation_id,media_type,object_ref FROM assets
                       WHERE id=%s AND conversation_id=%s AND media_type='video/mp4' AND is_deleted=0
                       AND JSON_STORAGE_SIZE(object_ref)<=16384 LIMIT 1""", (aid, flow.case['cid']))
        parent_asset = cur.fetchone()
        require(parent_asset, 'Original authorized video is missing')
    return snapshot, parent_asset


def verify(flow, state, root, manifest, attempt, assets, snapshot, parent_asset):
    from generation_duration import verify_material
    report = flow.report
    target, = attempt['selected']
    index = direct_story._index(state, retained=True)
    shot = index[target][1]
    child = target == report.get('child_shot_id')
    key = dict(target=target, expected_quote_digest=attempt['quote_digest'])
    reference = None
    if child:
        parent = report.get('reused_parent') or report['jobs'][0]
        source = direct_tail.original(shot, index, report['run_id'], manifest, root)
        ref, = direct_snapshot.reference_identities(snapshot, expected_quote_digest=key['expected_quote_digest'])[target]
        binding = direct_tail.binding(ref, attempt['job_id'])
        require(parent.get('verified') and parent['selected'] == [source.parent] and source.job == parent['job_id']
                and parent['artifact']['sha256'] == source.sha256 and parent['artifact']['bytes'] == source.size
                and parent['artifact']['id'] == source.asset and parent['provider_receipts'][0]['task_id']
                != attempt['provider_receipts'][0]['task_id'] and source == direct_tail.validate(ref, target)
                and shot['continuation_binding'] == binding, 'Original parent, child task or binding changed')
        scope = direct_inputs.InputScope.from_parent(dict(owner_id=flow.case['uid'], id=flow.case['cid']),
                                                    owner_id=flow.case['uid'], conversation_id=flow.case['cid'])
        bound = scope.asset(parent_asset, kind='video')
        clip = asyncio.run(direct_tail.load(scope, bound, source, store=flow.store,
                                            deadline=monotonic()+60, expected=ref))
        reference = (clip,)
        attempt['continuation_binding'] = binding
    else:
        require(target == report['parent_shot_id'] and not shot.get('continue_from_shot')
                and not shot.get('continuation_binding'), 'Unexpected original parent identity')
    plan = direct_snapshot.decode_one(snapshot, reference=reference, **key)
    intent = plan.intent
    require((plan.route.model, plan.route.provider, plan.route.ref.route_id) == ('sed2', 'ark', 'ark-video')
            and intent.mode == (direct_tail.MODE if child else 'text_to_video')
            and intent.enable_audio is False and intent.duration_sec == 5
            and intent.resolution == '480p' and intent.aspect_ratio == '16:9', 'Unexpected frozen Ark profile')
    verify_material(flow, attempt, assets, shot, plan)
    attempt['wire_expected'].update(mode=intent.mode)
