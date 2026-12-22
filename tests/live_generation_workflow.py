"""Opt-in owned API journeys. A pending quote is never an authorization."""
import json
from pathlib import Path
import re
import tempfile
import time

from live_writer_workflow import compiled_state
from v6_video_acceptance import MAX_MEDIA_BYTES, digest, media_file, require

STAGES = {'design':('image',), 'design_video':('image','video'),
          'delivery':('image','video','post'), 'recovery':('image','video')}
PHASES = {'image':{'design'}, 'video':{'smoke','batch'}, 'post':{'post'}}
ID = re.compile('[a-f0-9]{32}')
SHA = re.compile('[a-f0-9]{64}')
MODELS = {'image':'seedream-5.0-pro', 'video':'sed2'}
ROUTES = {'image':'ark-image', 'video':'ark-video'}
PROMPT = ('做一个原创玩具短片。先用一张 clarify_choice 单选卡让我确认主角，两个选项标题分别为小青和小橙。'
          '小青是青色金属玩具机器人，小橙是橙色木质玩具机器人。等我选择再立项。'
          '16:9，480p，4 秒静音单镜头，主角在白色桌面上挥手，无对白、不加音乐。不要搜索或调用沙箱。'
          '选好后建一个 free_create 方案，含一张原创角色定妆图，创建时用 bind_to_shots="all" 绑定唯一镜头，不加其他来源，定妆图单独指定 1:1、2K（2048×2048），使用 seedream-5.0-pro，质量保持默认。'
          '先发方案剧本确认卡，确认后单独申请这张定妆图的报价。生成后先用 extract_qc 验图，再发 design_review 让我选。'
          '每个生成阶段等我点批准，不自动跳过确认。')
PROMPTS = {name:PROMPT + ('选定后停下，不申请视频。' if name == 'design' else
    '选定后只用原图作为唯一参考，申请 sed2 一次 4 秒 480p 16:9 静音图生视频报价。不接受改图、裁切或文生视频。' +
    ('拍完再申请整片合片确认，合片交付后停止。' if name == 'delivery' else '视频完成后停止，不合片。'))
    for name in STAGES}


def _offers():
    from shared import direct_channel, direct_offers, direct_runtime
    return direct_channel.current() or direct_offers.load_offers(direct_runtime.load_catalog())


def blocker(kind):
    """No live account, fee or restart when the approved source cannot be used."""
    if kind == 'design':
        return None
    from shared.direct_media import MediaIntent
    from shared.errors import OperationError
    from shared.media_capabilities import capabilities
    profile = capabilities('video', MODELS['video'], route=ROUTES['video'])
    spec = profile.get('reference_profiles', {}).get('design_to_video', {}).get('visual', {})
    if (spec.get('width'), spec.get('height'), spec.get('media_type'), spec.get('max_bytes')) != (
            2048, 2048, 'image/jpeg', 8 * 1024 * 1024):
        return dict(code='incompatible_original_design', expected='2048x2048', stage='video_reference')
    try:
        offers = _offers()
        image, video = (offers.resolve(k, MODELS[k]) for k in ('image', 'video'))
        if (image.route.ref.route_id != ROUTES['image'] or video.route.ref.route_id != ROUTES['video']
                or not any(s['case'] == 'A2-J1' and s['mode'] == 'design_to_video' for s in video.samples)):
            raise ValueError
        image.policy_for(MediaIntent('text_to_image', '原创定妆图', '2048x2048', '1:1'))
        video.policy_for(MediaIntent('design_to_video', '原图角色挥手', '480p', '16:9',
                                     duration_sec=4, enable_audio=False), reference_images=1)
    except (ValueError, OperationError, OSError):
        return dict(code='unavailable_design_profile', stage='video_reference')
    return None


def paid_rows(rows, cid):
    providers = rows('providers', 'SELECT pk_id,job_id,conversation_id,request_key,media_kind,item_id,task_id,state,'
                     "receipt->>'$.direct' AS direct FROM provider_attempts "
                     'FORCE INDEX(ix_provider_conversation) WHERE conversation_id=%s LIMIT 4', (cid,), 3)
    for index, attempt in enumerate(providers):
        # Project only hashes and settlement state. Never save raw snapshots,
        # private endpoint identities or the provider's result envelope.
        bound = rows(f'binding_{index}', "SELECT id,job_id,target,credit_item_id,delivery_digest,"
                     "binding->>'$.input_digest' AS input_digest,binding->>'$.batch_digest' AS batch_digest "
                     "FROM direct_execution_bindings FORCE INDEX(uk_direct_attempt) "
                     "WHERE attempt_id=%s AND is_deleted=0 LIMIT 1", (attempt['pk_id'],), 1)
        if bound:
            attempt.update(bound_id=bound[0]['id'], binding=bound[0])
            items = rows(f'item_{index}', 'SELECT target,state,amount_units,order_key,media,quantity,reference_images '
                         'FROM credit_order_items WHERE id=%s AND is_deleted=0 LIMIT 1',
                         (bound[0]['credit_item_id'],), 1)
            if items:
                attempt['settlement'] = items[0]
    rows('approvals', 'SELECT id,conversation_id,run_id,phase,status,consumed_job_id,scope FROM approvals '
         'FORCE INDEX(ix_approval_conv) WHERE conversation_id=%s AND is_deleted=0 LIMIT 5', (cid,), 4)
    rows('quotes', "SELECT ref_id,turn_id,JSON_EXTRACT(payload,'$.quote') AS quote FROM conversation_events "
         "FORCE INDEX(ix_event_kind) WHERE conversation_id=%s AND kind='approval.required' AND is_deleted=0 "
         'ORDER BY seq LIMIT 5', (cid,), 4)
    rows('links', "SELECT id,run_id,generation_domain,JSON_UNQUOTE(JSON_EXTRACT(payload,'$.approval_id')) AS approval_id,JSON_EXTRACT(payload,'$.shot_ids') AS targets,JSON_UNQUOTE(JSON_EXTRACT(payload,'$.quote_digest')) AS quote_digest "
         'FROM media_jobs FORCE INDEX(uk_media_dedupe) WHERE conversation_id=%s AND is_deleted=0 LIMIT 5', (cid,), 4)
    rows('decisions', 'SELECT gate_id,request_id FROM interaction_receipts FORCE INDEX(idx_interaction_receipt_page) '
         'WHERE conversation_id=%s AND is_deleted=0 LIMIT 6', (cid,), 5)
    rows('reviews', 'SELECT target_id,run_id,source_job_id,confirmation_gate_id,confirmation_revision,state,'
         "JSON_UNQUOTE(JSON_EXTRACT(object_ref,'$.sha256')) AS sha256 FROM design_review_states "
         'FORCE INDEX(uk_design_review) WHERE conversation_id=%s AND is_deleted=0 LIMIT 3', (cid,), 2)
    rows('creative', 'SELECT run_id,confirmed_hash,content_hash,confirmation_gate_id FROM creative_plans '
         'WHERE conversation_id=%s AND is_deleted=0 LIMIT 3', (cid,), 2)


def exact(items, label):
    require(len(items) == 1, 'Expected exactly one original ' + label)
    return items[0]


def quote_for(receipts, rid, domain, target):
    approval = exact([row for row in receipts['approvals'] if row['status'] == 'pending'], 'pending approval')
    require(not approval['consumed_job_id'], 'Already consumed')
    return original_quote(receipts, rid, domain, target, approval)


def original_quote(receipts, rid, domain, target, approval):
    from shared import db
    aid = approval['id']
    require(ID.fullmatch(aid) and approval['run_id'] == rid and approval['conversation_id'] == receipts['conversation_id'], 'Stale approval')
    event = exact([row for row in receipts['quotes'] if row['ref_id'] == aid], 'approval event')
    require(event['turn_id'] in {r['id'] for r in receipts['turns'] if r['status'] == 'completed'},
            'Unconfirmed quote turn')
    quote = db.decode(event['quote'])
    scope = db.decode(approval['scope'])
    require(approval['phase'] in PHASES[domain] and scope.get('run_id') == rid and scope.get('shot_ids') == [target]
            and all(obj.get('domain') == domain and obj.get('phase') == approval['phase'] for obj in (quote, scope)),
            'Approval phase, target or domain mismatch')
    item = exact(quote.get('items') or [], 'quoted item')
    from shared.credit_pricing import credit_units, format_credits
    amount = quote['estimated_credits']
    model = quote.get('model')
    require(item.get('id') == target and type(item.get('credits')) is type(amount)
            and item['credits'] == amount, 'Invalid item total')
    extra = {}
    if domain == 'post':
        require(type(amount) is int and amount == 0, 'Assembly cannot incur a generation fee')
    else:
        units = credit_units(amount)
        require(type(amount) is str and amount == format_credits(units) and units > 0
                and quote.get('direct') is True and model == MODELS[domain] == scope['generation_settings']['model']
                and quote.get('price_version') and quote.get('provider')
                and scope['direct_batch']['units'] == str(units) and SHA.fullmatch(scope['quote_digest'])
                and type(quote.get('expires_at')) is int
                and quote['expires_at'] == scope['direct_expires_us']//1000,
                'Unbound direct quote or invalid exact amount')
        extra = dict(quote_digest=scope['quote_digest'], provider=quote['provider'],
                     price_version=quote['price_version'], expires_at=quote['expires_at'])
        if domain == 'image':
            require(item['mode'] == 'text_to_image' and item['resolution'] == '2048x2048'
                    and item['aspect_ratio'] == '1:1' and not item.get('quality')
                    and not item.get('references') and not item.get('reference_asset_id'), 'Unexpected image profile')
        else:
            require(item['mode'] == 'design_to_video' and item.get('duration_sec') == 4
                    and item.get('enable_audio') is False and item['resolution'] == '480p'
                    and item['aspect_ratio'] == '16:9', 'Unexpected video profile')
            ref = exact(item.get('references') or [], 'original reference image')
            require(ref.get('kind') == 'image' and ID.fullmatch(ref.get('asset_id') or ''), 'Original design missing')
            extra['reference_asset_id'] = ref['asset_id']
    return {'approval_id':aid, 'domain':domain, 'phase':approval['phase'], 'target':target,
            'quote_sha256':db.fingerprint(quote), 'scope_sha256':db.fingerprint(scope),
            'model':model, 'credits':amount, 'quote_turn':event['turn_id'], **extra}


def approve(flow, stage):
    report = flow.report
    attempts, ceiling = report['attempts'], report['max_credits']
    require(type(ceiling) is int and 1 <= ceiling <= 100000 and len(attempts) < len(STAGES[flow.kind]),
            'Invalid authorization budget or stage')
    require(all(a.get('verified') and a['approval_id'] != stage['approval_id'] for a in attempts)
            and STAGES[flow.kind][len(attempts)] == stage['domain'], 'Previous stage not reconciled or duplicate approval')
    from shared.credit_pricing import credit_units, format_credits
    amount = credit_units(stage['credits'])
    total = sum(credit_units(a['credits']) for a in attempts) + amount
    require(total <= credit_units(ceiling) and (amount == 0 if stage['domain'] == 'post' else amount > 0),
            'Cumulative quote over budget or invalid amount')
    if stage['domain'] != 'post':
        require(stage['expires_at'] > time.time_ns()//1_000_000, 'Quote expired before approval')
        require(stage['provider'] == report['providers'][stage['domain']], 'Provider changed before approval')
    if stage['domain'] == 'video':
        require(stage['reference_asset_id'] == attempts[0]['artifact']['asset_id'], 'Design asset changed')
    attempts.append(stage)
    report['reserved_credits'] = format_credits(total)
    stage['status'] = 'approval_intent'
    flow.save()
    # The original approval ID is the API idempotency key. Do not retry, even on HTTP timeout.
    response = flow.request('POST', flow.path + '/approvals/' + stage['approval_id'] + '/approved', expected=(200,))
    require(response.get('status') == 'approved', 'Missing original approval decision')
    stage['status'] = 'approved'
    flow.save()


def choose(flow, kind, *, target=None):
    flow.wait_idle()
    card = exact(flow.cards(), kind + ' card')
    require(card['gate_type'] == kind and ID.fullmatch(card['id']), 'Unexpected confirmation card')
    reply = {'action':'confirm', 'revision':card['revision']}
    if kind == 'clarify_choice':
        option = exact([o for o in card['options'] if '小青' in o['label'] and '小橙' not in o['label']], 'original character')
        reply.update(action='select', selected_ids=[option['id']])
    elif kind == 'design_review':
        option = exact(card['options'], 'design')
        require(option.get('ref_token') == 'design:' + target and card['run_id'] == flow.report['run_id'],
                'Wrong original design')
        reply.update(action='select', selected_ids=[option['id']])
    else:
        require(card.get('run_id') and not card.get('script_task_id'), 'Expected a compiled plan card')
        flow.report['run_id'] = card['run_id']
    flow.report['gates'].append({'kind':kind, 'id':card['id'], **reply})
    flow.submit(flow.path + '/interactions/' + card['id'] + '/responses', reply)
    page = flow.request('GET', flow.path + '/interactions?limit=12')
    require(not page.get('next_cursor'), 'Unexpected card count')
    recorded = exact([item for item in page['items'] if item['id'] == card['id']], 'interaction receipt')
    response = recorded.get('response') or {}
    require(response.get('action') == reply['action'] and response.get('selected_ids',[]) == reply.get('selected_ids',[]),
            'Interaction receipt did not preserve the selection')


def targets(flow):
    state, sha = compiled_state(flow, flow.report['run_id'])
    design = exact(state.get('design_image_stage') or [], 'planned design')
    shot = exact(state['video_shots'], 'planned shot')
    require(shot['shot_state'] == 'generate' and shot['duration_sec'] == 4 and state.get('aspect_ratio') == '16:9'
            and state.get('resolution') == '480p' and design.get('aspect_ratio') == '1:1'
            and '小青' in json.dumps([design.get('prompt'),state['script_doc']], ensure_ascii=False),
            'Unexpected original character or duration')
    did = design['design_id']
    if flow.kind != 'design':
        from shared import direct_design, direct_story
        require(direct_design.linked(shot, direct_story._index(state)) is design, 'Design not bound to original shot')
        settings = state['generation_settings']['video']
        offer = _offers().resolve('video', settings['model'], settings.get('provider'))
        require(offer.route.provider == flow.report['providers']['video'], 'Video provider changed')
        intent = direct_story.design_intent(state, shot, offer.route, flow.directory)
        offer.policy_for(intent, reference_images=1)
    return {'image':did,'video':shot['shot_id'],'post':'post'}, sha


def job_for(flow, aid):
    from shared import db
    for _ in range(120):
        with db.tx() as cur:
            cur.execute('SELECT consumed_job_id,status FROM approvals WHERE id=%s AND conversation_id=%s '
                        'AND run_id=%s AND is_deleted=0 LIMIT 1', (aid, flow.cid, flow.report['run_id']))
            row = cur.fetchone()
        require(row and row['status'] in ('approved','consumed'), 'Original approval changed')
        if row['status'] == 'consumed':
            require(ID.fullmatch(row['consumed_job_id'] or ''), 'Original consumed job unavailable')
            return row['consumed_job_id']
        if time.monotonic() >= flow.deadline:
            break
        time.sleep(2)
    raise TimeoutError('No job for original approval; no replay')


def artifact(flow, stage, filename=None):
    from shared import db, direct_takes, process
    from shared.objects import ObjectStore
    jid = stage['job_id']
    media_type = 'image/' if stage['domain'] == 'image' else 'video/'
    with db.tx() as cur:
        if stage['domain'] == 'post':
            cur.execute('SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_conversation_name) '
                        'WHERE conversation_id=%s AND name LIKE %s AND is_deleted=0 LIMIT 17', (flow.cid, jid[:8]+'-%'))
            rows = cur.fetchall()
            require(len(rows) <= 16, 'Unexpected delivery count')
            asset = exact([r for r in rows if r['media_type'].startswith(media_type)
                           and filename and r['name'].endswith('-'+filename[:120])], 'assembly artifact')
        else:
            aid = direct_takes.asset_id(jid, stage['target'])
            cur.execute('SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id) '
                        'WHERE id=%s AND conversation_id=%s AND is_deleted=0 LIMIT 1', (aid,flow.cid))
            asset = cur.fetchone()
            require(asset and asset['media_type'].startswith(media_type)
                    and asset['name'] == aid+'-'+filename, 'Wrong delivered artifact')
    ref = db.decode(asset['object_ref'])
    require(0 < ref['size'] <= (20 * 1024**2 if media_type == 'image/' else MAX_MEDIA_BYTES), 'Unexpected artifact size')
    with tempfile.TemporaryDirectory(dir=flow.directory) as folder:
        path = Path(folder) / 'original'
        ObjectStore.attachments().get(ref, path)
        require(path.stat().st_size == ref['size'] and digest(path) == ref['sha256'], 'Original artifact changed')
        if media_type == 'image/':
            if flow.kind != 'design':
                require(ref['size'] <= 8 * 1024**2 and asset['media_type'] == 'image/jpeg',
                        'Unsupported design image')
                probe = process.run(['ffprobe','-v','error','-f','jpeg_pipe','-show_entries',
                                     'stream=codec_name,width,height','-of','json',str(path)],
                                    timeout=30, output_limit=65536, on_stderr=lambda _:None)
                require(not probe.returncode and json.loads(probe.stdout)['streams'] == [
                    dict(codec_name='mjpeg', width=2048, height=2048)], 'Unexpected original image profile')
            result = process.run(['ffmpeg','-v','error','-nostdin','-xerror','-threads','1','-i',str(path),
                                  '-map','0:v:0','-frames:v','1','-f','framehash','-'], timeout=30,
                                 output_limit=65536,on_stderr=lambda _:None)
            require(not result.returncode and any(r.startswith(b'0,') for r in result.stdout.splitlines()),
                    'Original image could not be decoded')
            detail = {'sha256':ref['sha256'], 'bytes':ref['size'], 'full_decode':True}
        else:
            detail = media_file(path, 4)
    return {'asset_id':asset['id'], **detail}


def verify_stage(flow, receipts, stage):
    from shared import db, direct_execution, direct_snapshot
    domain, jid, target = stage['domain'], stage['job_id'], stage['target']
    job = exact([r for r in receipts['jobs'] if r['id'] == jid], 'original job')
    require(job['status'] == 'completed' and job['phase'] == 'done', 'Media job not completed')
    if domain == 'post':
        state, sha = compiled_state(flow, flow.report['run_id'])
        output = exact(state.get('post_outputs') or [], 'assembly output')
        shot = exact(state['video_shots'], 'assembled shot')
        video = flow.report['attempts'][1]
        take = exact(shot['takes'], 'assembled take')
        require(state['phase'] == 'POST' and shot['shot_id'] == video['target']
                and shot['generated_local_path'] == take['local_path'] and take['media_job_id'] == video['job_id']
                and take['task_id'] == video['request_key'], 'Assembly does not reference the original shot')
        stage['artifact'] = artifact(flow, stage, Path(output['output_video']).name)
        require(all(stage['artifact'][key] == output[key] for key in ('width','height')), 'Assembly geometry mismatch')
        stage.update(state_sha256=sha, source_job_id=video['job_id'])
        return
    attempt = exact([r for r in receipts['providers'] if r['job_id'] == jid], 'provider request')
    key = direct_execution.request_key(jid, target)
    require(attempt['request_key'] == key and attempt['state'] == 'completed'
            and attempt['item_id'] == target and attempt['media_kind'] == domain, 'Wrong provider identity')
    state, sha = compiled_state(flow, flow.report['run_id'])
    item = exact(state['design_image_stage' if domain == 'image' else 'video_shots'], 'target')
    take = exact(item.get('takes') or [], 'original take')
    require(take['task_id'] == key and take['media_job_id'] == jid and take['model'] == stage['model']
            and take['route_used'] == ROUTES[domain] and take['input_history_status'] == 'recorded',
            'Wrong direct Take')
    with db.tx() as cur:
        cur.execute("SELECT JSON_EXTRACT(payload,'$._direct_snapshot') AS original FROM media_jobs "
                    "WHERE id=%s AND owner_id=%s AND conversation_id=%s AND is_deleted=0 "
                    "AND JSON_STORAGE_SIZE(payload)<=1048576 LIMIT 1", (jid, flow.uid, flow.cid))
        original = db.decode(cur.fetchone()['original'])
        cur.execute('SELECT binding FROM direct_execution_bindings WHERE id=%s AND is_deleted=0 '
                    'AND JSON_STORAGE_SIZE(binding)<=65536 LIMIT 1', (attempt['bound_id'],))
        binding = db.decode(cur.fetchone()['binding'])
    digest = stage['quote_digest']
    batch = direct_snapshot.batch_manifest(original, expected_quote_digest=digest)
    refs = direct_snapshot.reference_identities(original, expected_quote_digest=digest)
    e = batch.execution(target, approval_id=stage['approval_id'], job_id=jid,
                        order_key='direct.'+stage['approval_id'], lease='0'*32)
    require(batch.targets == (target,) and batch.owner_id == flow.uid and batch.conversation_id == flow.cid
            and batch.run_id == flow.report['run_id'] and batch.route.ref.route_id == ROUTES[domain]
            and batch.route.provider == stage['provider'] and batch.route.price_version == stage['price_version']
            and batch.route.model == stage['model'] and db.decode(db.encode(e.binding())) == binding,
            'Original input, approval or route changed')
    if domain == 'video':
        ref = exact(refs[target], 'authorized design reference')
        require(ref['asset_id'] == stage['reference_asset_id'] and ref['kind'] == 'image'
                and ref['media_type'] == 'image/jpeg' and ref['source'] == 'asset'
                and ref['owner_id'] == flow.uid and ref['conversation_id'] == flow.cid
                and ref['size'] == flow.report['attempts'][0]['artifact']['bytes']
                and ref['sha256'] == flow.report['attempts'][0]['artifact']['sha256'], 'Design bytes changed')
        stage['reference_sha256'] = ref['sha256']
    else:
        require(not refs, 'Unexpected image reference')
    stage.update(input_sha256=e.input_digest, task_id=attempt['task_id'], request_key=key, state_sha256=sha)
    stage['artifact'] = artifact(flow, stage, target+Path(take['local_path']).suffix)
    require(stage['artifact']['asset_id'] == take['asset_id'] and take['sha256'] == stage['artifact']['sha256']
            and take['size'] == stage['artifact']['bytes'], 'Take differs from delivered asset')
    verify_charge(stage, attempt)


def verify_charge(stage, attempt):
    from shared.credit_pricing import credit_units
    bound, item = attempt['binding'], attempt['settlement']
    image = stage['domain'] == 'image'
    require(attempt['direct'] == '1' and (attempt['task_id'] is None if image else bool(attempt['task_id']))
            and bound['job_id'] == stage['job_id'] and bound['target'] == item['target'] == stage['target']
            and bound['batch_digest'] == stage['quote_digest'] and bound['input_digest'] == stage['input_sha256']
            and bound['delivery_digest'] == stage['artifact']['sha256'] and item['state'] == 'settled'
            and item['order_key'] == 'direct.'+stage['approval_id'] and item['media'] == stage['domain']
            and item['amount_units'] == credit_units(stage['credits']) and item['quantity'] == (1 if image else 4)
            and item['reference_images'] == 0, 'Direct settlement mismatch')


def execute(flow, snapshot, maximum):
    from run_real_material_shoot import wait_job
    report = flow.report
    report.update(max_credits=maximum, reserved_credits="0.0000", attempts=[], gates=[])
    flow.save()
    choose(flow, 'clarify_choice')
    choose(flow, 'script_confirm')
    original = None
    for domain in STAGES[flow.kind]:
        flow.wait_idle()
        receipts = snapshot(flow.cid, flow.uid, flow.kind)
        check_consent(receipts, report, domain)
        planned, sha = targets(flow)
        if original is None:
            original = planned
        require(planned == original and not flow.cards(), 'Targets changed or unresolved decision')
        stage = quote_for(receipts, report['run_id'], domain, planned[domain])
        stage['plan_sha256'] = sha
        approve(flow, stage)
        jid = stage['job_id'] = job_for(flow, stage['approval_id'])
        flow.save()
        if flow.kind == 'recovery' and domain == 'video':
            from media_restart_proof import restart_once
            restart_once(flow.cid, jid, stage, flow.save)
        job = wait_job(jid, min(1800, max(1,int(flow.deadline-time.monotonic()))))
        require(job['status'] == 'completed', 'Original job did not complete')
        flow.wait_idle()
        verify_stage(flow, snapshot(flow.cid, flow.uid, flow.kind), stage)
        stage.update(verified=True, status='completed')
        flow.save()
        if domain == 'image':
            choose(flow, 'design_review', target=stage['target'])
    flow.wait_idle()
    require(not flow.cards(), 'Unexpected unresolved decision')
    report['business_passed'] = True
    flow.save()


def check_consent(receipts, report, domain):
    cid = receipts['conversation_id']
    require(cid == report['conversation_id'] and all(row['conversation_id'] == cid for key in
            ('turns','jobs','approvals','providers') for row in receipts[key]), 'Foreign workflow receipt')
    active = domain != 'final'
    attempts = report['attempts']
    require(len(receipts['approvals']) == len(receipts['quotes']) == len(attempts) + int(active)
            and {r['id'] for r in receipts['approvals']} == {r['ref_id'] for r in receipts['quotes']},
            'Unexpected quote count or identity')
    for done in attempts:
        approval = exact([r for r in receipts['approvals'] if r['id'] == done['approval_id']], 'consumed approval')
        checked = original_quote(receipts, report['run_id'], done['domain'], done['target'], approval)
        require(all(done[k] == value for k, value in checked.items()), 'Quote changed after consent')
        link = exact([r for r in receipts['links'] if r['id'] == done['job_id']], 'previous job')
        job = exact([r for r in receipts['jobs'] if r['id'] == done['job_id']], 'previous job')
        require(done['verified'] and approval['status'] == 'consumed' and job['status'] == 'completed'
                and approval['consumed_job_id'] == done['job_id'] and link['approval_id'] == approval['id']
                and approval['run_id'] == link['run_id'] == report['run_id'], 'Unreconciled original job')
        if done['domain'] != 'post':
            provider = exact([r for r in receipts['providers'] if r['job_id'] == done['job_id']], 'previous request')
            require(provider['state'] == 'completed' and provider['request_key'] == done['request_key']
                    and provider['task_id'] == done['task_id'], 'Changed original request')
    from shared import db
    checks = [j for j in receipts['jobs'] if j['kind'] == 'extract_qc']
    if domain == 'image':
        require(not checks, 'Unexpected review before image approval')
    else:
        check = exact(checks, 'original design QC')
        link = exact([r for r in receipts['links'] if r['id'] == check['id']], 'QC link')
        require(check['status'] == 'completed' and check['phase'] == 'done'
                and link['run_id'] == report['run_id'] and not link['approval_id']
                and db.decode(link['targets']) == [attempts[0]['target']], 'Wrong design QC target or status')
    require(len(receipts['jobs']) == len(attempts) + len(checks) == len(receipts['links']),
            'Unplanned media activity')
    require(len(receipts['providers']) == sum(a['domain'] != 'post' for a in report['attempts']),
            'Unplanned provider activity')
    require(len(receipts['decisions']) == len(report['gates']), 'Duplicate interaction receipts')
    require({(r['gate_id'],r['request_id']) for r in receipts['decisions']} ==
            {(g['id'],r['request_id']) for g,r in zip(report['gates'], report['requests'][1:], strict=True)},
            'Missing original interaction receipts')
    plan = exact(receipts['creative'], 'creative plan')
    require(plan['run_id'] == report['run_id'] and plan['content_hash']
            and plan['confirmed_hash'] == plan['content_hash'] and plan['confirmation_gate_id'] == report['gates'][1]['id'],
            'Original creative confirmation unavailable')
    if domain != 'image':
        review = exact(receipts['reviews'], 'reviewed design')
        image, gate = report['attempts'][0], report['gates'][2]
        require(review['state'] == 'confirmed' and review['source_job_id'] == image['job_id']
                and review['target_id'] == image['target'] and review['run_id'] == report['run_id']
                and review['confirmation_gate_id'] == gate['id'] and review['confirmation_revision'] == gate['revision']
                and review['sha256'] == image['artifact']['sha256'], 'Design consent changed')


def inspect_paid(receipts, report, turns, issues, missing):
    from shared import db
    try:
        check_consent(receipts, report, 'final')
        stages = report['attempts']
        require([s['domain'] for s in stages] == list(STAGES[receipts['kind']])
                and len(receipts['approvals']) == len(receipts['quotes']) == len(stages)
                and len({s['job_id'] for s in stages}) == len(stages), 'Incomplete or duplicate stages')
        from shared.credit_pricing import credit_units
        require(type(report['max_credits']) is int and 1 <= report['max_credits'] <= 100000 and
                sum(credit_units(s['credits']) for s in stages) == credit_units(report['reserved_credits']) <= credit_units(report['max_credits']),
                'Credit reservation mismatch')
        require(all(r['turn_id'] in turns for r in report['requests']), 'Request identity changed')
        require([g['kind'] for g in report['gates']] == ['clarify_choice','script_confirm','design_review'],
                'Missing character, script or design selection')
        for stage in stages:
            aid, jid, domain = stage['approval_id'], stage['job_id'], stage['domain']
            approval = exact([r for r in receipts['approvals'] if r['id'] == aid], 'approval')
            quote = exact([r for r in receipts['quotes'] if r['ref_id'] == aid], 'quote')
            link = exact([r for r in receipts['links'] if r['id'] == jid], 'job link')
            job = exact([r for r in receipts['jobs'] if r['id'] == jid], 'job')
            require(stage['verified'] and stage['artifact']['full_decode'] and approval['status'] == 'consumed'
                    and approval['consumed_job_id'] == jid and link['approval_id'] == aid and job['phase'] == 'done'
                    and approval['run_id'] == link['run_id'] == report['run_id'] and stage['quote_turn'] == quote['turn_id'] in turns
                    and stage['quote_sha256'] == db.fingerprint(db.decode(quote['quote']))
                    and stage['scope_sha256'] == db.fingerprint(db.decode(approval['scope'])), 'Original quote or job changed')
            if domain == 'post':
                require(job['kind'] == 'post_assemble' and stage['source_job_id'] == stages[1]['job_id'],
                        'Missing full assembly or original take')
                continue
            provider = exact([r for r in receipts['providers'] if r['job_id'] == jid], 'provider receipt')
            require(job['kind'] == 'run_generation' and provider['state'] == 'completed'
                    and provider['conversation_id'] == receipts['conversation_id']
                    and link['generation_domain'] == provider['media_kind'] == domain
                    and provider['item_id'] == stage['target'] and provider['task_id'] == stage['task_id']
                    and provider['request_key'] == stage['request_key']
                    and link['quote_digest'] == stage['quote_digest'] and stage['provider'] == report['providers'][domain], 'Original provider mismatch')
            verify_charge(stage, provider)
            if domain == 'video':
                require(stage['model'] == MODELS['video'] and stage['reference_asset_id'] == stages[0]['artifact']['asset_id'] and stage['reference_sha256'] == stages[0]['artifact']['sha256'],
                        'Wrong video model or design')
                if receipts['kind'] == 'recovery':
                    restart = stage['restart_intent']
                    require(restart['pending_after_restart'] and restart['job_id'] == jid
                            and all(restart['original'][key] == stage[key] for key in ('request_key','task_id')),
                            'Missing original task after restart')
    except (AssertionError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        issues.add('paid_receipt_or_identity_mismatch')


def bind_stage(job, business, found, call, calls, observations, roles, bindings, missing, *, restart_proof=None):
    """Worker attempts can move between services. Check order per log, identity across logs."""
    jid = job['id']
    try:
        require(len(found) == 1, 'Duplicate enqueues')
        events = [r for r in observations if r['identities'].get('job_id') == jid
                  and r['event'].startswith(('cli.', 'job.start', 'job.end', 'job.deferred',
                                             'provider.submit.', 'provider.wait.', 'media.direct.'))]
        require(all(roles.get(r['source_id']) == 'media' and r['identities'].get('turn_id') == job['turn_id']
                    for r in events), 'Worker role or turn mismatch')

        def rows(event):
            return [r for r in events if r['event'] == event]

        if job['kind'] == 'run_generation':
            require(all(r['event'] in ('media.direct.observed', 'media.direct.finishing') for r in events)
                    and exact(rows('media.direct.finishing'), 'terminal')['status'] == 'completed',
                    'Expected direct-only generation lifecycle')
        else:
            # QC and assembly use the local production media tools.
            commands = [r for r in events if r['event'] in ('cli.start', 'cli.end')]
            require(len(events) == 4 and [r['event'] for r in events] ==
                    ['job.start', 'cli.start', 'cli.end', 'job.end']
                    and len({r['source_id'] for r in events}) == 1 and events[-1]['status'] == 'completed'
                    and commands[-1]['data']['exit_code'] == 0
                    and all(r['operation'] == job['kind'].replace('_','-') for r in commands),
                    'Wrong local media tool lifecycle')
        if job['kind'] == 'extract_qc':
            require(len([c for c in calls if c['name'] == 'extract_qc']) == 1, 'Unexpected QC activity')
            bindings.append({'job_id':jid, 'call_id':call['id'], 'attempt_count':1,
                             'observation_refs':[r['sha256'] for r in [*found, *events]]})
            return
        stage = exact([s for s in business['attempts'] if s.get('job_id') == jid], 'verified stage')
        quote = exact([c for c in calls if c['name'] == 'request_approval'
                       and c['turn_id'] == stage['quote_turn']], 'quotation tool')
        decision = exact([r for r in observations if r['event'] == 'approval.decided'
                          and r['identities'].get('approval_id') == stage['approval_id']], 'API decision')
        require(roles.get(decision['source_id']) == 'api' and decision.get('status') == 'approved'
                and decision['identities'].get('origin_turn_id') == stage['quote_turn'],
                'Missing original API approval')
        if stage['domain'] != 'post':
            observed = rows('media.direct.observed')
            submit = exact([r for r in observed if r.get('operation') == 'submit'], 'actual direct submit')
            polls = [r for r in observed if r.get('operation') == 'query']
            require(len(observed) == 1 + len(polls) and bool(polls) == (stage['domain'] == 'video')
                    and all(r['identities'].get('request_key') == stage['request_key'] for r in observed),
                    'Wrong direct request or polling count')
            terminal = rows('media.direct.finishing')[0]
            for row in observed:
                if row['source_id'] == submit['source_id']:
                    require(row['line'] >= submit['line'], 'Poll before submission')
                if row['source_id'] == terminal['source_id']:
                    require(row['line'] < terminal['line'], 'Post-terminal request')
            if stage['domain'] == 'video' and business['case'] == 'live_v6_recovery':
                require(restart_proof and restart_proof['job_id'] == jid
                        and restart_proof['observation_refs'] == [r['sha256'] for r in events]
                        and restart_proof['replacement_queries'][-1]['observation_ref'] == polls[-1]['sha256'],
                        'Missing original terminal query by the replacement worker')
        bindings.append({'job_id':jid, 'call_id':call['id'], 'quote_call_id':quote['id'],
                         'approval_id':stage['approval_id'], 'attempt_count':1,
                         'observation_refs':[r['sha256'] for r in [decision, *found, *events]]})
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        missing.add('incomplete_original_generation_path')
