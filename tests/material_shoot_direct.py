"""Direct media boundary for owned template and generation-control canaries."""
import asyncio
import time

from shared import db, direct_gesture, direct_channel, direct_execution, direct_takes, direct_video_refs, direct_story
from shared.credit_pricing import credit_units
from shared.errors import OperationError

CONTROL = dict(mode='text_to_video', duration_sec=4, resolution='480p',
               aspect_ratio='16:9', enable_audio=False)


class Unsupported(RuntimeError):
    """A capability boundary prevents the original assertion. Never a passing result."""
    def __init__(self, code, reason, required):
        self.record = dict(code=code, reason=reason, required=required, stage='before_generation')
        super().__init__(reason)


def available(required):
    try:
        catalog = direct_channel.current()
        if catalog is None:
            raise Unsupported('direct_catalog_unavailable', '直连生成目录尚未就绪，未下单', required)
        offer = catalog.resolve('video', 'sed2', 'ark')
    except OperationError as error:
        raise Unsupported(error.failure.code, '未开放 sed2 直连报价', required) from error
    if not any(all(row.get(k) == v for k, v in required.items()) for row in offer.samples):
        raise Unsupported('direct_profile_unavailable', '原视频规格未开放报价，保留原目标未下单', required)
    return offer


def template_boundary(scenario, *, consent_original_audio=False):
    required = {k:scenario[k] for k in ('aspect_ratio', 'enable_audio')}
    if scenario['blueprint'] == direct_gesture.BLUEPRINT:
        if scenario.get('selector') != 'paid_v3_gesture_control':
            raise Unsupported('direct_profile_unavailable', '只允许指定的手势控舞单镜验证', GESTURE)
        try:
            catalog = direct_channel.current()
            offer = catalog.resolve('video', 'happywan', 'dashscope') if catalog else None
        except OperationError:
            offer = None
        if (not offer or not any(all(s.get(k) == v for k,v in GESTURE.items()) for s in offer.samples)
                or scenario['variant'] != direct_gesture.VARIANT or scenario['shot_id'] != direct_gesture.TARGET
                or scenario['slots'] != {'Slot_Dancer': direct_gesture.CHARACTER}
                or required != dict(aspect_ratio='9:16', enable_audio=False)):
            raise Unsupported('direct_profile_unavailable', '未开放原手势控舞模板与原件的精确报价', GESTURE)
        if consent_original_audio is not True:
            raise Unsupported('original_audio_consent_required', '原片含声音，须明确允许完整原片送模', GESTURE)
        return
    if scenario['blueprint'] == 'bp_seawater_filter_rewrite':
        raise Unsupported('direct_dialogue_unavailable', '模板要求使用已验词、测时的新台词成品，不可发送预装音色样本代替',
                          dict(required, dialogue=True, prop='PR_FILTER_BLUE_CLEAN_DESIGN', dialogue_take=True))
    if scenario['blueprint'] == 'bp_trouble_maker':
        raise Unsupported('direct_character_binding_unavailable', '该模板的原角色和舞蹈组合不在允许生成的范围',
                          dict(required, blueprint=scenario['blueprint'], slots=sorted(scenario['slots'])))
    available(required)
    if scenario.get('slots'):
        try:
            direct_story._inputs({'slot_bindings':scenario['slots']}, 'video')
        except ValueError as error:
            raise Unsupported('direct_character_binding_unavailable', str(error),
                              dict(required, blueprint=scenario['blueprint'], slots=sorted(scenario['slots']))) from error


def source_clip_boundary():
    required = dict(aspect_ratio='16:9', enable_audio=True, source_clip_local=True,
                    blueprint='bp_huaqiang_maigua', shot_id='shot_03')
    try:
        direct_story._inputs(required, 'video')
    except ValueError as error:
        raise Unsupported('direct_source_clip_unavailable', str(error), required) from error
    available(dict(aspect_ratio='16:9', enable_audio=True))


def reshoot_boundary(*, consent_original_audio=False):
    # Validate the selector grammar before creating or uploading any test data.
    try:
        direct_video_refs.request(dict(shot_ids=['shot_01'], video_reference_asset_id='1'*32,
                                       image_reference_asset_id='2'*32), limit=1)
    except ValueError as error:
        raise Unsupported('direct_combined_visual_unavailable', str(error),
                          dict(reference_video='MP4', character_reference='PNG')) from error


    try:
        catalog = direct_channel.current()
        offer = catalog.resolve('video', 'happywan', 'dashscope') if catalog else None
    except OperationError:
        offer = None
    if not offer or not any(all(row.get(k) == v for k, v in RESHOOT.items()) for row in offer.samples):
        raise Unsupported('direct_combined_visual_unavailable', '未开放原角色图与五秒手势原片同传的报价，未下单', RESHOOT)
    if consent_original_audio is not True:
        raise Unsupported('original_audio_consent_required', '原片含声音，须明确允许完整原片送模', RESHOOT)
    return reshoot_authorization()


RESHOOT = dict(case='H1-D4', mode='dual_reference_to_video', duration_sec=5, resolution='480p',
               aspect_ratio='16:9', enable_audio=False, reference_images=1, reference_videos=1, reference_audios=0)
GESTURE = dict(RESHOOT, case='H1-G1', mode='template_to_video', resolution='720p', aspect_ratio='9:16')
GESTURE_ORIGINALS = {
    'image': dict(media_type='image/png', size=806385,
                  sha256='9a1c6ac5a41a9bc46026a80151617e1825ee50e07ae3fad05d04628eeea475c8'),
    'video': dict(media_type='video/mp4', size=1442005,
                  sha256='1323f3fe17c3d99aad998845270dc6887306f8b71b49316c46ab7ea3e79ccc71'),
}
ORIGINALS = {
    'image': dict(media_type='image/png', size=834564,
                  sha256='afc1e1ffe6135db84f80d1f99aea5d29b9ceafa5b6cbb648bd6d7fb745a744e3'),
    'video': dict(media_type='video/mp4', size=1442005,
                  sha256='1323f3fe17c3d99aad998845270dc6887306f8b71b49316c46ab7ea3e79ccc71'),
}


def reshoot_authorization():
    return dict(case=RESHOOT['case'], provider='dashscope', model='happywan', original_audio_consent=True,
                credits=300, originals={kind:dict(row) for kind,row in ORIGINALS.items()})


def check_reshoot_authorization(budget, case, plan, targets):
    fixture = budget.fixture(case)
    uploads = fixture['uploads']
    shot, = plan['video_shots']
    if (budget.report.get('original_audio_authorization') != reshoot_authorization()
            or fixture.get('original_audio_consent') is not True
            or targets != [shot['shot_id']]
            or direct_video_refs.attachments(shot) != (uploads['image_id'], uploads['video_id'])):
        raise ValueError('Missing authorization for the original H1-D4 attachments')


def settings(case, *, model='sed2', provider='ark'):
    from shared import agent_settings, generation_settings
    with db.tx() as cur:
        choice = generation_settings.resolve(cur, db.fence(cur, case['cid'], case['lease']))['video']
    if choice['model'] != model or choice.get('provider', 'ark') != provider:
        agent_settings.save_selection(case['uid'], case['cid'], 'video', model=model, provider=provider,
                                      profile=None, expected_revision=choice['selection_revision'],
                                      request_id=db.ident())
    with db.tx() as cur:
        return generation_settings.resolve(cur, db.fence(cur, case['cid'], case['lease']))


def validate_quote(quote, plan, targets):
    choices = plan['generation_settings']['video']
    offer = direct_channel.current().resolve('video', choices['model'], choices.get('provider'))
    route = offer.route
    expected = {row['shot_id']:row for row in plan['video_shots'] if row['shot_id'] in targets}
    if (quote.get('direct') is not True or quote.get('supports_cancel') is not route.reconciliation.supports_cancel
            or {k:quote.get(k) for k in ('model', 'provider', 'price_version')} != dict(
                model=route.model, provider=route.provider, price_version=route.price_version)
            or [row['id'] for row in quote['items']] != sorted(targets) or sorted(expected) != sorted(targets)):
        raise ValueError('Original direct generation profile changed')
    for item in quote['items']:
        row = expected[item['id']]
        template = plan.get('blueprint_id') == direct_gesture.BLUEPRINT
        if template:
            _, intent = direct_story.gesture_intent(plan, row, route, None)
            if (item.get('template_id') != direct_gesture.BLUEPRINT or item.get('original_audio_sent') is not True
                    or item.get('preserve_original') is not False or item['id'] != 'shot_01'):
                raise ValueError('Missing explicit template/audio transfer disclosure')
        else:
            intent = direct_story._video(plan, row, row['prompt'])
        spec = {key:getattr(intent, key) for key in CONTROL}
        if template or intent.mode == RESHOOT['mode']:
            expected_profile = GESTURE if template else RESHOOT
            image_id, video_id = direct_video_refs.attachments(row)
            if (item.get('original_audio_sent') is not True or item.get('preserve_original') is not False
                    or not template and 'template_id' in item
                    or route.ref.route_id != 'happywan' or route.provider != 'dashscope'
                    or spec != {key:expected_profile[key] for key in CONTROL}
                    or credit_units(item['credits']) != credit_units(600 if template else 300)
                    or item.get('references') != [dict(kind='image',asset_id=image_id),dict(kind='video',asset_id=video_id)]):
                raise ValueError('Original reshoot references, provider or approved price changed')
        if (any(item.get(key) != val for key, val in spec.items()) or not any(
                all(sample.get(k) == item.get(k) for k in spec) for sample in offer.samples)):
            raise ValueError('Direct quote differs from the original shot')


def ledger(cur, uid, attempt):
    """Each synthetic owner has exactly one approved, fully delivered order."""
    cur.execute("""SELECT account_version,kind,units,available_after,frozen_after,order_key,target
                   FROM credit_transactions FORCE INDEX(idx_credit_history)
                   WHERE owner_id=%s AND is_deleted=0 ORDER BY id LIMIT 6""",(uid,))
    rows = list(cur.fetchall())
    order = 'direct.'+attempt['approval_id']
    prices = {item['id']:credit_units(item['credits']) for item in attempt['quote']['items']}
    total = sum(prices.values())
    if (len(rows) != len(prices)+2 or len(rows) > 5 or total != credit_units(attempt['reserved_credits'])
            or [r['kind'] for r in rows] != ['grant','freeze']+['settle']*len(prices)
            or any(row['account_version'] != i for i,row in enumerate(rows, 1))
            or any(row['order_key'] != order for row in rows[1:])
            or any(row['units'] != total for row in rows[:2])
            or (rows[0]['available_after'],rows[0]['frozen_after']) != (total,0)
            or any(row['available_after'] != 0 for row in rows[1:])
            or rows[1]['frozen_after'] != total
            or {r['target']:r['units'] for r in rows[2:]} != prices):
        raise ValueError('Original grant, freeze or settlement ledger changed')
    frozen = total
    for row in rows[2:]:
        frozen -= row['units']
        if row['frozen_after'] != frozen:
            raise ValueError('Outstanding credit balance after direct delivery')
    return rows


def _check_reshoot(cur, case, attempt, receipt, uploads, *, template=False):
    from shared import direct_snapshot
    profile, originals = (GESTURE, GESTURE_ORIGINALS) if template else (RESHOOT, ORIGINALS)
    target, = attempt['shot_ids']
    jid, aid, rid = attempt['job_id'], attempt['approval_id'], attempt['run_id']
    cur.execute("""SELECT JSON_EXTRACT(payload,'$._direct_snapshot') AS original,
                          JSON_UNQUOTE(JSON_EXTRACT(payload,'$.quote_digest')) AS digest
                   FROM media_jobs WHERE id=%s AND owner_id=%s AND conversation_id=%s
                   AND run_id=%s AND is_deleted=0 AND JSON_STORAGE_SIZE(payload)<=1048576 LIMIT 1""",
                (jid, case['uid'], case['cid'], rid))
    row = cur.fetchone()
    batch, inputs = direct_snapshot._approved(db.decode(row['original']), row['digest'])
    (intent, refs), = inputs
    execution = batch.execution(target, approval_id=aid, job_id=jid, order_key='direct.'+aid, lease='0'*32)
    cur.execute("""SELECT binding FROM direct_execution_bindings FORCE INDEX(uk_direct_attempt)
                   WHERE attempt_id=%s AND is_deleted=0 AND JSON_STORAGE_SIZE(binding)<=65536 LIMIT 1""",
                (receipt['attempt_id'],))
    binding = db.decode(cur.fetchone()['binding'])
    if (any(getattr(intent,k)!=profile[k] for k in CONTROL) or batch.targets != (target,)
            or batch.owner_id != case['uid'] or batch.conversation_id != case['cid'] or batch.run_id != rid
            or batch.route.model != 'happywan' or batch.route.ref.route_id != 'happywan'
            or batch.route.provider != attempt['quote']['provider'] or batch.route.provider != 'dashscope'
            or batch.route.price_version != attempt['quote']['price_version']
            or batch.units != credit_units(600 if template else 300) or db.decode(db.encode(execution.binding())) != binding
            or attempt['dedupe_key'] != db.fingerprint(['direct-admission-v1',case['uid'],case['cid'],rid,
                                                       attempt['args'],batch.quote_digest])):
        raise RuntimeError('Reshoot execution is not bound to the approved inputs')
    for ref, kind in zip(refs, ('image','video'), strict=True):
        if (ref['kind'] != kind or ref['source'] != 'asset' or ref['asset_id'] != uploads[kind+'_id']
                or any(ref[key] != val for key,val in originals[kind].items())):
            raise RuntimeError('Reshoot did not use the two original attachments in order')
    attempt.update(reference_sha256=[r['sha256'] for r in refs], input_sha256=execution.input_digest,
                   quote_digest=batch.quote_digest)


def original_deliveries(budget, case, jid, result):
    """Bind the order, provider request, current Take, SQL asset and delivery hash."""
    from generation_domain_direct import originals
    from shared import direct_workspace
    from shared.objects import ObjectStore
    from shared.runtime_config import value
    attempt = budget.attempt(jid)
    check = dict(attempt, domain='video', selected=attempt['shot_ids'], result=result)
    targets = check['selected']
    with db.tx() as cur:
        receipts, assets = originals(cur, case, attempt['run_id'], check)
        selector = budget.report.get('active_case')
        if selector in ('paid_upload_reshoot','paid_v3_gesture_control'):
            receipt, = receipts
            _check_reshoot(cur, case, attempt, receipt, budget.fixture(case)['uploads'],
                           template=selector == 'paid_v3_gesture_control')
        attempt['credit_transactions'] = ledger(cur, case['uid'], attempt)
        cur.execute("""SELECT id FROM media_jobs WHERE id=%s AND conversation_id=%s AND dedupe_key=%s
                       AND is_deleted=0 AND (cancel_requested IS NOT NULL)=%s LIMIT 1""",
                    (jid, case['cid'], attempt['dedupe_key'],int(bool(attempt.get('cancel_intent')))))
        if not cur.fetchone():
            raise ValueError('Original job key or cancellation status changed')
        cur.execute("""SELECT workspace FROM conversations WHERE id=%s AND owner_id=%s AND lease=%s
                       AND lease_until>NOW(6) AND is_deleted=0 AND active_run=%s LIMIT 1""",
                    (case['cid'], case['uid'], case['lease'], attempt['run_id']))
        current = cur.fetchone()
        if not current:
            raise ValueError('The owned workspace is unavailable')
        ref = db.decode(current['workspace'])['runs/' + attempt['run_id'] + '/run_state.json']
    state = asyncio.run(direct_workspace.read_state(ObjectStore(), ref, deadline=time.monotonic()+value('TRANSFER_SECONDS')))
    if state['run_id'] != attempt['run_id']:
        raise ValueError('Published workspace run changed')
    shots = {s['shot_id']:s for s in state['video_shots']}
    if len(shots) != len(state['video_shots']):
        raise ValueError('Duplicate direct shot in workspace')
    receipt_by_item = {r['item_id']:r for r in receipts}
    delivered = []
    videos = result.get('video_results', [])
    if len(videos) != len(targets):
        raise ValueError('Wrong number of real video deliveries')
    for target in targets:
        receipt = receipt_by_item[target]
        asset_id = direct_takes.asset_id(jid, target)
        asset, = [a for a in assets if a['id'] == asset_id]
        video, = [v for v in videos if v.get('shot_id') == target]
        shot = shots[target]
        take, = shot['takes']
        if (video.get('status') != 'completed' or video.get('asset_id') != asset_id
                or shot.get('status') != 'completed' or shot.get('active_take_index') != 0
                or take['version'] != 1 or take['asset_id'] != asset_id or take['media_job_id'] != jid
                or take['task_id'] != receipt['request_key'] or take['sha256'] != receipt['delivery_digest']):
            raise ValueError('Original paid video does not match its Take')
        delivered.append((asset, dict(job_id=jid, shot_id=target, task_id=receipt['task_id'],
                                      request_key=receipt['request_key'], version=take['version'])))
    attempt['direct_receipts'] = receipts
    budget.save()
    return delivered


def settled(attempt, rows):
    expected = {item['id']:credit_units(item['credits']) for item in attempt['quote']['items']}
    receipts = attempt.get('direct_receipts', [])
    if (len(rows) != len(receipts) or len(rows) != len(expected)
            or sorted(r['item_id'] for r in rows) != sorted(expected)
            or sorted(r['item_id'] for r in receipts) != sorted(expected)):
        raise ValueError('Original direct payment receipts missing or duplicated')
    for row in rows:
        target = row['item_id']
        original, = (r for r in receipts if r['item_id'] == target)
        if (row['job_id'] != attempt['job_id'] or row['conversation_id'] != attempt['cid']
                or original['request_key'] != direct_execution.request_key(attempt['job_id'], target)
                or any(row[k] != original[k] for k in ('task_id', 'request_key', 'state', 'conversation_id'))
                or original['media_kind'] != 'video' or original['state'] != 'completed'
                or not original['task_id'] or not original['delivery_digest']
                or original['charged_target'] != target or original['settled_units'] != expected[target]):
            raise ValueError('Original task or settled user credits changed')
    if attempt.get('cancel_intent'):
        accepted = attempt.get('accepted_request', {})
        if (len(rows) != 1 or attempt['quote'].get('supports_cancel') is not False
                or attempt.get('cancel_intent') != {'job_id':attempt['job_id'], 'cid':attempt['cid']}
                or attempt.get('cancel_outcome') != 'cannot_cancel' or accepted.get('state') != 'accepted'
                or any(accepted.get(k) != rows[0][k] for k in (
                    'job_id', 'conversation_id', 'item_id', 'task_id', 'request_key'))):
            raise ValueError('Cannot confirm original unsupported cancellation and delivery')
    return sum(expected.values())
