"""Paid canary profiles, original SQL receipts and immutable direct Takes."""
from shared import db, direct_channel, direct_execution, direct_story, direct_takes
from shared.credit_pricing import UNITS_PER_CREDIT, credit_units, format_credits


def credits(units):
    return format_credits(units) if units % UNITS_PER_CREDIT else units // UNITS_PER_CREDIT


def stages(name):
    if name in {'image', 'image_then_video', 'image_repair', 'image_parallel_chain'}:
        yield 'image', 'design'
    if name not in {'image', 'image_repair', 'image_parallel_chain'}:
        yield 'video', 'smoke'
    if name in {'image_repair', 'video_repair'}:
        yield name.split('_')[0], 'repair'


def unsupported_goal(name):
    """Check indivisible multistage profiles before creating a canary or buying a parent."""
    from shared.direct_media import MediaIntent
    from shared.errors import OperationError

    if name == 'image_then_video':
        from live_generation_workflow import blocker
        return blocker('design_video')
    if name == 'image_parallel_chain':
        try:
            direct_story._inputs({'depends_on_design_ids': ['parent']}, 'image')
        except ValueError:
            return dict(code='unverified_parent_reference', stage='image_reference')
        raise RuntimeError('Dependency support changed, verify original parent binding before purchase')
    requested = {'duration_audio': (22, True), 'retimed_video': (8, False),
                 'native_bgm': (4, True), 'native_subtitles': (4, True)}
    if name not in requested:
        return None
    seconds, audio = requested[name]
    offer = direct_channel.current().resolve('video', 'sed2')
    try:
        offer.policy_for(MediaIntent('text_to_video', '固定镜头，窗边的花瓶', '480p', '16:9',
                                     duration_sec=seconds, enable_audio=audio))
    except (ValueError, OperationError):
        return dict(code='unavailable_video_profile', stage='video', duration_sec=seconds,
                    enable_audio=audio, route=offer.route.ref.route_id)
    raise RuntimeError('Profile availability changed, requalify assertions before purchase')


def record_blocker(path, name, blocker):
    import json
    import os

    record = dict(case=name, status='not_run', blocker=blocker, supplier_requests=0, frozen_units=0,
                  business_passed=False, passed=False)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open('x') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(record, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps(record, ensure_ascii=False), flush=True)
    raise SystemExit(1)


def preflight(name, state, manifest, root, case):
    """Validate downstream stages before buying even the first image."""
    results = []
    for role, phase in stages(name):
        if phase == 'repair':
            continue  # Only a completed first Take can be marked for repair.
        settings = state['generation_settings'][role]
        offer = direct_channel.current().resolve(role, settings['model'], settings.get('provider'))
        route = offer.route
        if route.ref.route_id != {'image':'ark-image', 'video':'ark-video'}[role]:
            raise ValueError('验收需选用 Seedream 或 sed2 的已验证直连路线')
        targets = ([d['design_id'] for d in state['design_image_stage']] if role == 'image' else ['shot_01'])
        story = direct_story.build(state, manifest, root, run_id=state['run_id'], phase=phase,
                                   shot_ids=targets, owner_id=case['uid'], conversation_id=case['cid'],
                                   route=route, policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
        # References between future targets cannot be replaced by unrelated attachments.
        if name in {'image_then_video', 'image_parallel_chain'} and (role == 'video' or name == 'image_parallel_chain'):
            raise ValueError('当前直连要求报价前已存在的 PNG 附件，无法核实尚未生成的父图引用')
        for plan in story.plans:
            intent = plan.intent
            if role == 'video' and name in {'duration_audio','retimed_video','native_bgm','native_subtitles'}:
                raise ValueError('当前直连文生视频只验证了 4 秒静音，不能代替原长片、改时长或原生声音要求')
            spec = (intent.mode, intent.resolution, intent.aspect_ratio)
            if role == 'image':
                if spec != ('text_to_image', '2048x2048', '1:1'):
                    raise ValueError('设计图验收需要 2048×2048 的 1:1 文生图')
            elif spec != ('text_to_video', '480p', '16:9') or intent.duration_sec != 4 or intent.enable_audio is not False:
                raise ValueError('视频验收需要 4 秒、480p、16:9 的静音文生视频')
        results.append(dict(domain=role, route=route.ref.route_id, model=route.model, provider=route.provider,
                            price_version=route.price_version, targets=sorted(targets)))
    return results


def verify_quote(quote, profiles, role, phase, targets):
    profile, = [p for p in profiles if p['domain'] == role]
    if (quote.get('direct') is not True or quote.get('phase') != phase or quote.get('domain') != role
            or any(quote.get(k) != profile[k] for k in ('provider','model','price_version'))
            or sorted(targets) != profile['targets'] or [i['id'] for i in quote['items']] != sorted(targets)
            or sum(credit_units(i['credits']) for i in quote['items']) != credit_units(quote['estimated_credits'])):
        raise RuntimeError('Original direct quote or exact targets changed')
    for item in quote['items']:
        spec = (item['mode'], item['resolution'], item['aspect_ratio'])
        if role == 'image':
            valid = spec == ('text_to_image','2048x2048','1:1')
        else:
            valid = (spec == ('text_to_video','480p','16:9') and item['duration_sec'] == 4
                     and item['enable_audio'] is False)
        if not valid:
            raise RuntimeError('Direct quote no longer matches the exact requested profile')


def originals(cur, case, rid, attempt):
    jid, role, aid = attempt['job_id'], attempt['domain'], attempt['approval_id']
    selected = sorted(attempt['selected'])
    result = attempt['result']
    if (not 1 <= len(selected) <= 3 or result.get('plan_update') != 'attached'
            or sorted(result.get('delivered', [])) != selected or result.get('released') != []
            or result.get('phase') != attempt['phase']):
        raise RuntimeError('Direct delivery did not attach the complete paid scope')
    cur.execute("""SELECT id FROM media_jobs WHERE id=%s AND conversation_id=%s AND owner_id=%s
                   AND run_id=%s AND status='completed' AND phase='done'
                   AND generation_domain=%s AND is_deleted=0 LIMIT 1""",
                (jid, case['cid'], case['uid'], rid, role))
    if not cur.fetchone():
        raise RuntimeError('Original paid owner or job changed')
    cur.execute("""SELECT id FROM approvals WHERE id=%s AND conversation_id=%s AND run_id=%s
                   AND consumed_job_id=%s AND phase=%s AND status='consumed' AND is_deleted=0 LIMIT 1""",
                (aid, case['cid'], rid, jid, attempt['phase']))
    if not cur.fetchone():
        raise RuntimeError('Original paid approval changed')
    cur.execute("""SELECT pk_id,request_key,media_kind,item_id,state,task_id,conversation_id
                   FROM provider_attempts WHERE job_id=%s ORDER BY request_key LIMIT 4""", (jid,))
    receipts = list(cur.fetchall())
    cur.execute("""SELECT target,delivery_digest,attempt_id,credit_item_id
                   FROM direct_execution_bindings WHERE job_id=%s AND is_deleted=0 ORDER BY target LIMIT 4""", (jid,))
    links = list(cur.fetchall())
    cur.execute("""SELECT id,target,settled_units FROM credit_order_items
                   WHERE owner_id=%s AND order_key=%s AND state='settled' AND amount_units=settled_units
                   AND released_units=0 AND refunded_units=0 AND is_deleted=0 ORDER BY target LIMIT 4""",
                (case['uid'], 'direct.'+aid))
    charges = list(cur.fetchall())
    if any([r['target'] for r in rows] != selected for rows in (links, charges)):
        raise RuntimeError('Original bindings or fully settled target set changed')
    by_attempt = {r['attempt_id']: r for r in links}
    by_charge = {r['id']: r for r in charges}
    for receipt in receipts:
        link = by_attempt.get(receipt.pop('pk_id'))
        charge = link and by_charge.get(link['credit_item_id'])
        if not charge:
            raise RuntimeError('Original binding or credit item changed')
        receipt.update(target=link['target'], delivery_digest=link['delivery_digest'], attempt_id=link['attempt_id'],
                       charged_target=charge['target'], settled_units=charge['settled_units'])
    prices = {i['id']:credit_units(i['credits']) for i in attempt['quote']['items']}
    if sorted(r['item_id'] for r in receipts) != selected:
        raise RuntimeError('Original target set or attempt count changed')
    keys = [direct_takes.asset_id(jid, target) for target in selected]
    placeholders = ','.join(['%s'] * len(keys))
    cur.execute(f"""SELECT id,name,media_type,object_ref FROM assets WHERE id IN ({placeholders})
                    AND conversation_id=%s AND JSON_STORAGE_SIZE(object_ref)<=16384
                    AND is_deleted=0 ORDER BY id LIMIT 4""", (*keys, case['cid']))
    by_id = {r['id']: r for r in cur.fetchall()}
    assets = []
    for r in receipts:
        target = r['item_id']
        if (r['conversation_id'] != case['cid'] or r['state'] != 'completed' or r['media_kind'] != role
                or r['request_key'] != direct_execution.request_key(jid, target)
                or r['target'] != target or r['charged_target'] != target or r['settled_units'] != prices[target]
                or (role == 'image' and r['task_id'] is not None) or (role == 'video' and not r['task_id'])):
            raise RuntimeError('Direct receipt or settled price differs from the original request')
        asset_id = direct_takes.asset_id(jid, target)
        asset = by_id.get(asset_id)
        if (not asset or asset['media_type'] != ('image/jpeg' if role == 'image' else 'video/mp4')
                or db.decode(asset['object_ref'])['sha256'] != r['delivery_digest']):
            raise RuntimeError('Direct asset differs from original settled bytes')
        assets.append(asset)
    return receipts, assets


def verify_takes(state, attempt, jobs):
    role, target = attempt['domain'], attempt['selected'][0]
    group, field = ('design_image_stage','design_id') if role == 'image' else ('video_shots','shot_id')
    row, = [r for r in state[group] if r[field] == target]
    history = [j for j in jobs if j['domain'] == role and j['selected'] == [target]]
    takes = row['takes']
    if (len(history) != (2 if attempt['phase'] == 'repair' else 1) or len(takes) != len(history)
            or row['status'] != 'completed' or row['active_take_index'] != len(takes)-1):
        raise RuntimeError('Direct Take count or current version changed')
    for version, (job, take) in enumerate(zip(history, takes, strict=True), start=1):
        receipt, = job['provider_receipts']
        if (take['version'] != version or take['asset_id'] != direct_takes.asset_id(job['job_id'], target)
                or take['media_job_id'] != job['job_id'] or take['task_id'] != receipt['request_key']
                or take['sha256'] != receipt['delivery_digest']):
            raise RuntimeError('Original Take identity or bytes changed during repair')
    attempt['take_version'] = takes[-1]['version']
